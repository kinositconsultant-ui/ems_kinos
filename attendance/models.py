from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, router, transaction
from django.db.models import Q
from django.utils import timezone
import uuid

from .services.scheduling import (
    DEFAULT_WORKING_DAYS,
    REQUIRED_EVENT_COUNT,
    SCHEDULE_TIMING_FIELDS,
    SHIFT_TIMING_FIELDS,
    ShiftTimingError,
    build_schedule_snapshot,
    compute_shift_metrics,
    assignment_position_label,
    format_local,
    format_attendance_duration,
    format_minutes,
    format_working_days,
    overlapping_schedules,
    saved_interval_minutes,
)


def default_working_days():
    return list(DEFAULT_WORKING_DAYS)


SHIFT_SYNC_FIELDS = frozenset((*SHIFT_TIMING_FIELDS, "is_active", "office_id", "office",
                              "recurring_schedule_enabled", "recurrence_start_date", "recurrence_end_date",
                              "working_days", "target_assignment_mode"))


class ShiftQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if SHIFT_SYNC_FIELDS.intersection(kwargs) and self.filter(schedules__isnull=False).exists():
            raise ValidationError("Use the Shift edit workflow to change a Shift with saved schedules.")
        return super().update(**kwargs)


class Shift(models.Model):
    objects = ShiftQuerySet.as_manager()
    """Reusable work-pattern template (times of day only, no dates).

    Break duration and "crosses midnight" are derived from the times; they are never
    entered by hand, so they cannot contradict start/end/break times.
    """

    class TargetAssignmentMode(models.TextChoices):
        ALL_ELIGIBLE = "all", "All active eligible employees in office"
        SPECIFIC = "specific", "Specific employee assignments"

    REQUIRED_EVENT_COUNT = REQUIRED_EVENT_COUNT

    office = models.ForeignKey("organization.Office", on_delete=models.PROTECT, related_name="shifts")
    shift_code = models.CharField(max_length=30, help_text="Unique within the office, e.g. MORNING.")
    name = models.CharField(max_length=100)
    start_time = models.TimeField(help_text="Time employees are expected to start work (Check In).")
    end_time = models.TimeField(help_text="Time the shift ends (Check Out). Earlier than the start means the shift ends the next day.")
    break_start_time = models.TimeField(null=True, blank=True, help_text="Planned start of the break (Break Out).")
    break_end_time = models.TimeField(null=True, blank=True, help_text="Planned end of the break (Break In).")
    crosses_midnight = models.BooleanField(default=False, editable=False)
    break_duration_minutes = models.PositiveSmallIntegerField(default=0, editable=False)
    grace_period_minutes = models.PositiveSmallIntegerField(
        default=0, help_text="Minutes after the start time that are still on time. Arriving later is recorded as Late."
    )
    early_checkin_window_minutes = models.PositiveSmallIntegerField(
        default=60, help_text="How many minutes before the start time an employee may already Check In."
    )
    is_active = models.BooleanField(default=True, help_text="Inactive shifts cannot be used for new schedules.")
    deactivated_at = models.DateTimeField(null=True, blank=True, editable=False)

    # General Schedule (Recurring Work Schedule) fields:
    recurring_schedule_enabled = models.BooleanField(
        default=False,
        help_text="Generate routine employee schedules automatically from this shift.",
    )
    recurrence_start_date = models.DateField(
        null=True,
        blank=True,
        help_text="Start date for automatic schedule generation.",
    )
    recurrence_end_date = models.DateField(
        null=True,
        blank=True,
        help_text="End date for automatic schedule generation (up to 1 year from start date).",
    )
    working_days = models.JSONField(
        default=default_working_days,
        blank=True,
        help_text="List of working day integers: 0=Monday .. 4=Friday, 5=Saturday, 6=Sunday.",
    )
    target_assignment_mode = models.CharField(
        max_length=20,
        choices=TargetAssignmentMode.choices,
        default=TargetAssignmentMode.ALL_ELIGIBLE,
        help_text="Target all active eligible employees in the shift's office, or choose specific assignments.",
    )
    target_assignments = models.ManyToManyField(
        "employees.EmployeeAssignment",
        blank=True,
        related_name="target_shifts",
        help_text="Specific assignments targeted when mode is specific.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["office__office_name", "start_time"]
        constraints = [
            models.UniqueConstraint(fields=["office", "shift_code"], name="unique_shift_code_per_office")
        ]

    def metrics(self):
        return compute_shift_metrics(self.start_time, self.end_time, self.break_start_time, self.break_end_time)

    def clean(self):
        super().clean()
        if self.pk and self.attendance_policies.exclude(office__isnull=True).exclude(office_id=self.office_id).exists():
            raise ValidationError({"office": "This shift has attendance policies scoped to its current office."})
        if self.start_time is not None and self.end_time is not None:
            try:
                self.metrics()
            except ShiftTimingError as exc:
                raise ValidationError({exc.field: exc.message})

        if self.recurring_schedule_enabled:
            rec_errors = {}
            if not self.recurrence_start_date:
                rec_errors["recurrence_start_date"] = "Recurrence start date is required when General Schedule is enabled."
            if not self.recurrence_end_date:
                rec_errors["recurrence_end_date"] = "Recurrence end date is required when General Schedule is enabled."
            if self.recurrence_start_date and self.recurrence_end_date:
                if self.recurrence_end_date < self.recurrence_start_date:
                    rec_errors["recurrence_end_date"] = "Recurrence end date cannot be earlier than start date."
                elif (self.recurrence_end_date - self.recurrence_start_date).days > 366:
                    rec_errors["recurrence_end_date"] = "Recurrence end date cannot be more than one year from start date."

            w_days = self.working_days
            if not w_days:
                rec_errors["working_days"] = "At least one working day must be selected."
            else:
                for d in w_days:
                    try:
                        val = int(d)
                        if not (0 <= val <= 6):
                            raise ValueError()
                    except (ValueError, TypeError):
                        rec_errors["working_days"] = "Working days must be integers between 0 (Monday) and 6 (Sunday)."
                        break
            if rec_errors:
                raise ValidationError(rec_errors)

    def save(self, *args, **kwargs):
        synchronize = kwargs.pop("_schedule_sync", False)
        update_fields = kwargs.get("update_fields")
        if self.pk and not self._state.adding and not synchronize and self.schedules.exists():
            checked = SHIFT_SYNC_FIELDS - {"office"}
            if update_fields is not None:
                checked = checked.intersection(update_fields)
                if "office" in update_fields:
                    checked = checked.union({"office_id"})
            if checked:
                old = type(self).objects.filter(pk=self.pk).values(*checked).first()
                if old and any(old[field] != getattr(self, field) for field in checked):
                    raise ValidationError("Use the Shift edit workflow to change a Shift with saved schedules.")
        if self.start_time is not None and self.end_time is not None:
            self.crosses_midnight = self.end_time < self.start_time
            try:
                self.break_duration_minutes = self.metrics().break_minutes
            except ShiftTimingError:
                pass  # clean() reports it; legacy rows without break times keep their old value.
        if update_fields is not None and set(update_fields).intersection(SHIFT_TIMING_FIELDS):
            kwargs["update_fields"] = {*update_fields, "crosses_midnight", "break_duration_minutes"}
        super().save(*args, **kwargs)

    @property
    def working_days_list(self) -> list[int]:
        if not self.working_days:
            return default_working_days()
        try:
            return sorted(set(int(d) for d in self.working_days if 0 <= int(d) <= 6))
        except (ValueError, TypeError):
            return default_working_days()

    @property
    def working_days_display(self) -> str:
        return format_working_days(self.working_days_list)

    @property
    def recurring_schedule_display(self) -> str:
        return "Enabled" if self.recurring_schedule_enabled else "Disabled"

    @property
    def recurrence_period_display(self) -> str:
        if self.recurrence_start_date and self.recurrence_end_date:
            return f"{self.recurrence_start_date} to {self.recurrence_end_date}"
        return "Not configured"

    @property
    def target_assignments_display(self) -> str:
        if self.target_assignment_mode == self.TargetAssignmentMode.ALL_ELIGIBLE:
            return f"All active eligible employees in {self.office.office_name}"
        count = self.target_assignments.count() if self.pk else 0
        return f"{count} specific assignment{'s' if count != 1 else ''}"


    @property
    def has_break_times(self):
        return self.break_start_time is not None and self.break_end_time is not None

    @property
    def scheduled_work_minutes(self):
        try:
            return self.metrics().work_minutes
        except ShiftTimingError:
            return None

    @property
    def time_range(self):
        suffix = " (+1 day)" if self.crosses_midnight else ""
        return f"{self.start_time:%H:%M}\u2013{self.end_time:%H:%M}{suffix}"

    @property
    def break_range(self):
        if not self.has_break_times:
            return "Not set"
        return f"{self.break_start_time:%H:%M}\u2013{self.break_end_time:%H:%M} ({self.break_duration_minutes} min)"

    @property
    def work_duration_display(self):
        work = self.scheduled_work_minutes
        return format_minutes(work) if work is not None else "Not set"

    @property
    def summary(self):
        """Human summary: Morning Shift / 08:30-17:30 / Break ... / work duration / events."""
        work = self.scheduled_work_minutes
        break_part = (
            f"{self.break_start_time:%H:%M}\u2013{self.break_end_time:%H:%M} ({self.break_duration_minutes} minutes)"
            if self.has_break_times
            else "not set"
        )
        end_note = " (next day)" if self.crosses_midnight else ""
        return {
            "name": self.name,
            "time_range": f"{self.start_time:%H:%M}\u2013{self.end_time:%H:%M}{end_note}",
            "break": break_part,
            "work_duration": format_minutes(work) if work is not None else "unknown until break times are set",
            "required_events": REQUIRED_EVENT_COUNT,
        }

    @property
    def is_in_use(self):
        return self.schedules.exists()

    def __str__(self):
        return f"{self.office.office_code} \u2014 {self.name}"


class EmployeeScheduleQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if set(SCHEDULE_TIMING_FIELDS).intersection(kwargs):
            kwargs.setdefault("timing_override", True)
        return super().update(**kwargs)


class EmployeeSchedule(models.Model):
    """One employee, one shift, one work date, with the times frozen at creation.

    The ``scheduled_*`` datetimes (and grace/early-check-in minutes) are a snapshot of
    the Shift template. Eligible future timings can be synchronized through a confirmed Shift edit.
    This status describes the schedule's lifecycle only; attendance outcomes such as
    present/late/absent live on AttendanceRecord.
    """
    objects = EmployeeScheduleQuerySet.as_manager()

    class Status(models.TextChoices):
        PLANNED = "planned", "Planned (draft)"
        SCHEDULED = "scheduled", "Published"
        CANCELLED = "cancelled", "Cancelled"
        COMPLETED = "completed", "Completed"

    class ScheduleSource(models.TextChoices):
        MANUAL = "manual", "Manual"
        GENERATED = "generated", "Generated from Shift"
        CONTRACT = "contract", "Generated from contract"

    class CancellationReason(models.TextChoices):
        MANUAL = "manual", "Manual cancellation"
        HOLIDAY = "holiday", "Holiday"
        SHIFT_SYNC = "shift_sync", "Shift synchronization"
        CONTRACT_SYNC = "contract_sync", "Contract schedule synchronization"
        APPROVED_LEAVE = "approved_leave", "Approved leave"
        ASSIGNMENT_TRANSITION = "assignment_transition", "Assignment transition"
        EMPLOYEE_DEACTIVATION = "employee_deactivation", "Employee deactivation"

    @property
    def is_contract_generated(self) -> bool:
        return self.schedule_source == self.ScheduleSource.CONTRACT

    employee_assignment = models.ForeignKey(
        "employees.EmployeeAssignment", on_delete=models.PROTECT, related_name="schedules"
    )
    shift = models.ForeignKey(Shift, on_delete=models.PROTECT, related_name="schedules")
    work_date = models.DateField()
    scheduled_start_at = models.DateTimeField()
    scheduled_break_start_at = models.DateTimeField(null=True, blank=True)
    scheduled_break_end_at = models.DateTimeField(null=True, blank=True)
    scheduled_end_at = models.DateTimeField()
    timing_override = models.BooleanField(
        null=True, default=None, editable=False,
        help_text="Whether this schedule's timing was explicitly set independently of its Shift.",
    )
    grace_period_minutes = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="Snapshot of the shift grace period when the schedule was created."
    )
    early_checkin_window_minutes = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="Snapshot of the shift early check-in window when the schedule was created."
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SCHEDULED)
    schedule_source = models.CharField(
        max_length=20,
        choices=ScheduleSource.choices,
        default=ScheduleSource.MANUAL,
        help_text="Source of the schedule: manual or generated from Shift General Schedule.",
    )
    cancelled_by_holiday = models.ForeignKey(
        "attendance.Holiday",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cancelled_schedules",
        help_text="Holiday that caused this generated schedule to be automatically cancelled.",
    )
    cancellation_reason = models.CharField(
        max_length=24,
        choices=CancellationReason.choices,
        blank=True,
        help_text="Structured reason for the current cancellation; blank means legacy provenance is unknown.",
    )
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="schedules_assigned"
    )
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["work_date", "scheduled_start_at"]
        permissions = [("correct_schedule_timing", "Can correct saved employee schedule timing")]
        indexes = [
            models.Index(fields=["work_date", "status"]),
            models.Index(fields=["shift", "work_date", "schedule_source"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(scheduled_end_at__gt=models.F("scheduled_start_at")),
                name="schedule_end_after_start",
            ),
            models.UniqueConstraint(
                fields=["employee_assignment", "scheduled_start_at"],
                condition=~Q(status="cancelled"),
                name="unique_assignment_schedule_start",
            ),
        ]

    LIVE_STATUSES = ("planned", "scheduled")

    def apply_snapshot(self, snapshot):
        self.scheduled_start_at = snapshot.start
        self.scheduled_break_start_at = snapshot.break_start
        self.scheduled_break_end_at = snapshot.break_end
        self.scheduled_end_at = snapshot.end
        self.grace_period_minutes = snapshot.grace_minutes
        self.early_checkin_window_minutes = snapshot.early_checkin_minutes
        self.timing_override = False
        self._from_shift_snapshot = True

    def save(self, *args, **kwargs):
        from_shift = kwargs.pop("_timing_from_shift", False) or getattr(self, "_from_shift_snapshot", False)
        fields = kwargs.get("update_fields")
        previous_status = None
        if self.pk and not self._state.adding:
            previous_status = type(self).objects.filter(pk=self.pk).values_list("status", flat=True).first()
        if (
            self.status == self.Status.CANCELLED
            and not self.cancellation_reason
            and (self._state.adding or previous_status != self.Status.CANCELLED)
        ):
            self.cancellation_reason = self.CancellationReason.MANUAL
            if fields is not None:
                kwargs["update_fields"] = {*fields, "cancellation_reason"}
                fields = kwargs["update_fields"]
        elif self.status != self.Status.CANCELLED and self.cancellation_reason:
            self.cancellation_reason = ""
            if fields is not None:
                kwargs["update_fields"] = {*fields, "cancellation_reason"}
                fields = kwargs["update_fields"]
        if self.pk and not self._state.adding and (fields is None or set(SCHEDULE_TIMING_FIELDS).intersection(fields)):
            if not from_shift:
                old = type(self).objects.filter(pk=self.pk).values(*SCHEDULE_TIMING_FIELDS).first()
                if old and any(old[field] != getattr(self, field) for field in SCHEDULE_TIMING_FIELDS):
                    self.timing_override = True
            if fields is not None:
                kwargs["update_fields"] = {*fields, "timing_override"}
        super().save(*args, **kwargs)
        self._from_shift_snapshot = False

    def take_snapshot(self):
        """Re-freeze the times from the current shift template (explicit reschedule only)."""
        self.apply_snapshot(build_schedule_snapshot(self.shift, self.work_date))

    @property
    def is_generated(self) -> bool:
        return self.schedule_source == self.ScheduleSource.GENERATED


    @property
    def effective_grace_minutes(self):
        return self.shift.grace_period_minutes if self.grace_period_minutes is None else self.grace_period_minutes

    @property
    def effective_early_checkin_minutes(self):
        if self.early_checkin_window_minutes is None:
            return self.shift.early_checkin_window_minutes
        return self.early_checkin_window_minutes

    @property
    def scheduled_work_minutes(self):
        minutes = self.saved_interval_minutes
        return minutes[0] - minutes[1] if minutes is not None else None

    @property
    def saved_interval_minutes(self):
        return saved_interval_minutes(
            self.scheduled_start_at, self.scheduled_break_start_at,
            self.scheduled_break_end_at, self.scheduled_end_at,
        )

    def clean(self):
        super().clean()
        errors = {}
        start, end = self.scheduled_start_at, self.scheduled_end_at
        if start and end and end <= start:
            errors["scheduled_end_at"] = "Scheduled end must be later than scheduled start."
        break_start, break_end = self.scheduled_break_start_at, self.scheduled_break_end_at
        if (break_start is None) != (break_end is None):
            errors["scheduled_break_end_at"] = "Break start and break end must be set together."
        elif break_start and break_end and start and end:
            if not (start < break_start < break_end < end):
                errors["scheduled_break_start_at"] = "The break must lie inside the scheduled working time."
        if self.employee_assignment_id and self.shift_id:
            assignment = self.employee_assignment
            if assignment.position.office_id != self.shift.office_id:
                errors["shift"] = "Shift office must match the employee assignment's office."
            if self.status in self.LIVE_STATUSES and self.work_date:
                contract_end = assignment.employee.contract_end_date
                if assignment.start_date > self.work_date or (
                    assignment.end_date and assignment.end_date < self.work_date
                ):
                    errors["employee_assignment"] = "The assignment is not active on the selected work date."
                elif contract_end is not None and self.work_date > contract_end:
                    errors["employee_assignment"] = (
                        f"The work date is after the employee's contract end date ({contract_end})."
                    )
            if self.status in self.LIVE_STATUSES and start and end:
                clash = overlapping_schedules(assignment.employee_id, start, end, exclude_pk=self.pk).first()
                if clash is not None:
                    errors["work_date"] = (
                        f"This employee already has an overlapping schedule on {clash.work_date} "
                        f"({timezone.localtime(clash.scheduled_start_at):%H:%M}\u2013"
                        f"{timezone.localtime(clash.scheduled_end_at):%H:%M})."
                    )
        if errors:
            raise ValidationError(errors)

    @property
    def office(self):
        return self.shift.office

    @property
    def employee(self):
        return self.employee_assignment.employee

    # Read-only display helpers shared by the list, detail and preview (planned times, not attendance).
    @property
    def employee_label(self):
        return f"{self.employee.employee_id} \u2014 {self.employee.full_name}"

    @classmethod
    def holiday_cancellation(cls):
        # A retained FK identifies pre-provenance cancellations. An explicit
        # unrelated reason always wins, even if a stale FK remains.
        return Q(
            status=cls.Status.CANCELLED, cancelled_by_holiday__isnull=False,
            cancellation_reason__in=("", cls.CancellationReason.HOLIDAY),
        )

    @property
    def is_holiday(self):
        from .services.scheduling import holidays_on

        return holidays_on(self.shift.office, self.work_date).exists()

    @property
    def schedule_status_label(self):
        from employee_requests.models import EmployeeRequest

        record = getattr(self, "attendance_record", None)
        holiday = self.calendar_holiday if hasattr(self, "calendar_holiday") else self.is_holiday
        cancelled_for_holiday = (
            self.status == self.Status.CANCELLED and self.cancelled_by_holiday_id
            and self.cancellation_reason in ("", self.CancellationReason.HOLIDAY)
        )
        if holiday and (self.status in self.LIVE_STATUSES or cancelled_for_holiday):
            return "Holiday (Business Trip)" if record and record.business_trip_request_id else "Holiday"
        if record and record.business_trip_request_id:
            return f"Business Trip ({self.get_status_display()})"
        if self.status == self.Status.CANCELLED and not self.cancelled_by_holiday_id:
            if record and record.status == AttendanceRecord.Status.ON_LEAVE and record.leave_type_name:
                request = record.leave_request
                if (
                    request and request.request_type == EmployeeRequest.RequestType.LEAVE
                    and request.status == EmployeeRequest.Status.APPROVED
                    and request.schedule_processed_at is not None
                ):
                    return record.attendance_status_label
        return self.get_status_display()

    @property
    def assignment_label(self):
        return assignment_position_label(self.employee_assignment)

    @property
    def scheduled_start_display(self):
        return format_local(self.scheduled_start_at, self.work_date)

    @property
    def scheduled_end_display(self):
        return format_local(self.scheduled_end_at, self.work_date)

    @property
    def scheduled_break_start_display(self):
        return format_local(self.scheduled_break_start_at, self.work_date) if self.scheduled_break_start_at else "Not set"

    @property
    def scheduled_break_end_display(self):
        return format_local(self.scheduled_break_end_at, self.work_date) if self.scheduled_break_end_at else "Not set"

    @property
    def break_minutes(self):
        minutes = self.saved_interval_minutes
        return minutes[1] if minutes is not None else None

    @property
    def break_display(self):
        if self.break_minutes is None:
            return "Unavailable"
        start, end = timezone.localtime(self.scheduled_break_start_at), timezone.localtime(self.scheduled_break_end_at)
        return f"{start:%H:%M}\u2013{end:%H:%M} ({self.break_minutes} min)"

    @property
    def work_duration_display(self):
        return format_minutes(self.scheduled_work_minutes)

    def __str__(self):
        return f"{self.employee.employee_id} \u2014 {self.work_date}"


class EmployeeDeactivationOperation(models.Model):
    employee = models.ForeignKey(
        "employees.Employee", on_delete=models.PROTECT, related_name="deactivation_operations",
    )
    assignment = models.ForeignKey(
        "employees.EmployeeAssignment", on_delete=models.PROTECT, null=True, blank=True,
        related_name="deactivation_operations",
    )
    actor_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="employee_deactivations",
    )
    target_status = models.CharField(max_length=20, default="inactive")
    deactivated_at = models.DateTimeField(default=timezone.now, editable=False)
    reactivated_at = models.DateTimeField(null=True, blank=True, editable=False)
    reactivated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="employee_reactivations",
    )
    reactivation_assignment = models.ForeignKey(
        "employees.EmployeeAssignment", on_delete=models.PROTECT, null=True, blank=True,
        related_name="deactivation_reactivations",
    )
    restored_schedule_count = models.PositiveIntegerField(default=0)
    skipped_schedule_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-deactivated_at", "-pk"]
        indexes = [models.Index(fields=["employee", "reactivated_at"])]

    def __str__(self):
        return f"Employee deactivation #{self.pk} — {self.employee}"


