"""Scheduling helpers shared by models, forms, views and the kiosk workflow.

Everything here is pure scheduling math or small lookups. A Shift is only a
*template* of times of day; a schedule snapshot turns that template into real
aware datetimes for one work date, in the office timezone (Asia/Dili by default).
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
import logging
from threading import RLock
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError
from django.db import connection, connections, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

logger = logging.getLogger(__name__)

REQUIRED_EVENT_COUNT = 4
MIN_SHIFT_MINUTES = 60
MAX_SHIFT_MINUTES = 16 * 60
MIN_BREAK_MINUTES = 5
MAX_BREAK_MINUTES = 4 * 60
MIN_WORK_MINUTES = 60
_DAY_SECONDS = 24 * 3600
SCHEDULE_TIMING_FIELDS = (
    "scheduled_start_at", "scheduled_break_start_at", "scheduled_break_end_at", "scheduled_end_at",
)
SHIFT_TIMING_FIELDS = ("start_time", "break_start_time", "break_end_time", "end_time")

WEEKDAY_NAMES = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]
DEFAULT_WORKING_DAYS = [0, 1, 2, 3, 4]



class ShiftTimingError(ValueError):
    """Inconsistent shift times. ``field`` names the form field to attach the error to."""

    def __init__(self, field, message):
        super().__init__(message)
        self.field = field
        self.message = message


@dataclass(frozen=True)
class ShiftMetrics:
    span_minutes: int
    break_minutes: int
    work_minutes: int
    crosses_midnight: bool


@dataclass(frozen=True)
class ScheduleSnapshot:
    start: datetime
    break_start: datetime
    break_end: datetime
    end: datetime
    grace_minutes: int
    early_checkin_minutes: int


def _seconds(value: time) -> int:
    return value.hour * 3600 + value.minute * 60 + value.second


def _offset(value: time, start: time) -> int:
    """Seconds from ``start`` to ``value`` going forward (wraps past midnight)."""
    return (_seconds(value) - _seconds(start)) % _DAY_SECONDS


def compute_shift_metrics(start_time, end_time, break_start_time, break_end_time) -> ShiftMetrics:
    """Validate shift/break times and derive span, break and working minutes.

    Night shifts work naturally: offsets are measured forward from the start time,
    so 22:00-06:00 with a 01:00-02:00 break is an 8 hour span with a 60 minute break.
    """
    if start_time == end_time:
        raise ShiftTimingError("end_time", "Shift start and end times must differ.")
    span = _offset(end_time, start_time)
    if span < MIN_SHIFT_MINUTES * 60:
        raise ShiftTimingError("end_time", f"A shift must last at least {MIN_SHIFT_MINUTES} minutes.")
    if span > MAX_SHIFT_MINUTES * 60:
        raise ShiftTimingError("end_time", f"A shift cannot be longer than {MAX_SHIFT_MINUTES // 60} hours.")
    if break_start_time is None or break_end_time is None:
        raise ShiftTimingError(
            "break_start_time",
            "Break start and break end are required: every shift records four attendance events.",
        )
    break_from = _offset(break_start_time, start_time)
    break_to = _offset(break_end_time, start_time)
    if break_from == 0 or break_from >= span:
        raise ShiftTimingError("break_start_time", "Break start must fall inside the shift, after it starts.")
    if break_to <= break_from:
        raise ShiftTimingError("break_end_time", "Break end must be later than break start.")
    if break_to >= span:
        raise ShiftTimingError("break_end_time", "Break must end before the shift ends.")
    break_minutes = (break_to - break_from) // 60
    if break_minutes < MIN_BREAK_MINUTES or break_minutes > MAX_BREAK_MINUTES:
        raise ShiftTimingError(
            "break_end_time",
            f"Break must last between {MIN_BREAK_MINUTES} minutes and {MAX_BREAK_MINUTES // 60} hours.",
        )
    work_minutes = span // 60 - break_minutes
    if work_minutes < MIN_WORK_MINUTES:
        raise ShiftTimingError("break_end_time", "The break leaves less than one hour of scheduled work.")
    return ShiftMetrics(
        span_minutes=span // 60,
        break_minutes=break_minutes,
        work_minutes=work_minutes,
        crosses_midnight=end_time < start_time,
    )


def office_timezone(office=None):
    name = getattr(office, "timezone", "") or ""
    try:
        return ZoneInfo(name) if name else timezone.get_current_timezone()
    except ZoneInfoNotFoundError:
        return timezone.get_current_timezone()


def build_timeline(*, start_time, end_time, break_start_time, break_end_time, work_date: date, tz):
    """Real datetimes (start, break_start, break_end, end) for one work date."""
    base = datetime.combine(work_date, start_time, tzinfo=tz)
    times = (
        base,
        base + timedelta(seconds=_offset(break_start_time, start_time)),
        base + timedelta(seconds=_offset(break_end_time, start_time)),
        base + timedelta(seconds=_offset(end_time, start_time)),
    )
    if any(value.astimezone(UTC).astimezone(tz).replace(tzinfo=None) != value.replace(tzinfo=None) for value in times):
        raise ShiftTimingError("start_time", "One of these times does not exist in the office timezone on this date.")
    if saved_interval_minutes(*times) is None:
        raise ShiftTimingError("break_start_time", "The scheduled break must lie inside the shift in the office timezone.")
    return times


def saved_interval_minutes(start, break_start, break_end, end):
    """Return elapsed shift and break minutes for an intact snapshot."""
    values = (start, break_start, break_end, end)
    if any(value is None or timezone.is_naive(value) for value in values):
        return None
    start, break_start, break_end, end = (value.astimezone(UTC) for value in values)
    if not start < break_start < break_end < end:
        return None
    return (end - start) // timedelta(minutes=1), (break_end - break_start) // timedelta(minutes=1)


def build_schedule_snapshot(shift, work_date: date) -> ScheduleSnapshot:
    """Freeze a shift template into concrete times for ``work_date``."""
    compute_shift_metrics(shift.start_time, shift.end_time, shift.break_start_time, shift.break_end_time)
    try:
        tz = ZoneInfo(shift.office.timezone) if shift.office.timezone else timezone.get_current_timezone()
    except ZoneInfoNotFoundError as exc:
        raise ShiftTimingError("start_time", "Configure a valid office timezone before scheduling.") from exc
    start, break_start, break_end, end = build_timeline(
        start_time=shift.start_time,
        end_time=shift.end_time,
        break_start_time=shift.break_start_time,
        break_end_time=shift.break_end_time,
        work_date=work_date,
        tz=tz,
    )
    return ScheduleSnapshot(
        start=start,
        break_start=break_start,
        break_end=break_end,
        end=end,
        grace_minutes=shift.grace_period_minutes,
        early_checkin_minutes=shift.early_checkin_window_minutes,
    )


def holidays_on(office, day: date):
    """Active holidays that cover ``day`` for ``office`` (institution-wide + office-specific)."""
    from attendance.models import Holiday

    scope = Q(office__isnull=True)
    if office is not None:
        scope |= Q(office=office)
    return Holiday.objects.filter(scope, is_active=True, start_date__lte=day, end_date__gte=day)


class AmbiguousAttendancePolicy(ValueError):
    """More than one active policy occupies the winning scope."""


def policy_for(office, day: date, *, shift=None):
    """Resolve the policy for an office-owned shift using its schedule work date."""
    from attendance.models import AttendancePolicy

    office_id = office.pk if office is not None else None
    shift_id = shift.pk if shift is not None else None
    applicable = AttendancePolicy.objects.filter(is_active=True, effective_from__lte=day).filter(
        Q(effective_until__isnull=True) | Q(effective_until__gte=day)
    ).filter(Q(office_id=office_id) | Q(office__isnull=True)).filter(
        Q(shift_id=shift_id) | Q(shift__isnull=True)
    )
    scopes = {}
    for policy in applicable:
        scopes.setdefault((policy.office_id, policy.shift_id), []).append(policy)
    for scope in ((office_id, shift_id), (office_id, None), (None, shift_id), (None, None)):
        matches = scopes.get(scope, [])
        if len(matches) > 1:
            raise AmbiguousAttendancePolicy("Multiple attendance policies apply at the same priority for this shift and work date.")
        if matches:
            return matches[0]
    return None


def overlapping_schedules(employee_id, start_at, end_at, exclude_pk=None, exclude_pk__in=None):
    """Non-cancelled schedules of the same employee whose time range intersects the given one."""
    from attendance.models import EmployeeSchedule

    queryset = EmployeeSchedule.objects.filter(
        employee_assignment__employee_id=employee_id,
        scheduled_start_at__lt=end_at,
        scheduled_end_at__gt=start_at,
    ).exclude(status=EmployeeSchedule.Status.CANCELLED)
    if exclude_pk:
        queryset = queryset.exclude(pk=exclude_pk)
    if exclude_pk__in:
        queryset = queryset.exclude(pk__in=list(exclude_pk__in))
    return queryset


_shared_cache_gate = RLock()


@contextmanager
def schedule_access():
    """Shared-cache SQLite table locks bypass busy_timeout, even for readers.

    Serialize cooperating operations through commit. Keep biometric checks and
    the preflight decision outside this gate. File databases use SQLite's
    writer reservation and PostgreSQL uses row locks.
    """
    if connection.vendor == "sqlite" and "cache=shared" in str(connection.settings_dict["NAME"]):
        with _shared_cache_gate:
            yield
    else:
        yield


@contextmanager
def schedule_atomic():
    """Keep the shared-cache guard until the database transaction exits."""
    with schedule_access(), transaction.atomic():
        yield


def lock_base_rows(queryset):
    """Lock the mutable row only. Joined placement data is read-only here."""
    locked = queryset.select_for_update()
    db = connections[locked.db]  # Resolve via the write router.
    if db.features.has_select_for_update_of:
        if not db.in_atomic_block and db.get_autocommit():
            raise transaction.TransactionManagementError("Row locks require a transaction.")
        return locked.using(db.alias).select_for_update(of=("self",))
    return locked.using(db.alias)


def lock_sqlite_schedule_writer():
    from attendance.models import EmployeeSchedule

    if connection.vendor == "sqlite":
        EmployeeSchedule.objects.filter(pk__isnull=True).update(status=F("status"))


def lock_schedule_scope(office_id):
    """Serialize changes to schedules in the same office in primary-key order."""
    from attendance.models import EmployeeSchedule
    from employees.models import Employee, EmployeeAssignment

    lock_sqlite_schedule_writer()
    assignments = EmployeeAssignment.objects.filter(
        Q(position__office_id=office_id) | Q(schedules__shift__office_id=office_id),
    )
    employees = Employee.objects.filter(pk__in=assignments.values("employee_id")).order_by("pk")
    employee_lock = {"no_key": True} if connection.vendor == "postgresql" else {}
    list(employees.select_for_update(**employee_lock).values_list("pk", flat=True))
    office_schedules = EmployeeSchedule.objects.filter(shift__office_id=office_id)
    list(EmployeeSchedule.objects.filter(pk__in=office_schedules.values("pk"))
         .order_by("pk").select_for_update().values_list("pk", flat=True))


def schedule_timing_values(schedule):
    return tuple(getattr(schedule, field) for field in SCHEDULE_TIMING_FIELDS)


def snapshot_timing_values(snapshot):
    return (snapshot.start, snapshot.break_start, snapshot.break_end, snapshot.end)


def individual_timing_reason(schedule, baseline):
    if schedule.timing_override:
        return "Individual timing override."
    if schedule.timing_override is None:
        try:
            baseline_times = snapshot_timing_values(build_schedule_snapshot(baseline, schedule.work_date))
        except ShiftTimingError:
            baseline_times = None
        if schedule_timing_values(schedule) != baseline_times:
            return "Legacy timing differs from the saved Shift template. Review as an individual schedule."
    return ""


def schedule_audit_timing(schedule):
    return {field: value.isoformat() if value is not None else None
            for field, value in zip(SCHEDULE_TIMING_FIELDS, schedule_timing_values(schedule))}


def _recurrence_exclusion(schedule, shift, targets):
    if not shift.is_active or not shift.recurring_schedule_enabled:
        return "Shift or General Schedule is inactive."
    if (not shift.recurrence_start_date or not shift.recurrence_end_date
            or not shift.recurrence_start_date <= schedule.work_date <= shift.recurrence_end_date):
        return "Date outside the recurrence period."
    if schedule.work_date.weekday() not in shift.working_days_list:
        return "Date is outside the working days."
    if holidays_on(shift.office, schedule.work_date).exists():
        return "Date is a holiday."
    if shift.target_assignment_mode == "specific" and schedule.employee_assignment_id not in targets:
        return "Assignment is outside the recurrence targets."
    return ""


@dataclass
class ScheduleTimingChange:
    schedule: object
    disposition: str
    reason: str = ""
    snapshot: ScheduleSnapshot | None = None

    @property
    def expected_minutes(self):
        if self.snapshot is None:
            return None
        span, break_minutes = saved_interval_minutes(*snapshot_timing_values(self.snapshot))
        return span - break_minutes


def shift_schedule_plan(shift, previous, effective_date, targets, *, now):
    """Preview timing changes and recurrence cancellations on saved schedules."""
    from attendance.models import EmployeeSchedule, FaceVerificationLog
    from employees.models import Employee

    changes = []
    schedules = EmployeeSchedule.objects.filter(shift_id=shift.pk).select_related(
        "employee_assignment__employee", "employee_assignment__position",
    ).annotate(has_evidence=Exists(FaceVerificationLog.objects.filter(schedule_id=OuterRef("pk"))))
    schedules = schedules.select_related("attendance_record").order_by("work_date", "pk")
    for schedule in schedules:
        assignment = schedule.employee_assignment
        snapshot = None
        disposition = "Protected"
        if hasattr(schedule, "attendance_record") or schedule.has_evidence:
            reason = "Attendance, verification evidence, or a processed decision exists."
        elif schedule.status not in EmployeeSchedule.LIVE_STATUSES:
            reason = "Schedule is cancelled or completed."
        elif schedule.scheduled_start_at <= now:
            reason = "Schedule has already started."
        elif reason := individual_timing_reason(schedule, previous):
            pass
        elif effective_date is not None and schedule.work_date < effective_date:
            reason = "Work date precedes the effective date."
        elif schedule.is_generated and (shift.recurring_schedule_enabled or previous.recurring_schedule_enabled or not shift.is_active) and (
            reason := _recurrence_exclusion(schedule, shift, targets)
        ):
            disposition = "Cancel"
        elif effective_date is None:
            reason = "No timing change applies."
        elif not shift.is_active:
            reason = "Shift is inactive."
        elif holidays_on(shift.office, schedule.work_date).exists():
            reason = "Date is a holiday."
        elif (assignment.position.office_id != shift.office_id
              or assignment.employee.employment_status != Employee.EmploymentStatus.ACTIVE
              or assignment.start_date > schedule.work_date
              or (assignment.end_date and assignment.end_date < schedule.work_date)
              or (assignment.employee.contract_end_date and assignment.employee.contract_end_date < schedule.work_date)):
            reason = "Assignment or employment is ineligible on this work date."
        else:
            try:
                snapshot = build_schedule_snapshot(shift, schedule.work_date)
            except ShiftTimingError as exc:
                reason = exc.message
            else:
                if snapshot.start <= now:
                    snapshot = None
                    reason = "Proposed start has already passed."
                elif overlapping_schedules(assignment.employee_id, snapshot.start, snapshot.end, exclude_pk=schedule.pk).exists():
                    snapshot = None
                    reason = "Proposed interval overlaps another saved schedule."
                elif any(
                    change.snapshot is not None
                    and change.schedule.employee_assignment.employee_id == assignment.employee_id
                    and change.snapshot.start < snapshot.end and change.snapshot.end > snapshot.start
                    for change in changes
                ):
                    snapshot = None
                    reason = "Proposed interval overlaps another proposed change."
                else:
                    disposition, reason = "Update", ""
        changes.append(ScheduleTimingChange(schedule, disposition, reason, snapshot))
    return changes


def apply_shift_timing_plan(changes, actor_user):
    from audittrail.models import AuditLog
    from audittrail.services import log_action

    for change in changes:
        if change.snapshot is None:
            continue
        schedule = change.schedule
        if min(schedule.scheduled_start_at, change.snapshot.start) <= timezone.now():
            raise ValidationError("A schedule started after the impact preview. Review the plan again.")
        before = schedule_audit_timing(schedule)
        for field, value in zip(SCHEDULE_TIMING_FIELDS, snapshot_timing_values(change.snapshot)):
            setattr(schedule, field, value)
        schedule.timing_override = False
        schedule.save(update_fields=[*SCHEDULE_TIMING_FIELDS, "timing_override", "updated_at"], _timing_from_shift=True)
        log_action(actor_user=actor_user, office=schedule.office, action=AuditLog.Action.UPDATE,
                   entity_type="EmployeeSchedule", object_id=schedule.pk, before_data=before,
                   after_data=schedule_audit_timing(schedule), reason="Shift timing synchronization.")


def assignment_position_label(assignment) -> str:
    """``Position · Department · primary assignment`` for an EmployeeAssignment."""
    position = assignment.position
    department = position.department.department_name if position.department_id else "No department"
    kind = "primary" if assignment.is_primary else assignment.get_assignment_type_display().lower()
    return f"{position.position_title} \u00b7 {department} \u00b7 {kind} assignment"


def format_local(value, work_date=None) -> str:
    """Local ``YYYY-MM-DD HH:MM`` text; adds ``(+1 day)`` when it falls after the work date (night shifts)."""
    local = timezone.localtime(value)
    text = f"{local:%Y-%m-%d %H:%M}"
    if work_date is not None and local.date() > work_date:
        days = (local.date() - work_date).days
        text += f" (+{days} day{'s' if days != 1 else ''})"
    return text


def format_attendance_duration(minutes: int) -> str:
    """Format elapsed whole minutes without wrapping at midnight."""
    hours, remainder = divmod(abs(minutes), 60)
    sign = "-" if minutes < 0 else ""
    return f"{sign}{hours}:{remainder:02d}"


def format_minutes(minutes: int | None) -> str:
    if minutes is None:
        return "Unavailable"
    hours, rest = divmod(int(minutes), 60)
    if hours and rest:
        return f"{hours} h {rest} min"
    if hours:
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{rest} min"


def format_working_days(days: list[int] | None) -> str:
    if not days:
        days = DEFAULT_WORKING_DAYS
    sorted_days = sorted(set(int(d) for d in days if 0 <= int(d) <= 6))
    if not sorted_days:
        return "None"
    if sorted_days == [0, 1, 2, 3, 4]:
        return "Monday–Friday"
    if sorted_days == [0, 1, 2, 3, 4, 5]:
        return "Monday–Saturday"
    if sorted_days == [0, 1, 2, 3, 4, 5, 6]:
        return "Every day (Monday–Sunday)"
    return ", ".join(WEEKDAY_NAMES[d] for d in sorted_days)


@dataclass
class GenerationResult:
    created_count: int = 0
    skipped_existing_count: int = 0
    skipped_holiday_count: int = 0
    skipped_non_working_day_count: int = 0
    skipped_inactive_assignment_count: int = 0
    conflict_count: int = 0
    conflicts: list[dict] = field(default_factory=list)
    cancelled_count: int = 0
    restored_count: int = 0


def get_eligible_assignments_for_shift(shift, target_date: date | None = None):
    """Active assignments for shift's office, respecting target_assignment_mode and target_date."""
    from employees.models import Employee, EmployeeAssignment

    qs = EmployeeAssignment.objects.filter(
        position__office_id=shift.office_id,
        employee__employment_status=Employee.EmploymentStatus.ACTIVE,
    )
    if getattr(shift, "target_assignment_mode", "all") == "specific":
        qs = qs.filter(pk__in=shift.target_assignments.values_list("pk", flat=True))
    if target_date is not None:
        qs = qs.filter(
            start_date__lte=target_date,
        ).filter(Q(end_date__isnull=True) | Q(end_date__gte=target_date)).filter(
            Q(employee__contract_end_date__isnull=True) | Q(employee__contract_end_date__gte=target_date),
        )
    return qs.select_related("employee", "position__office", "position__department")


