from __future__ import annotations

from copy import copy
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import timezone

from attendance.models import (
    AttendanceRecord,
    EmployeeSchedule,
    EmployeeScheduleDeactivation,
    FaceVerificationLog,
)
from attendance.services.scheduling import (
    ShiftTimingError,
    build_schedule_snapshot,
    holidays_on,
    individual_timing_reason,
    lock_schedule_scope,
    lock_sqlite_schedule_writer,
    _recurrence_exclusion,
)
from audittrail.models import AuditLog
from audittrail.services import log_action


@dataclass(frozen=True)
class ScheduleRecoveryCheck:
    allowed: bool
    reason: str = ""
    snapshot: object | None = None
    previous_status: str | None = None


def check_legacy_schedule_recovery(schedule, *, now=None) -> ScheduleRecoveryCheck:
    now = now or timezone.now()
    if schedule.status != EmployeeSchedule.Status.CANCELLED:
        return ScheduleRecoveryCheck(False, "Only cancelled schedules can be considered.")
    if schedule.cancellation_reason:
        return ScheduleRecoveryCheck(False, "A recorded cancellation cause protects this schedule.")
    if EmployeeScheduleDeactivation.objects.filter(schedule_id=schedule.pk).exists():
        return ScheduleRecoveryCheck(False, "This schedule has deactivation provenance; use employee activation instead.")
    if schedule.scheduled_start_at <= now:
        return ScheduleRecoveryCheck(False, "The scheduled start has passed; elapsed schedules cannot be recovered.")
    if schedule.cancelled_by_holiday_id or holidays_on(schedule.shift.office, schedule.work_date).exists():
        return ScheduleRecoveryCheck(False, "A holiday cancellation or active holiday protects this schedule.")
    if AttendanceRecord.objects.filter(schedule_id=schedule.pk).exists():
        return ScheduleRecoveryCheck(False, "Attendance records or HR decisions protect this schedule.")
    if FaceVerificationLog.objects.filter(schedule_id=schedule.pk).exists():
        return ScheduleRecoveryCheck(False, "Face-verification evidence protects this schedule.")

    assignment = schedule.employee_assignment
    employee = assignment.employee
    position = assignment.position
    if employee.employment_status != employee.EmploymentStatus.ACTIVE:
        return ScheduleRecoveryCheck(False, "The employee is inactive.")
    if (
        not position.is_active
        or not position.office.is_active
        or (
            position.department_id
            and (
                not position.department.is_active
                or position.department.office_id != position.office_id
            )
        )
        or position.office_id != schedule.shift.office_id
        or not assignment.is_effective_active_on(schedule.work_date)
    ):
        return ScheduleRecoveryCheck(False, "The assignment, contract, position, department, or branch is not eligible.")
    if not schedule.shift.is_active:
        return ScheduleRecoveryCheck(False, "The saved Shift is inactive.")

    from employee_requests.models import EmployeeRequest

    protected_request = EmployeeRequest.objects.filter(
        employee_assignment=assignment,
        request_type__in=(
            EmployeeRequest.RequestType.LEAVE,
            EmployeeRequest.RequestType.BUSINESS_TRIP,
        ),
        start_date__lte=schedule.work_date,
        end_date__gte=schedule.work_date,
        status__in=(
            EmployeeRequest.Status.PENDING,
            EmployeeRequest.Status.UNDER_REVIEW,
            EmployeeRequest.Status.APPROVED,
        ),
    ).exists()
    if protected_request:
        return ScheduleRecoveryCheck(False, "A Leave or Business Trip request protects this schedule.")

    if schedule.schedule_source == EmployeeSchedule.ScheduleSource.CONTRACT:
        if (
            not employee.automatic_schedule_enabled
            or employee.automatic_schedule_shift_id != schedule.shift_id
            or employee.contract_start_date is None
            or employee.contract_start_date > schedule.work_date
        ):
            return ScheduleRecoveryCheck(False, "The contract schedule no longer matches the employee's setup.")
    elif schedule.schedule_source == EmployeeSchedule.ScheduleSource.GENERATED:
        if not schedule.shift.recurring_schedule_enabled:
            return ScheduleRecoveryCheck(False, "The Shift no longer has an active general schedule.")
        reason = _recurrence_exclusion(
            schedule,
            schedule.shift,
            set(schedule.shift.target_assignments.values_list("pk", flat=True)),
        )
        if reason:
            return ScheduleRecoveryCheck(False, f"The current Shift rules exclude this date: {reason}")

    candidate = copy(schedule)
    candidate.status = EmployeeSchedule.Status.SCHEDULED
    candidate.cancellation_reason = ""
    snapshot = None
    preserve_timing = schedule.timing_override is True or (
        schedule.timing_override is None and individual_timing_reason(schedule, schedule.shift)
    )
    if not preserve_timing:
        try:
            snapshot = build_schedule_snapshot(schedule.shift, schedule.work_date)
        except ShiftTimingError as exc:
            return ScheduleRecoveryCheck(False, f"The current Shift timing is invalid: {exc}")
        if snapshot.start <= now:
            return ScheduleRecoveryCheck(False, "The current Shift timing would start before recovery completes.")
        candidate.apply_snapshot(snapshot)
    try:
        candidate.full_clean()
    except ValidationError as exc:
        return ScheduleRecoveryCheck(False, "; ".join(exc.messages))
    return ScheduleRecoveryCheck(True, snapshot=snapshot)