class EmployeeScheduleDeactivation(models.Model):
    operation = models.ForeignKey(
        EmployeeDeactivationOperation, on_delete=models.PROTECT, related_name="schedule_records",
    )
    schedule = models.ForeignKey(
        EmployeeSchedule, on_delete=models.PROTECT, related_name="deactivation_records",
    )
    previous_status = models.CharField(max_length=20, choices=EmployeeSchedule.Status.choices)
    previous_shift = models.ForeignKey(
        Shift, on_delete=models.PROTECT, related_name="deactivation_records",
    )
    previous_work_date = models.DateField()
    previous_start_at = models.DateTimeField()
    previous_break_start_at = models.DateTimeField(null=True, blank=True)
    previous_break_end_at = models.DateTimeField(null=True, blank=True)
    previous_end_at = models.DateTimeField()
    previous_grace_period_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    previous_early_checkin_window_minutes = models.PositiveSmallIntegerField(null=True, blank=True)
    previous_timing_override = models.BooleanField(null=True, blank=True)
    restored_at = models.DateTimeField(null=True, blank=True)
    restoration_skipped_reason = models.TextField(blank=True)
    restored_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="employee_schedule_restorations",
    )

    class Meta:
        ordering = ["schedule_id", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["operation", "schedule"],
                name="unique_schedule_per_employee_deactivation",
            ),
        ]

    def __str__(self):
        return f"Schedule #{self.schedule_id} — deactivation #{self.operation_id}"