def generate_schedules_for_shift(
    shift,
    actor_user=None,
    start_date: date | None = None,
    end_date: date | None = None,
    *,
    previous_shift=None,
    assignment_id=None,
    restore_holiday_cancelled=True,
) -> GenerationResult:
    """Generate routine EmployeeSchedule instances from a Shift's General Schedule configuration.

    Idempotent: running multiple times never duplicates schedules.
    Skips non-working days and active holidays.
    Freezes snapshot times at creation.
    Reports conflicts without creating overlapping schedules.
    """
    from attendance.models import EmployeeSchedule, FaceVerificationLog
    from audittrail.models import AuditLog
    from audittrail.services import log_action

    result = GenerationResult()
    if not shift.is_active or not getattr(shift, "recurring_schedule_enabled", False):
        return result
    if not shift.has_break_times:
        return result

    start = start_date or shift.recurrence_start_date
    end = end_date or shift.recurrence_end_date
    if not start or not end or end < start:
        return result

    working_days = set(shift.working_days_list)
    current_date = start
    while current_date <= end:
        weekday = current_date.weekday()
        if weekday not in working_days:
            result.skipped_non_working_day_count += 1
            current_date += timedelta(days=1)
            continue

        holidays = holidays_on(shift.office, current_date)
        if holidays.exists():
            result.skipped_holiday_count += 1
            current_date += timedelta(days=1)
            continue

        assignments = list(get_eligible_assignments_for_shift(shift, target_date=current_date))
        if assignment_id is not None:
            assignments = [assignment for assignment in assignments if assignment.pk == assignment_id]
        if not assignments:
            current_date += timedelta(days=1)
            continue

        snapshot = build_schedule_snapshot(shift, current_date)
        if snapshot.start <= timezone.now():
            current_date += timedelta(days=1)
            continue

        for assignment in assignments:
            # Check existing schedules for this assignment and date
            existing_schedules = EmployeeSchedule.objects.filter(
                employee_assignment=assignment,
                work_date=current_date,
            )

            # Check if there is an active/live or completed schedule, or a schedule with attendance
            live_or_attended = existing_schedules.filter(
                Q(status__in=EmployeeSchedule.LIVE_STATUSES)
                | Q(status=EmployeeSchedule.Status.COMPLETED)
                | Q(attendance_record__isnull=False)
            ).first()
            if live_or_attended is not None:
                result.skipped_existing_count += 1
                continue

            # A separate cancellation must never be displaced by holiday recovery.
            cancelled = existing_schedules.filter(status=EmployeeSchedule.Status.CANCELLED)
            if cancelled.exclude(EmployeeSchedule.holiday_cancellation()).exists():
                result.skipped_existing_count += 1
                continue
            cancelled_by_hol = cancelled.filter(EmployeeSchedule.holiday_cancellation()).first()
            if cancelled_by_hol is not None:
                if not restore_holiday_cancelled:
                    result.skipped_existing_count += 1
                    continue
                if (cancelled_by_hol.scheduled_start_at <= timezone.now()
                        or individual_timing_reason(cancelled_by_hol, previous_shift or shift)
                        or cancelled_by_hol.face_verification_logs.exists()):
                    result.skipped_existing_count += 1
                    continue
                # Check for overlap before restoring
                clash = overlapping_schedules(
                    assignment.employee_id, snapshot.start, snapshot.end, exclude_pk=cancelled_by_hol.pk
                ).first()
                if clash is not None:
                    result.conflict_count += 1
                    result.conflicts.append({
                        "employee": assignment.employee.employee_id,
                        "date": current_date,
                        "reason": f"Overlap with schedule #{clash.pk}",
                    })
                    continue
                cancelled_by_hol.status = EmployeeSchedule.Status.SCHEDULED
                cancelled_by_hol.cancelled_by_holiday = None
                cancelled_by_hol.cancellation_reason = ""
                cancelled_by_hol.apply_snapshot(snapshot)
                cancelled_by_hol.notes = (
                    f"{cancelled_by_hol.notes}\nRestored by General Schedule generator on {timezone.localdate()}."
                ).strip()
                cancelled_by_hol.save(
                    update_fields=[
                        "status", "cancelled_by_holiday", "cancellation_reason", "scheduled_start_at",
                        "scheduled_break_start_at", "scheduled_break_end_at",
                        "scheduled_end_at", "grace_period_minutes",
                        "early_checkin_window_minutes", "timing_override", "notes", "updated_at",
                    ]
                )
                log_action(actor_user=actor_user, office=shift.office, action=AuditLog.Action.UPDATE,
                           entity_type="EmployeeSchedule", object_id=cancelled_by_hol.pk,
                           after_data=schedule_audit_timing(cancelled_by_hol), reason="Restored by Shift General Schedule.")
                result.restored_count += 1
                continue

            # Check for overlap with other schedules of the employee
            clash = overlapping_schedules(assignment.employee_id, snapshot.start, snapshot.end).first()
            if clash is not None:
                result.conflict_count += 1
                result.conflicts.append({
                    "employee": assignment.employee.employee_id,
                    "date": current_date,
                    "reason": f"Overlap with schedule #{clash.pk} ({clash.work_date})",
                })
                continue

            # Create new schedule
            schedule = EmployeeSchedule(
                employee_assignment=assignment,
                shift=shift,
                work_date=current_date,
                status=EmployeeSchedule.Status.SCHEDULED,
                schedule_source=EmployeeSchedule.ScheduleSource.GENERATED,
                assigned_by=actor_user,
            )
            schedule.apply_snapshot(snapshot)
            schedule.full_clean()
            schedule.save()
            log_action(actor_user=actor_user, office=shift.office, action=AuditLog.Action.CREATE,
                       entity_type="EmployeeSchedule", object_id=schedule.pk,
                       after_data=schedule_audit_timing(schedule), reason="Generated from Shift General Schedule.")
            result.created_count += 1

        current_date += timedelta(days=1        )

    return result