def check_deactivation_schedule_recovery(
    schedule,
    *,
    now=None,
    lock_evidence=False,
) -> ScheduleRecoveryCheck:
    now = now or timezone.now()
    event = EmployeeScheduleDeactivation.objects.filter(
        schedule_id=schedule.pk,
        restored_at__isnull=True,
    ).select_related("operation").order_by(
        "-operation__deactivated_at", "-operation_id", "-pk",
    ).first()
    if event is None:
        return ScheduleRecoveryCheck(False, "No unrestored deactivation provenance exists for this schedule.")
    if event.operation.reactivated_at is None:
        return ScheduleRecoveryCheck(False, "Explicitly activate the employee before reviewing schedule recovery.")
    if event.previous_status not in EmployeeSchedule.LIVE_STATUSES:
        return ScheduleRecoveryCheck(False, "The recorded previous schedule status is not restorable.")

    from employees.services.lifecycle import _restoration_block, effective_primary_assignments

    employee = schedule.employee_assignment.employee
    if employee.employment_status != employee.EmploymentStatus.ACTIVE:
        return ScheduleRecoveryCheck(False, "The employee must be active before recovering a schedule.")
    assignments = effective_primary_assignments(
        employee,
        on_date=timezone.localdate(now),
    )
    if len(assignments) != 1:
        return ScheduleRecoveryCheck(
            False,
            "Recovery requires exactly one primary assignment effective today.",
        )
    reason = _restoration_block(
        schedule,
        event,
        event.operation,
        assignments[0],
        now,
        lock_evidence=lock_evidence,
    )
    if reason:
        return ScheduleRecoveryCheck(False, reason)

    candidate = copy(schedule)
    candidate.status = event.previous_status
    candidate.cancellation_reason = ""
    snapshot = None
    preserve_timing = schedule.timing_override is True or (
        schedule.timing_override is None and individual_timing_reason(schedule, schedule.shift)
    )
    if not preserve_timing:
        try:
            snapshot = build_schedule_snapshot(schedule.shift, schedule.work_date)
        except ShiftTimingError as exc:
            return ScheduleRecoveryCheck(False, f"The current Shift timing is invalid: {exc}")
        if snapshot.start <= now:
            return ScheduleRecoveryCheck(False, "The current Shift timing would start before recovery completes.")
        candidate.apply_snapshot(snapshot)
    try:
        candidate.full_clean()
    except ValidationError as exc:
        return ScheduleRecoveryCheck(False, "; ".join(exc.messages))
    return ScheduleRecoveryCheck(
        True,
        snapshot=snapshot,
        previous_status=event.previous_status,
    )