class AttendanceDevice(models.Model):
    class DeviceType(models.TextChoices):
        FACE_TERMINAL = "face_terminal", "Face terminal"
        KIOSK = "kiosk", "Kiosk"
        WEB_CAMERA = "web_camera", "Web camera station"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        INACTIVE = "inactive", "Inactive"
        MAINTENANCE = "maintenance", "Maintenance"
        OFFLINE = "offline", "Offline"

    office = models.ForeignKey("organization.Office", on_delete=models.PROTECT, related_name="attendance_devices")
    device_code = models.CharField(max_length=50, unique=True)
    device_name = models.CharField(max_length=120)
    device_type = models.CharField(max_length=25, choices=DeviceType.choices, default=DeviceType.FACE_TERMINAL)
    location_description = models.CharField(max_length=200, blank=True)
    credential_hash = models.CharField(max_length=255, blank=True, help_text="Store only a secure hash/reference, never a raw device secret.")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_authenticated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["office__office_name", "device_name"]

    def __str__(self):
        return f"{self.device_code} — {self.device_name}"


class FaceTemplate(models.Model):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        REVOKED = "revoked", "Revoked"
        EXPIRED = "expired", "Expired"

    employee = models.ForeignKey("employees.Employee", on_delete=models.PROTECT, related_name="face_templates")
    provider = models.CharField(max_length=80, help_text="Face recognition engine/provider name.")
    provider_reference = models.CharField(max_length=255, blank=True)
    encrypted_template = models.BinaryField(null=True, blank=True, help_text="Encrypted biometric template only; do not store raw face images here by default.")
    model_version = models.CharField(max_length=80)
    consent_recorded_at = models.DateTimeField(null=True, blank=True)
    enrolled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="face_templates_enrolled"
    )
    enrolled_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.ACTIVE)
    revoked_at = models.DateTimeField(null=True, blank=True)
    retention_until = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["employee__employee_id", "-enrolled_at"]
        indexes = [models.Index(fields=["employee", "status"])]

    def clean(self):
        super().clean()
        if not self.provider_reference and not self.encrypted_template:
            raise ValidationError("Provide an encrypted template or a provider reference.")

    def __str__(self):
        return f"Face template — {self.employee.employee_id} ({self.status})"