@transaction.atomic
def sync_shift_general_schedule_changes(shift, actor_user=None, *, effective_date=None, previous_shift=None) -> GenerationResult:
    """Synchronize schedules when a Shift's General Schedule settings are modified.

    Never modifies past schedules (< today) or schedules with attendance records/events.
    Cancels future generated schedules that no longer match the recurrence pattern.
    Generates new schedules for the updated pattern.
    """
    from attendance.models import EmployeeSchedule, FaceVerificationLog
    from audittrail.models import AuditLog
    from audittrail.services import log_action

    lock_schedule_scope(shift.office_id)
    shift = type(shift).objects.select_for_update().get(pk=shift.pk)
    now = timezone.now()
    today = timezone.localdate(now, timezone=office_timezone(shift.office))
    result = GenerationResult()

    # Query future generated schedules for this shift without attendance records.
    # CONTRACT-sourced schedules are owned by the per-employee contract feature and must
    # never be cancelled or recreated by the branch-wide Shift General Schedule sync.
    future_generated = EmployeeSchedule.objects.filter(
        shift=shift,
        scheduled_start_at__gt=now,
        schedule_source=EmployeeSchedule.ScheduleSource.GENERATED,
        attendance_record__isnull=True,
    ).exclude(timing_override=True).exclude(
        Exists(FaceVerificationLog.objects.filter(schedule_id=OuterRef("pk")))
    )
    if effective_date is not None:
        future_generated = future_generated.filter(work_date__gte=effective_date)

    targets = set(shift.target_assignments.values_list("pk", flat=True))
    rec_start = shift.recurrence_start_date or today
    rec_end = shift.recurrence_end_date or today

    # Check each future live generated schedule
    for sched in future_generated.filter(status__in=EmployeeSchedule.LIVE_STATUSES):
        if individual_timing_reason(sched, previous_shift or shift):
            continue
        reason = _recurrence_exclusion(sched, shift, targets)
        if reason:
            previous_status = sched.status
            sched.status = EmployeeSchedule.Status.CANCELLED
            sched.cancellation_reason = EmployeeSchedule.CancellationReason.SHIFT_SYNC
            sched.notes = f"{sched.notes}\nCancelled: {reason}".strip()
            sched.save(update_fields=["status", "cancellation_reason", "notes", "updated_at"])
            log_action(actor_user=actor_user, office=shift.office, action=AuditLog.Action.UPDATE,
                       entity_type="EmployeeSchedule", object_id=sched.pk, before_data={"status": previous_status},
                       after_data={"status": sched.status}, reason=reason)
            result.cancelled_count += 1

    # Now generate schedules for the valid period (from max(today, rec_start) to rec_end)
    gen_start = max(today, rec_start, effective_date or today)
    if shift.is_active and shift.recurring_schedule_enabled and gen_start <= rec_end:
        gen_res = generate_schedules_for_shift(
            shift,
            actor_user=actor_user,
            start_date=gen_start,
            end_date=rec_end,
            previous_shift=previous_shift,
        )
        result.created_count += gen_res.created_count
        result.skipped_existing_count += gen_res.skipped_existing_count
        result.skipped_holiday_count += gen_res.skipped_holiday_count
        result.skipped_non_working_day_count += gen_res.skipped_non_working_day_count
        result.conflict_count += gen_res.conflict_count
        result.conflicts.extend(gen_res.conflicts)
        result.restored_count += gen_res.restored_count

    return result