@transaction.atomic
def recover_deactivation_cancelled_schedule(
    schedule_id,
    *,
    reason,
    actor_user,
    ip_address=None,
):
    from employees.services.lifecycle import (
        effective_primary_assignments,
        lock_employee_schedule_scope,
    )

    lock_sqlite_schedule_writer()
    employee_id = EmployeeSchedule.objects.filter(
        pk=schedule_id,
    ).values_list("employee_assignment__employee_id", flat=True).get()
    lock_employee_schedule_scope(employee_id)
    schedule_ref = EmployeeSchedule.objects.select_related(
        "employee_assignment__employee",
    ).get(pk=schedule_id)
    if len(effective_primary_assignments(
        schedule_ref.employee_assignment.employee,
        on_date=timezone.localdate(),
        lock=True,
    )) != 1:
        raise ValidationError({"schedule": "Recovery requires exactly one primary assignment effective today."})
    event_ref = EmployeeScheduleDeactivation.objects.filter(
        schedule_id=schedule_id,
        restored_at__isnull=True,
    ).order_by(
        "-operation__deactivated_at", "-operation_id", "-pk",
    ).values_list("pk", "operation_id").first()
    if event_ref is None:
        raise ValidationError({"schedule": "This schedule has no recoverable deactivation record."})
    event_id, operation_id = event_ref
    from attendance.models import EmployeeDeactivationOperation

    operation = EmployeeDeactivationOperation.objects.select_for_update().filter(
        pk=operation_id,
        employee_id=employee_id,
        reactivated_at__isnull=False,
    ).first()
    if operation is None:
        raise ValidationError({"schedule": "An explicitly completed reactivation is required before schedule recovery."})
    event = EmployeeScheduleDeactivation.objects.select_for_update().filter(
        pk=event_id,
        operation=operation,
        schedule_id=schedule_id,
        restored_at__isnull=True,
    ).first()
    if event is None:
        raise ValidationError({"schedule": "This schedule has no recoverable deactivation record."})
    row_lock = {"of": ("self",)} if connection.vendor == "postgresql" else {}
    schedule = EmployeeSchedule.objects.select_for_update(**row_lock).select_related(
        "employee_assignment__employee",
        "employee_assignment__position__office",
        "employee_assignment__position__department",
        "shift__office",
    ).get(pk=schedule_id)

    check = check_deactivation_schedule_recovery(schedule, lock_evidence=True)
    if not check.allowed:
        raise ValidationError({"schedule": check.reason})
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise ValidationError({"reason": "Enter at least 10 characters explaining this explicit recovery."})

    candidate = copy(schedule)
    candidate.status = event.previous_status
    candidate.cancellation_reason = ""
    update_fields = ["status", "cancellation_reason", "updated_at"]
    if check.snapshot is not None:
        candidate.apply_snapshot(check.snapshot)
        update_fields.extend([
            "scheduled_start_at",
            "scheduled_break_start_at",
            "scheduled_break_end_at",
            "scheduled_end_at",
            "grace_period_minutes",
            "early_checkin_window_minutes",
            "timing_override",
        ])
    candidate.full_clean()
    before_data = {
        "status": schedule.status,
        "cancellation_reason": schedule.cancellation_reason,
        "work_date": str(schedule.work_date),
        "shift_id": schedule.shift_id,
        "scheduled_start_at": schedule.scheduled_start_at.isoformat(),
        "scheduled_end_at": schedule.scheduled_end_at.isoformat(),
        "previous_status": event.previous_status,
        "deactivation_operation_id": operation.pk,
    }
    candidate.save(update_fields=update_fields)
    event.restored_at = timezone.now()
    event.restored_by = actor_user
    event.restoration_skipped_reason = ""
    event.save(update_fields=["restored_at", "restored_by", "restoration_skipped_reason"])
    operation.restored_schedule_count += 1
    operation.save(update_fields=["restored_schedule_count"])
    log_action(
        actor_user=actor_user,
        office=schedule.shift.office,
        action=AuditLog.Action.UPDATE,
        entity_type="EmployeeSchedule",
        object_id=schedule.pk,
        before_data=before_data,
        after_data={
            "status": candidate.status,
            "recovery_type": "explicit_deactivation_schedule_recovery",
            "operator_reason": reason,
            "work_date": str(candidate.work_date),
            "shift_id": candidate.shift_id,
            "scheduled_start_at": candidate.scheduled_start_at.isoformat(),
            "scheduled_end_at": candidate.scheduled_end_at.isoformat(),
        },
        reason=reason,
        ip_address=ip_address,
    )
    return candidate


@transaction.atomic
def recover_legacy_cancelled_schedule(
    schedule_id,
    *,
    target_status,
    reason,
    actor_user,
    ip_address=None,
):
    lock_sqlite_schedule_writer()
    schedule = EmployeeSchedule.objects.select_related("shift__office").get(pk=schedule_id)
    lock_schedule_scope(schedule.shift.office_id)
    row_lock = {"of": ("self",)} if connection.vendor == "postgresql" else {}
    schedule = EmployeeSchedule.objects.select_for_update(**row_lock).select_related(
        "employee_assignment__employee",
        "employee_assignment__position__office",
        "employee_assignment__position__department",
        "shift__office",
    ).get(pk=schedule_id)
    check = check_legacy_schedule_recovery(schedule)
    if not check.allowed:
        raise ValidationError({"schedule": check.reason})
    if target_status not in (
        EmployeeSchedule.Status.PLANNED,
        EmployeeSchedule.Status.SCHEDULED,
    ):
        raise ValidationError({"status": "Choose Draft or Published explicitly."})
    reason = (reason or "").strip()
    if not reason:
        raise ValidationError({"reason": "Enter why this legacy schedule should be recovered."})

    candidate = copy(schedule)
    candidate.status = target_status
    candidate.cancellation_reason = ""
    update_fields = ["status", "cancellation_reason", "updated_at"]
    if check.snapshot is not None:
        candidate.apply_snapshot(check.snapshot)
        update_fields.extend([
            "scheduled_start_at",
            "scheduled_break_start_at",
            "scheduled_break_end_at",
            "scheduled_end_at",
            "grace_period_minutes",
            "early_checkin_window_minutes",
            "timing_override",
        ])
    candidate.full_clean()
    before_data = {
        "status": schedule.status,
        "cancellation_reason": schedule.cancellation_reason,
        "work_date": str(schedule.work_date),
        "shift_id": schedule.shift_id,
        "scheduled_start_at": schedule.scheduled_start_at.isoformat(),
        "scheduled_end_at": schedule.scheduled_end_at.isoformat(),
    }
    candidate.save(update_fields=update_fields)
    log_action(
        actor_user=actor_user,
        office=schedule.shift.office,
        action=AuditLog.Action.UPDATE,
        entity_type="EmployeeSchedule",
        object_id=schedule.pk,
        before_data=before_data,
        after_data={
            "status": candidate.status,
            "recovery_type": "explicit_legacy_schedule_recovery",
            "operator_reason": reason,
            "work_date": str(candidate.work_date),
            "shift_id": candidate.shift_id,
            "scheduled_start_at": candidate.scheduled_start_at.isoformat(),
            "scheduled_end_at": candidate.scheduled_end_at.isoformat(),
        },
        reason=reason,
        ip_address=ip_address,
    )
    return candidate