class FaceVerificationLog(models.Model):
    class EventType(models.TextChoices):
        ENROLLMENT = "enrollment", "Enrollment"
        CHECK_IN = "check_in", "Check In"
        BREAK_START = "break_start", "Break Out"
        BREAK_END = "break_end", "Break In"
        CHECK_OUT = "check_out", "Check Out"
        OTHER = "other", "Other verification"

    class MatchResult(models.TextChoices):
        MATCHED = "matched", "Matched"
        NOT_MATCHED = "not_matched", "Not matched"
        AMBIGUOUS = "ambiguous", "Ambiguous"
        ERROR = "error", "Processing error"

    class LivenessResult(models.TextChoices):
        PASSED = "passed", "Passed"
        FAILED = "failed", "Failed"
        INCONCLUSIVE = "inconclusive", "Inconclusive"
        NOT_CHECKED = "not_checked", "Not checked"

    employee = models.ForeignKey(
        "employees.Employee", on_delete=models.SET_NULL, null=True, blank=True, related_name="face_verification_logs"
    )
    attempted_employee = models.ForeignKey(
        "employees.Employee", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="face_attendance_attempts",
    )
    actor_account = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="face_attendance_attempts",
    )
    attempt_office = models.ForeignKey(
        "organization.Office", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    attempt_department = models.ForeignKey(
        "organization.Department", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    device = models.ForeignKey(
        AttendanceDevice,
        on_delete=models.PROTECT,
        related_name="verification_logs",
        null=True,
        blank=True,
        help_text="Null for authenticated BYOD mobile attendance; physical kiosk device remains required for kiosk attendance.",
    )
    schedule = models.ForeignKey(
        EmployeeSchedule, on_delete=models.SET_NULL, null=True, blank=True, related_name="face_verification_logs"
    )
    event_type = models.CharField(max_length=20, choices=EventType.choices)
    match_result = models.CharField(max_length=20, choices=MatchResult.choices)
    liveness_result = models.CharField(max_length=20, choices=LivenessResult.choices, default=LivenessResult.NOT_CHECKED)
    liveness_score = models.DecimalField(max_digits=8, decimal_places=6, null=True, blank=True, help_text="Bona-fide probability returned by the PAD model; not a certified security score.")
    match_score = models.DecimalField(max_digits=8, decimal_places=6, null=True, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)
    model_version = models.CharField(max_length=80, blank=True)
    occurred_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-occurred_at"]
        indexes = [models.Index(fields=["occurred_at", "match_result"])]

    @property
    def biometric_identity(self):
        if self.employee_id:
            return self.employee
        if self.attempted_employee_id and self.match_result == self.MatchResult.MATCHED:
            return "Employee unavailable"
        return "Unidentified"

    @property
    def legacy_verification_subject(self):
        if not self.attempted_employee_id:
            return self.biometric_identity

    def clean(self):
        super().clean()
        if self.schedule_id and self.employee_id:
            if self.schedule.employee_assignment.employee_id != self.employee_id:
                raise ValidationError({"employee": "Employee must match the selected schedule."})
        if self.schedule_id and self.device_id:
            if self.schedule.shift.office_id != self.device.office_id:
                raise ValidationError({"device": "Device office must match the scheduled office."})
        if self.match_score is not None and not (0 <= self.match_score <= 1):
            raise ValidationError({"match_score": "Match score must be between 0 and 1."})
        if self.liveness_score is not None and not (0 <= self.liveness_score <= 1):
            raise ValidationError({"liveness_score": "Liveness score must be between 0 and 1."})

    def __str__(self):
        return f"{self.event_type} — {self.match_result} — {self.occurred_at}"


class AttendancePolicy(models.Model):
    class ClosingMode(models.TextChoices):
        LEGACY_GRACE = "legacy_grace", "Two hours after scheduled end"
        END_OF_DAY = "end_of_day", "Midnight after the scheduled end date"

    office = models.ForeignKey(
        "organization.Office", on_delete=models.PROTECT, null=True, blank=True,
        related_name="attendance_policies", help_text="Empty office means institution-wide default policy."
    )
    shift = models.ForeignKey(
        Shift, on_delete=models.PROTECT, null=True, blank=True,
        related_name="attendance_policies",
        help_text="Leave empty to apply to all shifts in the policy's scope.",
    )
    closing_after_end_minutes = models.PositiveIntegerField(
        null=True, blank=True, verbose_name="Minutes after scheduled end",
        help_text="Attendance closes at the scheduled end plus this many minutes.",
    )
    policy_name = models.CharField(max_length=100)
    early_checkin_window_minutes = models.PositiveSmallIntegerField(
        default=60,
        help_text="Deprecated and ignored: the early check-in window is defined on the Shift and frozen into each schedule.",
    )
    closing_mode = models.CharField(
        max_length=20,
        choices=ClosingMode.choices,
        default=ClosingMode.LEGACY_GRACE,
        verbose_name="Attendance closing mode",
        help_text="Midnight uses the office timezone and the local date on which the shift ends.",
    )
    require_liveness = models.BooleanField(
        default=True,
        help_text="Liveness/PAD is mandatory for face attendance and cannot be disabled: "
        "every face-based check-in must pass PAD before an event is recorded.",
    )
    max_failed_attempts = models.PositiveSmallIntegerField(default=5)
    failed_attempt_lockout_minutes = models.PositiveSmallIntegerField(default=15)
    effective_from = models.DateField()
    effective_until = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="attendance_policies_updated"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-effective_from"]
        constraints = [
            models.CheckConstraint(
                condition=Q(closing_after_end_minutes__isnull=False) | Q(closing_mode="end_of_day"),
                name="policy_closing_configured_or_midnight",
            ),
        ]

    @property
    def closing_rule(self):
        if self.closing_after_end_minutes is not None:
            return f"{self.closing_after_end_minutes} minutes after scheduled end"
        return self.get_closing_mode_display()

    def _validate_scope(self, using=None):
        if self.shift_id and self.office_id and self.shift.office_id != self.office_id:
            raise ValidationError({"shift": "Select a shift belonging to the selected office."})
        if not self.effective_from:
            return
        if self.effective_until and self.effective_until < self.effective_from:
            raise ValidationError({"effective_until": "End date cannot be before start date."})
        if self.is_active:
            clashes = AttendancePolicy.objects.using(using).filter(
                is_active=True, office_id=self.office_id, shift_id=self.shift_id,
            ).exclude(pk=self.pk)
            clashes = clashes.filter(
                Q(effective_until__isnull=True) | Q(effective_until__gte=self.effective_from)
            )
            if self.effective_until:
                clashes = clashes.filter(effective_from__lte=self.effective_until)
            clash = clashes.first()
            if clash is not None:
                raise ValidationError(
                    f"An active policy for the same scope already covers part of this period: "
                    f"{clash.policy_name} ({clash.effective_from} to {clash.effective_until or 'open-ended'}). "
                    "Set an end date on it first, or change this period."
                )

    def clean(self):
        super().clean()
        self._validate_scope()
        if not self.require_liveness:
            raise ValidationError(
                {
                    "require_liveness": (
                        "Liveness/PAD is mandatory for every face attendance event and "
                        "cannot be disabled on an attendance policy."
                    )
                }
            )

    def save(self, *args, **kwargs):
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            # SQLite serializes writers. Validate the stored scope within that write transaction.
            super().save(*args, **kwargs)
            self._validate_scope(using)

    def __str__(self):
        return f"{self.policy_name} — {self.office or 'Institution-wide'}"


class AttendanceRecord(models.Model):
    class Status(models.TextChoices):
        SCHEDULED = "scheduled", "Scheduled"
        PRESENT = "present", "Present"
        LATE = "late", "Late"
        INCOMPLETE = "incomplete", "Incomplete"
        ABSENT = "absent", "Absent"
        ON_LEAVE = "on_leave", "On approved leave"
        HOLIDAY = "holiday", "Holiday"
        REST_DAY = "rest_day", "Rest day"
        PENDING_REVIEW = "pending_review", "Pending review"

    class ReviewStatus(models.TextChoices):
        NOT_REQUIRED = "not_required", "Not required"
        PENDING = "pending", "Pending review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    schedule = models.OneToOneField(EmployeeSchedule, on_delete=models.PROTECT, related_name="attendance_record")
    attendance_policy = models.ForeignKey(
        AttendancePolicy, on_delete=models.PROTECT, null=True, blank=True, related_name="attendance_records",
        help_text="Policy in force at the first event; later policy changes never recalculate this record.",
    )
    leave_request = models.ForeignKey(
        "employee_requests.EmployeeRequest", on_delete=models.PROTECT, null=True, blank=True,
        related_name="processed_leave_attendance",
    )
    BUSINESS_TRIP = "business_trip"
    EARLY_DEPARTURE = "early_departure"
    REPORT_STATUS_CHOICES = (*Status.choices, (BUSINESS_TRIP, "Business Trip"), (EARLY_DEPARTURE, "Early Departure"))

    business_trip_request = models.ForeignKey(
        "employee_requests.EmployeeRequest", on_delete=models.PROTECT, null=True, blank=True,
        editable=False, related_name="processed_business_trip_attendance",
    )
    leave_type = models.ForeignKey(
        "employee_requests.LeaveType", on_delete=models.PROTECT, null=True, blank=True,
        related_name="processed_attendance",
    )
    leave_type_code = models.CharField(max_length=30, blank=True)
    leave_type_name = models.CharField(max_length=100, blank=True)
    first_check_in_at = models.DateTimeField(null=True, blank=True)
    last_check_out_at = models.DateTimeField(null=True, blank=True)
    total_work_minutes = models.PositiveIntegerField(default=0)
    late_minutes = models.PositiveIntegerField(default=0)
    early_leave_minutes = models.PositiveIntegerField(default=0)
    approved_overtime_minutes = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SCHEDULED)
    review_status = models.CharField(max_length=20, choices=ReviewStatus.choices, default=ReviewStatus.NOT_REQUIRED)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="attendance_records_reviewed"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    remarks = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-schedule__work_date"]
        indexes = [models.Index(fields=["status", "review_status"])]
        permissions = [
            ("use_mobile_face_attendance", "Can use mobile face attendance"),
            ("view_attendance_exceptions", "Can view attendance exceptions"),
        ]

    def clean(self):
        super().clean()
        if self.first_check_in_at and self.last_check_out_at and self.last_check_out_at < self.first_check_in_at:
            raise ValidationError({"last_check_out_at": "Check-out cannot be earlier than check-in."})

    @property
    def employee(self):
        return self.schedule.employee_assignment.employee

    @property
    def office(self):
        return self.schedule.shift.office

    @property
    def is_present(self):
        """Presence assessment: True when a Check In was recorded.

        Presence and completeness are separate assessments. An employee
        who checked in remains Present even when required events are missing.
        """
        return self.first_check_in_at is not None

    @property
    def is_incomplete(self):
        return self.status == self.Status.INCOMPLETE

    @property
    def is_late(self):
        return self.late_minutes > 0 or self.status == self.Status.LATE

    @property
    def is_early_departure(self):
        return bool(self.first_check_in_at and self.last_check_out_at
                    and self.last_check_out_at < self.schedule.scheduled_end_at)

    @property
    def punch_facts(self):
        from .services.workflow import attendance_facts

        if "_punch_facts" not in self.__dict__:
            self._punch_facts = attendance_facts(self)
        return self._punch_facts

    @property
    def missing_event_details(self):
        from .services.workflow import incomplete_reason

        if self.is_incomplete and not (self.leave_request_id or self.business_trip_request_id):
            return incomplete_reason(self, self.punch_facts)
        return ""

    @property
    def work_duration_label(self):
        facts = self.punch_facts
        if facts.final_minutes is not None:
            return format_attendance_duration(facts.final_minutes)
        if facts.confirmed_minutes is not None:
            return f"{format_attendance_duration(facts.confirmed_minutes)} confirmed (total provisional)"
        if self.is_present and self.last_check_out_at and not facts.issue and not self.is_incomplete:
            from .services.workflow import recorded_events

            if not recorded_events(self):
                return f"{format_attendance_duration(self.total_work_minutes)} (stored summary)"
        return "Unavailable"

    @property
    def late_duration_label(self):
        return format_attendance_duration(self.late_minutes)

    @property
    def early_departure_duration_label(self):
        return format_attendance_duration(self.early_leave_minutes)

    @property
    def overtime_duration_label(self):
        return format_attendance_duration(self.approved_overtime_minutes)

    @property
    def duration_difference(self):
        if self.leave_request_id or self.business_trip_request_id or self.status == self.Status.ON_LEAVE:
            return None
        minutes = self.punch_facts.final_minutes
        expected = self.schedule.scheduled_work_minutes
        return minutes - expected if minutes is not None and expected is not None else None

    @property
    def duration_difference_label(self):
        difference = self.duration_difference
        if difference is None:
            return ""
        if difference < 0:
            return f"{format_attendance_duration(-difference)} shortfall"
        if difference > 0:
            return f"{format_attendance_duration(difference)} excess"
        return "Expected duration met"

    @property
    def event_completeness_label(self):
        if self.is_incomplete:
            return "Incomplete"
        if self.punch_facts.final_minutes is not None:
            return "Complete"
        if self.business_trip_request_id or self.leave_request_id:
            return "Exempt"
        if self.is_present and not self.punch_facts.checkout_at:
            from django.utils import timezone
            from .services.scheduling import AmbiguousAttendancePolicy
            from .services.workflow import attendance_closing_at, attendance_policy_for_schedule

            try:
                policy = attendance_policy_for_schedule(self.schedule, self)
            except AmbiguousAttendancePolicy:
                policy = None
            closing = attendance_closing_at(self.schedule.scheduled_end_at, self.office, policy)
            if closing is None:
                return "Closing policy unavailable"
            if timezone.now() < closing:
                return "In Progress"
            return "Awaiting finalization"
        return "—"

    @property
    def attendance_status_label(self):
        if self.business_trip_request_id:
            return "Business Trip"
        if self.status == self.Status.ON_LEAVE and self.leave_type_name:
            return self.leave_type_name
        return self.get_status_display()

    @property
    def completeness_label(self):
        labels = []
        holiday = self.calendar_holiday if hasattr(self, "calendar_holiday") else self.schedule.is_holiday
        if self.status != self.Status.HOLIDAY and holiday:
            labels.append("Holiday")
        if self.business_trip_request_id or self.leave_request_id or not self.is_present:
            labels.append(self.attendance_status_label)
        if self.is_present and self.status != self.Status.ON_LEAVE:
            labels.append("Present")
        if self.is_late and "Late" not in labels:
            labels.append("Late")
        if self.is_early_departure:
            labels.append("Early Departure")
        if self.is_incomplete and "Incomplete" not in labels:
            labels.append("Incomplete")
        if self.is_present and not self.punch_facts.checkout_at and not self.is_incomplete:
            if not (self.business_trip_request_id or self.leave_request_id):
                labels.append(self.event_completeness_label)
        return " · ".join(labels)

    def __str__(self):
        return f"{self.employee.employee_id} — {self.schedule.work_date} — {self.status}"


class AttendancePersistenceFailure(models.Model):
    class Channel(models.TextChoices):
        KIOSK = "kiosk", "Kiosk"
        MOBILE = "mobile", "Mobile"

    incident_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    employee = models.ForeignKey(
        "employees.Employee",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_persistence_failures",
    )
    schedule = models.ForeignKey(
        EmployeeSchedule,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_persistence_failures",
    )
    attendance_record = models.ForeignKey(
        AttendanceRecord,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_persistence_failures",
    )
    expected_event_type = models.CharField(max_length=20, blank=True)
    channel = models.CharField(max_length=10, choices=Channel.choices)
    persistence_stage = models.CharField(max_length=40)
    exception_type = models.CharField(max_length=100)
    diagnostic_summary = models.CharField(max_length=500, blank=True)
    occurred_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        ordering = ["-occurred_at", "-pk"]
        indexes = [
            models.Index(fields=["occurred_at", "channel"]),
            models.Index(fields=["employee", "occurred_at"]),
        ]

    def clean(self):
        super().clean()
        if not self.incident_id:
            raise ValidationError({"incident_id": "An incident identifier is required."})

    def __str__(self):
        return f"{self.incident_id} — {self.get_channel_display()} — {self.persistence_stage}"


class AttendanceEvent(models.Model):
    class EventType(models.TextChoices):
        CHECK_IN = "check_in", "Check In"
        BREAK_START = "break_start", "Break Out"
        BREAK_END = "break_end", "Break In"
        CHECK_OUT = "check_out", "Check Out"
        CORRECTION = "correction", "Approved correction"

    class Source(models.TextChoices):
        FACE_RECOGNITION = "face_recognition", "Face recognition"
        APPROVED_CORRECTION = "approved_correction", "Approved correction"
        AUTHORIZED_IMPORT = "authorized_import", "Authorized import"
        SYSTEM = "system", "System generated"

    attendance_record = models.ForeignKey(AttendanceRecord, on_delete=models.PROTECT, related_name="events")
    verification_log = models.ForeignKey(
        FaceVerificationLog, on_delete=models.PROTECT, null=True, blank=True, related_name="attendance_events"
    )
    event_type = models.CharField(max_length=20, choices=EventType.choices)
    occurred_at = models.DateTimeField()
    source = models.CharField(max_length=25, choices=Source.choices)
    created_by_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="attendance_events_created"
    )
    reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class LocationStatus(models.TextChoices):
        INSIDE = "inside", "Inside geofence"
        OUTSIDE = "outside", "Outside geofence"
        INCONCLUSIVE = "inconclusive", "Inconclusive"
        NOT_PROVIDED = "not_provided", "Not provided"
        DYNAMIC = "dynamic", "Dynamic field location"

    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    location_accuracy_meters = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    location_source = models.CharField(max_length=20, blank=True)
    location_status = models.CharField(max_length=20, choices=LocationStatus.choices, blank=True)
    location_distance_meters = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    location_received_at = models.DateTimeField(null=True, blank=True)
    location_validation_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["occurred_at"]
        indexes = [models.Index(fields=["event_type", "occurred_at"])]
        constraints = [
            # Each of the four required events can exist only once per attendance record, so a
            # double click or concurrent request cannot store the same event twice.
            models.UniqueConstraint(
                fields=["attendance_record", "event_type"],
                condition=Q(event_type__in=["check_in", "break_start", "break_end", "check_out"]),
                name="unique_required_event_per_record",
            )
        ]

    def clean(self):
        super().clean()
        required = ("check_in", "break_start", "break_end", "check_out")
        if self.event_type in required and self.attendance_record_id and self._state.adding:
            # Enforce CHECK_IN -> BREAK_OUT -> BREAK_IN -> CHECK_OUT for every writer, not just the kiosk.
            from .services.workflow import LABELS, next_event_type, session_state

            expected = next_event_type(self.attendance_record)
            if self.event_type == "check_out":
                # Check Out is allowed even when break events are missing; missing
                # break events are flagged at finalization, not by blocking
                # Check Out. Only Check In is required.
                from .services.workflow import CHECK_IN as _CHECK_IN, recorded_events as _recorded_events

                if (
                    self.attendance_record.last_check_out_at
                    or expected is None
                    or (not self.attendance_record.first_check_in_at
                        and _CHECK_IN not in _recorded_events(self.attendance_record))
                ):
                    wanted = LABELS.get(expected, "nothing (the session is complete)")
                    raise ValidationError(
                        f"{LABELS[self.event_type]} is not allowed here. The next required event is {wanted}."
                    )
            elif expected != self.event_type:
                wanted = LABELS.get(expected, "nothing (the session is complete)")
                raise ValidationError(
                    f"{LABELS[self.event_type]} is not allowed here. The next required event is {wanted}."
                )
            last = session_state(self.attendance_record).last_event_at
            if last is not None and self.occurred_at and self.occurred_at < last:
                raise ValidationError("An event cannot occur before the previously recorded event.")
        if self.source == self.Source.FACE_RECOGNITION:
            if not self.verification_log_id:
                raise ValidationError({"verification_log": "Face attendance events require a verification log."})
            log = self.verification_log
            if log.match_result != FaceVerificationLog.MatchResult.MATCHED:
                raise ValidationError("Only matched face verification can create a face attendance event.")
            if log.liveness_result != FaceVerificationLog.LivenessResult.PASSED:
                raise ValidationError("Liveness must pass before a face attendance event is accepted.")
            if log.schedule_id and log.schedule_id != self.attendance_record.schedule_id:
                raise ValidationError({"verification_log": "Verification log must refer to this attendance record's schedule."})
            scheduled_employee_id = self.attendance_record.schedule.employee_assignment.employee_id
            if log.employee_id and log.employee_id != scheduled_employee_id:
                raise ValidationError({"verification_log": "Verified employee must match the attendance schedule."})
            if self.event_type != self.EventType.CORRECTION and log.event_type != self.event_type:
                raise ValidationError({"verification_log": "The verification log must be for the same event type."})

    def __str__(self):
        return f"{self.event_type} — record #{self.attendance_record_id} — {self.occurred_at}"


