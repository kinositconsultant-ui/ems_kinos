"""Four-event attendance workflow: CHECK_IN -> BREAK_OUT -> BREAK_IN -> CHECK_OUT.

The default event is derived
from the events already stored for the schedule's AttendanceRecord, the schedule
snapshot, and the policy. Server time is the only time source. Nothing here invents
a missing event or a missing timestamp.

Event type values keep their historical stored names: ``break_start`` is shown as
"Break Out" and ``break_end`` as "Break In".
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

from django.db.models import F, Max, Q
from django.utils import timezone

from attendance.services.scheduling import AmbiguousAttendancePolicy, office_timezone, policy_for, schedule_access

CHECK_IN = "check_in"
BREAK_OUT = "break_start"
BREAK_IN = "break_end"
CHECK_OUT = "check_out"
SEQUENCE = (CHECK_IN, BREAK_OUT, BREAK_IN, CHECK_OUT)
LABELS = {
    CHECK_IN: "Check In",
    BREAK_OUT: "Break Out",
    BREAK_IN: "Break In",
    CHECK_OUT: "Check Out",
}

# A second scan this soon after a stored event is treated as a double click / retry and
# rejected; otherwise it would be read as the *next* event in the sequence.
EVENT_COOLDOWN_SECONDS = 60
logger = logging.getLogger(__name__)
MISSING_EVENTS_NOTE = "Missing required events: "
AUTOMATIC_ABSENCE_NOTE = "Marked absent at attendance closing: no check-in recorded."


def attendance_indicator_filter(status):
    from attendance.models import AttendanceRecord

    if status == AttendanceRecord.Status.HOLIDAY:
        from attendance.services.scheduling import holiday_exists

        return Q(status=status) | Q(holiday_exists("schedule__"))
    if status == AttendanceRecord.Status.LATE:
        return Q(late_minutes__gt=0) | Q(status=status)
    if status == AttendanceRecord.Status.PRESENT:
        return Q(first_check_in_at__isnull=False) & ~Q(status=AttendanceRecord.Status.ON_LEAVE)
    if status == AttendanceRecord.BUSINESS_TRIP:
        return Q(business_trip_request__isnull=False)
    if status == AttendanceRecord.EARLY_DEPARTURE:
        return Q(first_check_in_at__isnull=False, last_check_out_at__lt=F("schedule__scheduled_end_at"))
    return Q(status=status)


HOLIDAY_MESSAGE = "Today is a holiday. You have no scheduled working attendance today."


def lock_holiday_calendar():
    """Serialize even inserts into an empty calendar inside the writer transaction.

    SQLite already holds the writer lock. PostgreSQL SHARE lets attendance
    transactions run together but excludes calendar DML until commit.
    """
    from django.db import connection
    from attendance.models import Holiday

    if connection.vendor == "postgresql":
        table = connection.ops.quote_name(Holiday._meta.db_table)
        with connection.cursor() as cursor:
            cursor.execute(f"LOCK TABLE {table} IN SHARE MODE")


class EventRejected(Exception):
    """The capture request cannot store an event in the current state."""

    def __init__(self, stage, message, status=409):
        super().__init__(message)
        self.stage = stage
        self.message = message
        self.status = status


@dataclass(frozen=True)
class SessionState:
    next_type: str | None
    next_label: str
    last_event_type: str | None
    last_event_label: str
    last_event_at: object
    complete: bool


def recorded_events(record):
    """First stored event of each required type, keyed by type."""
    found = {}
    if record is None or record.pk is None:
        return found
    events = getattr(record, "report_punches", None)
    if events is None:
        events = record.events.filter(event_type__in=SEQUENCE).order_by("occurred_at", "pk")
    for event in events:
        found.setdefault(event.event_type, event)
    return found


def is_session_complete(record):
    if record is None:
        return False
    return record.last_check_out_at is not None or CHECK_OUT in recorded_events(record)


def next_event_type(record):
    return next_required_event(recorded_times(record, recorded_events(record)))


def next_required_event(times):
    if CHECK_OUT in times:
        return None
    for kind in SEQUENCE:
        if kind not in times:
            return kind
    return None


def session_state(record) -> SessionState:
    times = recorded_times(record, recorded_events(record))
    nxt = next_required_event(times)
    last = max(times, key=times.get, default=None)
    return SessionState(
        next_type=nxt,
        next_label=LABELS.get(nxt, "Session complete"),
        last_event_type=last,
        last_event_label=LABELS.get(last, ""),
        last_event_at=times.get(last),
        complete=CHECK_OUT in times,
    )


def attendance_policy_for_schedule(schedule, record=None):
    if record is not None and record.attendance_policy_id:
        return record.attendance_policy
    return policy_for(schedule.shift.office, schedule.work_date, shift=schedule.shift)


def attendance_closing_at(end_at, office, policy):
    """Return the exclusive closing instant in UTC for a configured policy."""
    from attendance.models import AttendancePolicy

    if policy is None:
        return None
    minutes = policy.closing_after_end_minutes
    if minutes is not None:
        end_utc = end_at.astimezone(UTC)
        latest = datetime.max.replace(tzinfo=UTC)
        if minutes > (latest - end_utc) // timedelta(minutes=1):
            return latest
        return end_utc + timedelta(minutes=minutes)
    if policy.closing_mode == AttendancePolicy.ClosingMode.END_OF_DAY:
        tz = office_timezone(office)
        end_date = timezone.localdate(end_at, timezone=tz)
        midnight = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=tz)
        return midnight.astimezone(UTC)
    return None


def schedule_attendance_eligibility():
    return (
        (Q(shift__is_active=True) | Q(scheduled_start_at__lte=F("shift__deactivated_at")))
        & Q(
            employee_assignment__position__office=F("shift__office"),
            employee_assignment__start_date__lte=F("work_date"),
        )
        & (Q(employee_assignment__end_date__isnull=True) | Q(employee_assignment__end_date__gte=F("work_date")))
        & (Q(employee_assignment__employee__contract_end_date__isnull=True)
           | Q(employee_assignment__employee__contract_end_date__gte=F("work_date")))
    )


@schedule_access()
def schedule_candidates(employee, device, now):
    """Published schedules for this employee/device whose attendance window includes ``now``."""
    from attendance.models import AttendancePolicy, AttendanceRecord, EmployeeSchedule

    office = device.office
    today = timezone.localdate(now, timezone=office_timezone(office))
    max_minutes = AttendancePolicy.objects.aggregate(
        maximum=Max("closing_after_end_minutes"),
    )["maximum"] or 0
    # Allow a local day for retained midnight rules, including timezone transitions.
    earliest = datetime.min.replace(tzinfo=UTC)
    lookback = max(max_minutes, 2 * 24 * 60)
    earliest_end = now - timedelta(minutes=min(lookback, (now - earliest) // timedelta(minutes=1)))
    schedules = (
        EmployeeSchedule.objects.filter(
            schedule_attendance_eligibility(),
            employee_assignment__employee=employee,
            shift__office=office,
            work_date__lte=today,
            scheduled_end_at__gte=earliest_end,
            status=EmployeeSchedule.Status.SCHEDULED,
        )
        .select_related("employee_assignment__employee", "employee_assignment__position__office", "shift__office")
        .order_by("scheduled_start_at")
    )
    records = {
        r.schedule_id: r for r in AttendanceRecord.objects.filter(schedule__in=schedules)
        .select_related("attendance_policy")
    }
    open_sessions, completed = [], []
    for schedule in schedules:
        opens = schedule.scheduled_start_at - timedelta(minutes=schedule.effective_early_checkin_minutes)
        if now < opens:
            continue
        if schedule.is_holiday:
            continue
        record = records.get(schedule.pk)
        try:
            policy = attendance_policy_for_schedule(schedule, record)
        except AmbiguousAttendancePolicy as exc:
            raise EventRejected("policy", str(exc)) from exc
        closes = attendance_closing_at(schedule.scheduled_end_at, office, policy)
        if closes is None:
            if now <= schedule.scheduled_end_at:
                # Let the normal policy rejection record verification evidence for this schedule.
                open_sessions.append((schedule, record))
            continue
        if now >= closes:
            continue
        if record is not None and is_session_complete(record):
            completed.append((schedule, record))
        else:
            open_sessions.append((schedule, record))
    return open_sessions, completed


def decide_next_event(schedule, record, now, policy, *, requested_action=None):
    """Return the event type the kiosk should store now, or raise ``EventRejected``."""
    from attendance.models import AttendanceRecord

    if schedule.is_holiday:
        raise EventRejected("holiday", HOLIDAY_MESSAGE)
    closes = attendance_closing_at(schedule.scheduled_end_at, schedule.shift.office, policy)
    if closes is None:
        raise EventRejected("policy", "No configured attendance closing policy applies to this shift and work date.")
    if now >= closes:
        raise EventRejected("schedule", "The operational window for this schedule has ended.")
    if record is not None and (
        record.status in (AttendanceRecord.Status.ABSENT, AttendanceRecord.Status.ON_LEAVE,
                          AttendanceRecord.Status.HOLIDAY, AttendanceRecord.Status.REST_DAY)
        or record.leave_request_id or record.reviewed_at is not None or record.reviewed_by_id is not None
        or record.review_status in (AttendanceRecord.ReviewStatus.APPROVED, AttendanceRecord.ReviewStatus.REJECTED)
        or (record.status == AttendanceRecord.Status.INCOMPLETE
            and any(line.startswith(MISSING_EVENTS_NOTE) for line in record.remarks.splitlines()))
    ):
        raise EventRejected("schedule", "Attendance has already been finalized. Ask HR for a correction.")
    times = recorded_times(record, recorded_events(record))
    if requested_action not in (None, CHECK_OUT):
        raise EventRejected("action", "The requested attendance action is invalid.")
    if CHECK_OUT in times:
        raise EventRejected("duplicate", "Check Out is already recorded for this schedule.")
    if timestamp_issue(times):
        raise EventRejected("schedule", "The recorded event order requires an attendance correction.")

    if CHECK_IN not in times:
        if requested_action:
            raise EventRejected("action", "Explicit checkout requires an open session with a recorded Check In.")
        earliest = schedule.scheduled_start_at - timedelta(minutes=schedule.effective_early_checkin_minutes)
        if now < earliest:
            raise EventRejected("schedule", "Check In is not open yet for this schedule.")
        return CHECK_IN

    last = max(times, key=times.get)
    elapsed = (now - times[last]).total_seconds()
    if elapsed < 0:
        raise EventRejected("duplicate", "The server time is earlier than the last recorded event.")
    if requested_action:
        return requested_action
    if elapsed < EVENT_COOLDOWN_SECONDS:
        raise EventRejected(
            "duplicate",
            f"{LABELS[last]} was already recorded at "
            f"{timezone.localtime(times[last]):%H:%M:%S}. Wait before scanning again.",
        )
    next_type = next_required_event(times)
    if any(kind in times for kind in SEQUENCE[SEQUENCE.index(next_type) + 1:]):
        raise EventRejected("schedule", "Recorded events skip a required step. Use Final Check Out to close the session.")
    return next_type


def apply_event_to_record(record, schedule, event_type, now, policy):
    """Update the AttendanceRecord fields that depend on the event that was just stored."""
    from attendance.models import AttendanceRecord

    if event_type == CHECK_IN:
        late_after_start = max(0, int((now - schedule.scheduled_start_at).total_seconds() // 60))
        record.first_check_in_at = now
        grace = schedule.effective_grace_minutes or 0
        # Late minutes are measured after the grace period ends, not after the
        # scheduled start time. A check-in inside the grace window is on time.
        late_minutes = max(0, late_after_start - grace)
        record.late_minutes = late_minutes
        record.attendance_policy = policy
        if late_minutes > 0:
            record.status = AttendanceRecord.Status.LATE
            if record.business_trip_request_id:
                record.review_status = AttendanceRecord.ReviewStatus.PENDING
            note = (
                f"Late arrival: {late_minutes} minute(s) after the grace period "
                f"({grace} minute(s)) ended."
            )
            record.remarks = (
                f"{record.remarks}\n{note}".strip() if record.remarks else note
            )
        else:
            record.status = AttendanceRecord.Status.PRESENT
    elif event_type == CHECK_OUT:
        record.last_check_out_at = now
        if not (record.leave_request_id or record.business_trip_request_id):
            reason = incomplete_reason(record)
            if reason:
                set_incomplete(record, reason)
            elif record.late_minutes:
                record.review_status = AttendanceRecord.ReviewStatus.PENDING
    return record


def recalculate_record(record, schedule=None):
    """Work minutes from the *stored* events: (check_in..break_out) + (break_in..check_out).

    The break interval is never counted as work. With any required event missing the
    total is not final, so it stays 0 instead of being estimated.
    """
    schedule = schedule or record.schedule
    facts = attendance_facts(record)
    record.total_work_minutes = facts.final_minutes or 0
    record.early_leave_minutes = max(0, int(
        (schedule.scheduled_end_at - facts.checkout_at).total_seconds() // 60
    )) if facts.checkout_at else 0
    return record


def recorded_times(record, events):
    times = {kind: event.occurred_at for kind, event in events.items()}
    if record is not None:
        if record.first_check_in_at:
            times.setdefault(CHECK_IN, record.first_check_in_at)
        if record.last_check_out_at:
            times.setdefault(CHECK_OUT, record.last_check_out_at)
    return times


def timestamp_issue(times):
    previous = None
    for kind in SEQUENCE:
        if kind in times:
            current = times[kind]
            if previous is not None and current < previous:
                return "Required attendance events are out of chronological order."
            previous = current
    if times and CHECK_IN not in times:
        return "Attendance evidence exists without a recorded Check In."
    return ""


@dataclass(frozen=True)
class AttendanceFacts:
    missing: tuple[str, ...]
    issue: str
    checkout_at: datetime | None
    confirmed_minutes: int | None
    final_minutes: int | None


def attendance_facts(record):
    times = recorded_times(record, recorded_events(record))
    missing = tuple(LABELS[kind] for kind in SEQUENCE if kind not in times)
    issue = timestamp_issue(times)
    intervals = [
        times[end].astimezone(UTC) - times[start].astimezone(UTC)
        for start, end in ((CHECK_IN, BREAK_OUT), (BREAK_IN, CHECK_OUT))
        if start in times and end in times
    ]
    confirmed = int(sum(interval.total_seconds() for interval in intervals) // 60) if intervals and not issue else None
    return AttendanceFacts(missing, issue, times.get(CHECK_OUT), confirmed, confirmed if not missing else None)


def incomplete_reason(record, facts=None):
    facts = facts or attendance_facts(record)
    parts = [MISSING_EVENTS_NOTE + ", ".join(facts.missing) + "."] if facts.missing else []
    if facts.issue:
        parts.append(facts.issue)
    return " ".join(parts)


def set_incomplete(record, reason):
    """Classify evidence while preserving any existing review state."""
    from attendance.models import AttendanceRecord

    record.status = AttendanceRecord.Status.INCOMPLETE
    if reason not in (record.remarks or ""):
        record.remarks = f"{record.remarks}\n{reason}".strip()
    return record


def finalization_outcome(record):
    """Return the closing status and informational reasons for incomplete evidence."""
    from attendance.models import AttendanceEvent, AttendanceRecord
    from employee_requests.models import EmployeeRequest

    status = AttendanceRecord.Status
    review = AttendanceRecord.ReviewStatus
    if record is None:
        return status.ABSENT, None
    if (
        record.business_trip_request_id
        or record.leave_request_id
        or record.status in (status.ABSENT, status.ON_LEAVE, status.HOLIDAY, status.REST_DAY)
        or record.reviewed_at is not None
        or record.reviewed_by_id is not None
        or record.review_status in (review.APPROVED, review.REJECTED)
    ):
        return None, None

    events = set(record.events.values_list("event_type", "source"))
    if any(source == AttendanceEvent.Source.APPROVED_CORRECTION for _, source in events):
        return None, None
    if record.requests.filter(
        request_type=EmployeeRequest.RequestType.ATTENDANCE_CORRECTION,
        status=EmployeeRequest.Status.APPROVED,
    ).filter(Q(processed_at__isnull=False) | Q(schedule_processed_at__isnull=False)).exists():
        return None, None

    if record.status == status.INCOMPLETE:
        return None, None
    if events or record.first_check_in_at or record.last_check_out_at:
        # Preserve historical summary-only records that already have both timestamps.
        if not events and record.first_check_in_at and record.last_check_out_at:
            return None, None
        reason = incomplete_reason(record)
        return (status.INCOMPLETE, reason) if reason else (None, None)
    if record.review_status == review.PENDING:
        return None, None
    return status.ABSENT, None


@schedule_access()
def mark_incomplete_sessions(now=None, dry_run=False, start_date=None, end_date=None):
    """Reconcile ended published schedules within optional inclusive work-date bounds."""
    from django.db import connection, transaction
    from attendance.models import AttendanceRecord, EmployeeSchedule
    from attendance.services.scheduling import holiday_exists, lock_base_rows

    now = now or timezone.now()

    schedules = EmployeeSchedule.objects.filter(
        ~holiday_exists(),
        status=EmployeeSchedule.Status.SCHEDULED,
        scheduled_end_at__lte=now,
    ).order_by("pk")
    if start_date is not None:
        schedules = schedules.filter(work_date__gte=start_date)
    if end_date is not None:
        schedules = schedules.filter(work_date__lte=end_date)

    flagged = 0
    with transaction.atomic():
        if not dry_run:
            if connection.vendor == "sqlite":
                # Acquire SQLite's writer lock before reading the attendance snapshot.
                EmployeeSchedule.objects.filter(pk__isnull=True).update(status=F("status"))
            lock_holiday_calendar()
            schedules = lock_base_rows(schedules)
        for schedule in schedules.iterator():
            records = AttendanceRecord.objects.filter(schedule=schedule)
            if not dry_run:
                records = records.select_for_update()
            record = records.first()
            outcome, reason = finalization_outcome(record)
            if outcome is None:
                continue
            if outcome == AttendanceRecord.Status.ABSENT and not EmployeeSchedule.objects.filter(
                schedule_attendance_eligibility(), pk=schedule.pk,
            ).exists():
                continue
            try:
                policy = attendance_policy_for_schedule(schedule, record)
            except AmbiguousAttendancePolicy as exc:
                logger.warning("Skipping attendance finalization for schedule %s: %s", schedule.pk, exc)
                continue
            closes = attendance_closing_at(schedule.scheduled_end_at, schedule.shift.office, policy)
            if closes is None:
                logger.warning(
                    "Skipping attendance finalization for schedule %s (work date %s, office %s, shift %s): "
                    "configure an applicable attendance closing policy.",
                    schedule.pk, schedule.work_date, schedule.shift.office_id, schedule.shift_id,
                )
                continue
            if now < closes:
                continue
            if dry_run:
                flagged += 1
                continue
            if outcome == AttendanceRecord.Status.INCOMPLETE:
                set_incomplete(record, reason)
                record.save(update_fields=["status", "remarks", "updated_at"])
            elif record is None:
                _, created = AttendanceRecord.objects.get_or_create(
                    schedule=schedule, defaults={"status": outcome, "remarks": AUTOMATIC_ABSENCE_NOTE},
                )
                if not created:
                    continue
            else:
                record.status = outcome
                record.review_status = AttendanceRecord.ReviewStatus.NOT_REQUIRED
                if AUTOMATIC_ABSENCE_NOTE not in (record.remarks or ""):
                    record.remarks = f"{record.remarks or ''}\n{AUTOMATIC_ABSENCE_NOTE}".strip()
                record.save(update_fields=["status", "review_status", "remarks", "updated_at"])
            flagged += 1
    return flagged