def holiday_exists(prefix=""):
    """Correlate an active calendar entry without multiplying rows on overlaps."""
    return Exists(holidays_on(OuterRef(prefix + "shift__office_id"), OuterRef(prefix + "work_date")))


def holiday_today(assignment):
    if assignment is None:
        return False
    office = assignment.position.office
    day = timezone.localdate(timezone=office_timezone(office))
    return holidays_on(office, day).exists()


@schedule_atomic()
def sync_holiday_schedules(holiday=None, office=None, actor_user=None) -> GenerationResult:
    """Synchronize future schedules affected by Holiday additions, changes, or removals.

    CONTRACT schedules use the per-employee contract lifecycle and are never
    cancelled or restored by this branch-wide holiday synchronization. Generated
    Shift General Schedules retain the existing holiday behavior, including
    preserving worked, historical, manual, and manually cancelled rows.
    """
    # Contract schedules are owned by employees.services.contract_scheduling. Only
    # generated Shift General Schedules are changed by this branch-wide sync.
    from attendance.models import EmployeeSchedule, FaceVerificationLog, Holiday, Shift
    from django.utils import timezone

    now = timezone.now()
    today = timezone.localdate(now)
    result = GenerationResult()

    # Contract schedules are owned by employees.services.contract_scheduling. Only
    # generated Shift General Schedules are changed by this branch-wide sync.
    from employees.models import Employee
    from employees.services.contract_scheduling import sync_contract_holiday_schedules

    lock_sqlite_schedule_writer()
    holidays_qs = Holiday.objects.filter(is_active=True, end_date__gte=today)
    if holiday is not None and holiday.pk:
        holidays_qs = holidays_qs.filter(pk=holiday.pk)
    elif office is not None:
        holidays_qs = holidays_qs.filter(Q(office__isnull=True) | Q(office=office))

    for hol in holidays_qs:
        sched_scope = Q(shift__office__isnull=False)
        if hol.office_id is not None:
            sched_scope = Q(shift__office_id=hol.office_id)

        target_schedules = EmployeeSchedule.objects.filter(
            sched_scope,
            work_date__gte=max(today, hol.start_date),
            work_date__lte=hol.end_date,
            scheduled_start_at__gt=now,
            schedule_source=EmployeeSchedule.ScheduleSource.GENERATED,
            status=EmployeeSchedule.Status.SCHEDULED,
            attendance_record__isnull=True,
        ).exclude(Exists(FaceVerificationLog.objects.filter(schedule_id=OuterRef("pk"))))
        for sched in lock_base_rows(target_schedules.order_by("pk")):
            if sched.scheduled_start_at <= timezone.now():
                continue
            if individual_timing_reason(sched, sched.shift):
                continue
            sched.status = EmployeeSchedule.Status.CANCELLED
            sched.cancelled_by_holiday = hol
            sched.cancellation_reason = EmployeeSchedule.CancellationReason.HOLIDAY
            sched.notes = f"{sched.notes}\nAutomatically cancelled due to holiday: {hol.name} ({hol.scope_label})".strip()
            sched.save(update_fields=["status", "cancelled_by_holiday", "cancellation_reason", "notes", "updated_at"])
            result.cancelled_count += 1

    holiday_cancelled_qs = EmployeeSchedule.objects.filter(
        EmployeeSchedule.holiday_cancellation(),
        work_date__gte=today,
        scheduled_start_at__gt=now,
        attendance_record__isnull=True,
        schedule_source=EmployeeSchedule.ScheduleSource.GENERATED,
    ).exclude(Exists(FaceVerificationLog.objects.filter(schedule_id=OuterRef("pk"))))
    if holiday is not None and holiday.pk:
        holiday_cancelled_qs = holiday_cancelled_qs.filter(cancelled_by_holiday=holiday)
    elif office is not None:
        holiday_cancelled_qs = holiday_cancelled_qs.filter(shift__office=office)

    candidates = holiday_cancelled_qs.select_related("shift", "cancelled_by_holiday", "employee_assignment__employee")
    for sched in lock_base_rows(candidates.order_by("pk")):
        active_hols = holidays_on(sched.shift.office, sched.work_date)
        if active_hols.exists():
            current_hol = active_hols.first()
            if sched.cancelled_by_holiday_id != current_hol.pk:
                sched.cancelled_by_holiday = current_hol
                sched.save(update_fields=["cancelled_by_holiday", "updated_at"])
            continue

        shift = sched.shift
        if individual_timing_reason(sched, shift):
            continue
        if (
            shift.is_active
            and shift.recurring_schedule_enabled
            and shift.recurrence_start_date
            and shift.recurrence_end_date
            and shift.recurrence_start_date <= sched.work_date <= shift.recurrence_end_date
            and sched.work_date.weekday() in shift.working_days_list
        ):
            assignment = sched.employee_assignment
            if (
                assignment.employee.employment_status == "active"
                and assignment.is_effective_active_on(sched.work_date)
                and assignment.position.office_id == shift.office_id
            ):
                if shift.target_assignment_mode == "specific" and not shift.target_assignments.filter(pk=assignment.pk).exists():
                    continue

                snapshot = build_schedule_snapshot(shift, sched.work_date)
                if min(sched.scheduled_start_at, snapshot.start) <= timezone.now():
                    continue
                clash = overlapping_schedules(
                    assignment.employee_id, snapshot.start, snapshot.end, exclude_pk=sched.pk
                ).first()
                if clash is not None:
                    result.conflict_count += 1
                    continue

                sched.status = EmployeeSchedule.Status.SCHEDULED
                sched.cancelled_by_holiday = None
                sched.cancellation_reason = ""
                sched.apply_snapshot(snapshot)
                sched.notes = f"{sched.notes}\nRestored: Holiday is no longer active.".strip()
                sched.save(
                    update_fields=[
                        "status", "cancelled_by_holiday", "scheduled_start_at",
                        "scheduled_break_start_at", "scheduled_break_end_at",
                        "scheduled_end_at", "grace_period_minutes",
                        "early_checkin_window_minutes", "cancellation_reason", "notes", "updated_at",
                    ]
                )
                result.restored_count += 1

    contract_schedules = EmployeeSchedule.objects.filter(
        schedule_source=EmployeeSchedule.ScheduleSource.CONTRACT,
        work_date__gte=today,
    )
    if holiday is not None and holiday.pk:
        covered = Q(work_date__range=(holiday.start_date, holiday.end_date))
        if holiday.office_id is not None:
            covered &= Q(shift__office_id=holiday.office_id)
        contract_schedules = contract_schedules.filter(covered | Q(cancelled_by_holiday=holiday))
    elif office is not None:
        contract_schedules = contract_schedules.filter(shift__office=office)
    employee_ids = contract_schedules.order_by("employee_assignment__employee_id").values_list(
        "employee_assignment__employee_id", flat=True
    ).distinct()
    for employee_id in employee_ids:
        employee = Employee.objects.filter(pk=employee_id).first()
        if employee is None:
            continue
        contract_result = sync_contract_holiday_schedules(
            employee, today=today, holiday=holiday, office=office
        )
        result.cancelled_count += contract_result.cancelled_count
        result.restored_count += contract_result.restored_count
        result.conflict_count += contract_result.conflict_count
        result.conflicts.extend(contract_result.conflicts)

    return result