class Holiday(models.Model):
    class HolidayType(models.TextChoices):
        NATIONAL = "national", "National holiday"
        INSTITUTION = "institution", "Institution-wide holiday"
        OFFICE = "office", "Office-specific holiday"

    office = models.ForeignKey(
        "organization.Office", on_delete=models.PROTECT, null=True, blank=True,
        related_name="holidays", help_text="Leave empty for a holiday applying to the whole institution."
    )
    name = models.CharField(max_length=150)
    start_date = models.DateField()
    end_date = models.DateField()
    holiday_type = models.CharField(max_length=20, choices=HolidayType.choices, default=HolidayType.INSTITUTION)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="holidays_created"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["start_date", "name"]
        indexes = [models.Index(fields=["start_date", "end_date", "is_active"])]

    def clean(self):
        super().clean()
        if not self.start_date or not self.end_date or not self.name:
            return
        if self.end_date < self.start_date:
            raise ValidationError({"end_date": "Holiday end date cannot be before its start date."})
        if self.holiday_type == self.HolidayType.OFFICE and not self.office_id:
            raise ValidationError({"office": "An office-specific holiday must identify an office."})
        if self.holiday_type != self.HolidayType.OFFICE and self.office_id:
            raise ValidationError({"office": "Only office-specific holidays should specify an office."})
        if self.is_active:
            clash = Holiday.objects.filter(
                is_active=True, office_id=self.office_id, name__iexact=self.name.strip(),
                start_date__lte=self.end_date, end_date__gte=self.start_date,
            ).exclude(pk=self.pk).first()
            if clash is not None:
                raise ValidationError(
                    f"A holiday named '{clash.name}' already covers these dates for the same scope "
                    f"({clash.start_date} to {clash.end_date})."
                )

    @property
    def scope_label(self):
        return "All offices" if self.office_id is None else self.office.office_name

    @property
    def covers_all_offices(self):
        return self.office_id is None

    def __str__(self):
        return self.name
