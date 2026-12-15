from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import Q
from django.utils import timezone

from attendance.models import (
    AttendanceRecord,
    EmployeeDeactivationOperation,
    EmployeeSchedule,
    EmployeeScheduleDeactivation,
    FaceVerificationLog,
)
from attendance.services.scheduling import (
    ShiftTimingError,
    build_schedule_snapshot,
    generate_schedules_for_shift,
    holidays_on,
    lock_schedule_scope,
    lock_base_rows,
    lock_sqlite_schedule_writer,
    schedule_atomic,
    overlapping_schedules,
)
from audittrail.models import AuditLog
from audittrail.services import log_action
from employees.models import Employee, EmployeeAssignment


@dataclass
class LifecycleResult:
    created_count: int = 0
    cancelled_count: int = 0
    restored_count: int = 0
    retained_cancelled_count: int = 0
    retained_cancelled_reasons: dict[str, int] = field(default_factory=dict)
    skipped_count: int = 0
    skipped_existing_count: int = 0
    conflict_count: int = 0
    eligible: bool = False
    pending_reasons: list[str] = field(default_factory=list)
    blocking_conflicts: list[str] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)

    @property
    def pending_reason(self):
        return " ".join(self.pending_reasons)


def lock_employee_schedule_scope(employee_id, *, extra_office_ids=()):
    # Take the writer lock before reading placement or schedule scope.
    lock_sqlite_schedule_writer()
    assignment_offices = EmployeeAssignment.objects.filter(
        employee_id=employee_id,
    ).values_list("position__office_id", flat=True)
    schedule_offices = EmployeeSchedule.objects.filter(
        employee_assignment__employee_id=employee_id,
    ).values_list("shift__office_id", flat=True)
    office_ids = {
        office_id
        for office_id in (*assignment_offices, *schedule_offices, *extra_office_ids)
        if office_id is not None
    }
    for office_id in sorted(office_ids):
        lock_schedule_scope(office_id)
    employee_lock = {"no_key": True} if connection.vendor == "postgresql" else {}
    Employee.objects.select_for_update(**employee_lock).get(pk=employee_id)


@schedule_atomic()
def save_employee_assignment(
    assignment,
    *,
    transition_assignment_ids=(),
    actor_user=None,
    previous_state=None,
):
    """Persist an assignment and any confirmed primary-placement closure atomically."""
    employee_id = assignment.employee_id
    if not employee_id:
        raise ValidationError({"employee": "Select an employee before saving the assignment."})
    position_id = assignment.position_id
    extra_office_ids = ()
    if position_id:
        extra_office_ids = [assignment.position.office_id]
    lock_employee_schedule_scope(employee_id, extra_office_ids=extra_office_ids)
    employee = Employee.objects.select_for_update().get(pk=employee_id)
    assignment.employee = employee

    from employees.services.contract_scheduling import snapshot_employee_state

    if previous_state is None:
        previous_state = snapshot_employee_state(employee)
    if assignment.pk:
        old_assignment = EmployeeAssignment.objects.select_for_update().get(pk=assignment.pk)
        before_data = {
            "employee_id": old_assignment.employee_id,
            "position_id": old_assignment.position_id,
            "assignment_type": old_assignment.assignment_type,
            "start_date": str(old_assignment.start_date),
            "end_date": str(old_assignment.end_date) if old_assignment.end_date else None,
            "is_primary": old_assignment.is_primary,
        }
    else:
        before_data = {}
    closed_assignments = []
    transition_ids = sorted(set(transition_assignment_ids))
    if transition_ids:
        if not assignment.is_primary or assignment.start_date is None or assignment.pk:
            raise ValidationError({
                "start_date": "A confirmed transfer must create a new primary assignment with an explicit start date."
            })
        previous_assignments = list(
            EmployeeAssignment.objects.select_for_update()
            .filter(pk__in=transition_ids, employee=employee, is_primary=True)
            .select_related("position__office")
            .order_by("pk")
        )
        if len(previous_assignments) != len(transition_ids):
            raise ValidationError({
                "start_date": "The assignment being replaced changed. Reload the form and review the transfer again."
            })
        for previous in previous_assignments:
            if (
                previous.start_date >= assignment.start_date
                or (
                    previous.effective_end_date is not None
                    and previous.effective_end_date < assignment.start_date
                )
            ):
                raise ValidationError({
                    "start_date": "The current assignment no longer overlaps this transfer. Reload and verify its dates."
                })
            closed_assignments.append({
                "instance": previous,
                "before": {
                    "position_id": previous.position_id,
                    "start_date": str(previous.start_date),
                    "end_date": str(previous.end_date) if previous.end_date else None,
                    "is_primary": previous.is_primary,
                },
            })
            previous.end_date = assignment.start_date - timedelta(days=1)
            previous.full_clean()
            previous.save(update_fields=["end_date", "updated_at"])

    conflicts = assignment.overlapping_primary_assignments()
    if conflicts:
        other = conflicts[0]
        raise ValidationError({
            "start_date": (
                "This assignment overlaps another primary assignment "
                f"({other.start_date} to {other.effective_end_date or 'open'})."
            )
        })
    assignment.full_clean()
    assignment.save()
    result = transition_employee_state(
        employee,
        previous_state=previous_state,
        actor_user=actor_user,
    )
    return assignment, result, closed_assignments, before_data


def effective_primary_assignments(employee, on_date=None, *, lock=False):
    on_date = on_date or timezone.localdate()
    queryset = EmployeeAssignment.objects.filter(
        employee=employee,
        is_primary=True,
        start_date__lte=on_date,
    ).filter(
        Q(end_date__isnull=True) | Q(end_date__gte=on_date),
    ).filter(
        Q(employee__contract_end_date__isnull=True)
        | Q(employee__contract_end_date__gte=on_date),
    ).select_related(
        "position__office", "position__department", "employee",
    ).order_by("pk")
    if lock:
        queryset = lock_base_rows(queryset)
    return list(queryset)


def _placement_errors(assignment, on_date):
    if assignment is None:
        return ["No primary assignment is effective today. Set one valid current placement before activation."]
    position = assignment.position
    if not position.is_active:
        return ["The effective position is inactive."]
    if not position.office.is_active:
        return ["The effective branch is inactive."]
    if position.department_id and (
        not position.department.is_active or position.department.office_id != position.office_id
    ):
        return ["The effective department is inactive or belongs to a different branch."]
    if not assignment.is_effective_active_on(on_date):
        return ["The effective assignment or contract has expired."]
    return []


def _has_protected_request(schedule):
    from employee_requests.models import EmployeeRequest

    return EmployeeRequest.objects.filter(
        employee_assignment_id=schedule.employee_assignment_id,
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


def _has_schedule_evidence(schedule, *, lock=False):
    records = AttendanceRecord.objects.filter(schedule_id=schedule.pk)
    if lock:
        records = records.select_for_update()
    if records.exists():
        return True
    return FaceVerificationLog.objects.filter(schedule_id=schedule.pk).exists()


def _contract_schedule_shift_is_effective(schedule, assignment):
    employee = assignment.employee
    if (
        not employee.automatic_schedule_enabled
        or employee.contract_start_date is None
        or employee.contract_start_date > schedule.work_date
    ):
        return False
    if employee.automatic_schedule_shift_id == schedule.shift_id:
        return True

    selected_shift = employee.automatic_schedule_shift
    if selected_shift is None or selected_shift.office_id == assignment.position.office_id:
        return False
    if assignment.end_date is None:
        return False
    future_placements = EmployeeAssignment.objects.filter(
        employee=employee,
        is_primary=True,
        start_date__gt=max(schedule.work_date, assignment.end_date),
        position__office_id=selected_shift.office_id,
    ).select_related("position__office", "position__department").order_by("start_date", "pk")
    # A Shift in another branch applies to this date only when that branch has an
    # explicitly dated later placement; the saved source-branch Shift remains valid.
    return any(not _placement_errors(candidate, candidate.start_date) for candidate in future_placements)


def _record_retained_cancelled(result, event, schedule, reason, *, conflict=False):
    event.restoration_skipped_reason = reason
    event.save(update_fields=["restoration_skipped_reason"])
    result.skipped_count += 1
    result.retained_cancelled_count += 1
    result.retained_cancelled_reasons[reason] = result.retained_cancelled_reasons.get(reason, 0) + 1
    if conflict:
        result.conflict_count += 1
    result.blocking_conflicts.append(f"Schedule #{schedule.pk}: {reason}")


def _schedule_deactivation_snapshot(operation, schedule):
    return EmployeeScheduleDeactivation.objects.create(
        operation=operation,
        schedule=schedule,
        previous_status=schedule.status,
        previous_shift_id=schedule.shift_id,
        previous_work_date=schedule.work_date,
        previous_start_at=schedule.scheduled_start_at,
        previous_break_start_at=schedule.scheduled_break_start_at,
        previous_break_end_at=schedule.scheduled_break_end_at,
        previous_end_at=schedule.scheduled_end_at,
        previous_grace_period_minutes=schedule.grace_period_minutes,
        previous_early_checkin_window_minutes=schedule.early_checkin_window_minutes,
        previous_timing_override=schedule.timing_override,
    )


def _cancel_future_employee_schedules(employee, operation, now):
    schedules = EmployeeSchedule.objects.filter(
        employee_assignment__employee=employee,
        status__in=EmployeeSchedule.LIVE_STATUSES,
        scheduled_start_at__gt=now,
        cancellation_reason="",
        cancelled_by_holiday__isnull=True,
    ).select_related(
        "employee_assignment__position__office",
        "shift__office",
    ).order_by("pk").select_for_update()
    if operation.assignment_id is None:
        return 0, schedules.count()
    schedules = schedules.filter(employee_assignment_id=operation.assignment_id)
    cancelled = 0
    skipped = 0
    for schedule in schedules:
        if _has_schedule_evidence(schedule, lock=True) or _has_protected_request(schedule):
            skipped += 1
            continue
        _schedule_deactivation_snapshot(operation, schedule)
        schedule.status = EmployeeSchedule.Status.CANCELLED
        schedule.cancellation_reason = EmployeeSchedule.CancellationReason.EMPLOYEE_DEACTIVATION
        schedule.save(update_fields=["status", "cancellation_reason", "updated_at"])
        cancelled += 1
    return cancelled, skipped


def _event_matches_current_schedule(event, schedule):
    return (
        schedule.shift_id == event.previous_shift_id
        and schedule.work_date == event.previous_work_date
        and schedule.scheduled_start_at == event.previous_start_at
        and schedule.scheduled_break_start_at == event.previous_break_start_at
        and schedule.scheduled_break_end_at == event.previous_break_end_at
        and schedule.scheduled_end_at == event.previous_end_at
        and schedule.grace_period_minutes == event.previous_grace_period_minutes
        and schedule.early_checkin_window_minutes == event.previous_early_checkin_window_minutes
        and schedule.timing_override == event.previous_timing_override
    )


def _restoration_block(schedule, event, operation, assignment, now, *, lock_evidence=True):
    if schedule.status != EmployeeSchedule.Status.CANCELLED:
        return "Schedule is no longer cancelled."
    if schedule.cancellation_reason != EmployeeSchedule.CancellationReason.EMPLOYEE_DEACTIVATION:
        return "A newer or different cancellation cause is recorded."
    if operation.assignment_id is None or schedule.employee_assignment_id != operation.assignment_id:
        return "The schedule does not belong to the deactivation's original assignment."
    if assignment.pk != operation.assignment_id:
        return "The employee's effective assignment changed; the former placement is not restored."
    if not _event_matches_current_schedule(event, schedule):
        return "The cancelled schedule was edited after deactivation."
    if schedule.scheduled_start_at <= now:
        return "The scheduled start has passed; elapsed schedules are not revived."
    if _has_schedule_evidence(schedule, lock=lock_evidence) or _has_protected_request(schedule):
        return "Attendance evidence or an active Leave/Business Trip request now protects this schedule."
    if schedule.cancelled_by_holiday_id or holidays_on(schedule.shift.office, schedule.work_date).exists():
        return "A holiday cancellation or active holiday protects this schedule."

    employee_assignment = schedule.employee_assignment
    position = employee_assignment.position
    if (
        not position.is_active
        or not position.office.is_active
        or employee_assignment.start_date > schedule.work_date
        or not employee_assignment.is_effective_active_on(schedule.work_date)
        or position.office_id != schedule.shift.office_id
        or (
            position.department_id
            and (
                not position.department.is_active
                or position.department.office_id != position.office_id
            )
        )
    ):
        return "The assignment, contract, position, department, or branch is no longer eligible."
    if not schedule.shift.is_active:
        return "The saved Shift is inactive."
    if schedule.schedule_source == EmployeeSchedule.ScheduleSource.CONTRACT:
        if not _contract_schedule_shift_is_effective(schedule, employee_assignment):
            return "The contract schedule no longer matches the employee's active scheduling setup."
    elif schedule.schedule_source == EmployeeSchedule.ScheduleSource.GENERATED:
        from attendance.services.scheduling import _recurrence_exclusion

        reason = _recurrence_exclusion(
            schedule, schedule.shift,
            set(schedule.shift.target_assignments.values_list("pk", flat=True)),
        )
        if reason:
            return f"The Shift General Schedule no longer includes this date: {reason}"
    return ""


def _restore_operation_schedules(operation, assignment, actor_user, now):
    from attendance.services.scheduling import SCHEDULE_TIMING_FIELDS, individual_timing_reason

    result = LifecycleResult()
    events = operation.schedule_records.filter(
        restored_at__isnull=True,
    ).select_related(
        "schedule__employee_assignment__employee",
        "schedule__employee_assignment__position__office",
        "schedule__employee_assignment__position__department",
        "schedule__shift__office",
        "previous_shift__office",
    ).order_by("schedule_id", "pk")
    for event in events:
        schedule = lock_base_rows(EmployeeSchedule.objects.all()).select_related(
            "employee_assignment__employee",
            "employee_assignment__position__office",
            "employee_assignment__position__department",
            "shift__office",
        ).get(pk=event.schedule_id)
        reason = _restoration_block(schedule, event, operation, assignment, now)
        if reason:
            _record_retained_cancelled(result, event, schedule, reason)
            continue

        proposed = EmployeeSchedule.objects.get(pk=schedule.pk)
        proposed.status = event.previous_status
        proposed.cancellation_reason = ""
        update_fields = ["status", "cancellation_reason", "updated_at"]
        preserve_timing = schedule.timing_override is True or (
            schedule.timing_override is None and individual_timing_reason(schedule, schedule.shift)
        )
        if not preserve_timing:
            try:
                snapshot = build_schedule_snapshot(schedule.shift, schedule.work_date)
            except ShiftTimingError as exc:
                reason = f"The current Shift timing is invalid: {exc}"
                _record_retained_cancelled(result, event, schedule, reason, conflict=True)
                continue
            if snapshot.start <= now:
                reason = "The current Shift timing would start before reactivation completes."
                _record_retained_cancelled(result, event, schedule, reason)
                continue
            proposed.apply_snapshot(snapshot)
            update_fields.extend((*SCHEDULE_TIMING_FIELDS, "timing_override"))

        try:
            proposed.full_clean()
        except ValidationError as exc:
            reason = "; ".join(exc.messages)
            _record_retained_cancelled(result, event, schedule, reason, conflict=True)
            continue
        proposed.save(update_fields=update_fields)
        event.restored_at = now
        event.restored_by = actor_user
        event.restoration_skipped_reason = ""
        event.save(update_fields=["restored_at", "restored_by", "restoration_skipped_reason"])
        result.restored_count += 1
    return result


def _generate_assignment_schedules(employee, assignment, actor_user, today):
    from employees.services.contract_scheduling import generate_contract_schedules

    result = LifecycleResult()
    contract_result = generate_contract_schedules(
        employee, actor_user=actor_user, today=today, assignment=assignment,
    )
    result.created_count += contract_result.created_count
    result.skipped_count += contract_result.skipped_existing_count
    result.skipped_existing_count += contract_result.skipped_existing_count
    result.conflict_count += contract_result.conflict_count
    result.pending_reasons.extend(contract_result.pending_reasons)

    from attendance.models import Shift

    shifts = Shift.objects.filter(
        office_id=assignment.position.office_id,
        is_active=True,
        recurring_schedule_enabled=True,
    ).order_by("pk")
    for shift in shifts:
        start_date = max(
            today,
            assignment.start_date,
            shift.recurrence_start_date or today,
        )
        end_dates = [
            value for value in (shift.recurrence_end_date, assignment.effective_end_date)
            if value is not None
        ]
        end_date = min(end_dates) if end_dates else None
        if end_date is not None and start_date > end_date:
            continue
        generation = generate_schedules_for_shift(
            shift,
            actor_user=actor_user,
            start_date=start_date,
            end_date=end_date,
            assignment_id=assignment.pk,
            restore_holiday_cancelled=False,
        )
        result.created_count += generation.created_count
        result.skipped_count += generation.skipped_existing_count
        result.skipped_existing_count += generation.skipped_existing_count
        result.conflict_count += generation.conflict_count
        result.blocking_conflicts.extend(
            item.get("reason", "Schedule conflict.") for item in generation.conflicts
        )
    return result


def _merge_lifecycle_result(target, source):
    for name in (
        "created_count", "cancelled_count", "restored_count",
        "retained_cancelled_count", "skipped_count", "skipped_existing_count",
        "conflict_count",
    ):
        setattr(target, name, getattr(target, name) + getattr(source, name))
    target.eligible = target.eligible or source.eligible
    for reason in source.pending_reasons:
        if reason not in target.pending_reasons:
            target.pending_reasons.append(reason)
    for reason, count in source.retained_cancelled_reasons.items():
        target.retained_cancelled_reasons[reason] = (
            target.retained_cancelled_reasons.get(reason, 0) + count
        )
    target.blocking_conflicts.extend(source.blocking_conflicts)
    target.conflicts.extend(source.conflicts)


def _prepare_future_assignment_schedules(employee, actor_user, today):
    result = LifecycleResult()
    assignments = lock_base_rows(EmployeeAssignment.objects.all()).filter(
        employee=employee,
        is_primary=True,
        start_date__gt=today,
    ).select_related(
        "position__office", "position__department",
    ).order_by("start_date", "pk")
    for assignment in assignments:
        effective_end = assignment.effective_end_date
        overlaps = EmployeeAssignment.objects.select_for_update().filter(
            employee=employee,
            is_primary=True,
        ).exclude(pk=assignment.pk).filter(
            Q(end_date__isnull=True) | Q(end_date__gte=assignment.start_date),
        )
        if effective_end is not None:
            overlaps = overlaps.filter(start_date__lte=effective_end)
        if overlaps.exists():
            result.conflict_count += 1
            result.blocking_conflicts.append(
                f"Future assignment #{assignment.pk} overlaps another primary placement; "
                "its schedules were not generated."
            )
            continue
        errors = _placement_errors(assignment, assignment.start_date)
        if errors:
            result.skipped_count += 1
            result.blocking_conflicts.extend(
                f"Future assignment #{assignment.pk}: {reason}" for reason in errors
            )
            continue
        _merge_lifecycle_result(
            result,
            _generate_assignment_schedules(employee, assignment, actor_user, today),
        )
    return result


@schedule_atomic()
def transition_employee_state(employee, *, previous_state=None, actor_user=None, ip_address=None):
    """Reconcile schedules for an already-saved employee transition atomically."""
    now = timezone.now()
    previous_state = previous_state or {}
    previous_status = previous_state.get("employment_status")
    current_status = employee.employment_status
    result = LifecycleResult()

    lock_employee_schedule_scope(employee.pk)
    employee = Employee.objects.select_for_update().get(pk=employee.pk)
    today = timezone.localdate(now)

    if (
        previous_status == Employee.EmploymentStatus.ACTIVE
        and current_status == Employee.EmploymentStatus.INACTIVE
    ):
        assignments = effective_primary_assignments(employee, today, lock=True)
        previous_assignment_id = previous_state.get("primary_assignment_id")
        original_assignment = EmployeeAssignment.objects.filter(
            pk=previous_assignment_id, employee=employee,
        ).first() if previous_assignment_id else None
        if original_assignment is None and len(assignments) == 1:
            original_assignment = assignments[0]
        operation = EmployeeDeactivationOperation.objects.create(
            employee=employee,
            assignment=original_assignment,
            actor_user=actor_user,
        )
        result.cancelled_count, result.skipped_count = _cancel_future_employee_schedules(
            employee, operation, now,
        )
        if original_assignment is None:
            result.blocking_conflicts.append(
                "No unique current primary assignment was available; future schedules were left unchanged."
            )
        office = original_assignment.position.office if original_assignment else None
        log_action(
            actor_user=actor_user,
            office=office,
            action=AuditLog.Action.UPDATE,
            entity_type="Employee",
            object_id=employee.pk,
            before_data={"employment_status": previous_status},
            after_data={
                "employment_status": current_status,
                "deactivation_operation_id": operation.pk,
                "cancelled_schedule_count": result.cancelled_count,
                "protected_schedule_count": result.skipped_count,
            },
            reason="Employee status changed; only future, unworked schedules were cancelled with recovery provenance.",
            ip_address=ip_address,
        )
        return result

    if previous_status == Employee.EmploymentStatus.INACTIVE and current_status == Employee.EmploymentStatus.ACTIVE:
        assignments = effective_primary_assignments(employee, today, lock=True)
        if len(assignments) != 1:
            raise ValidationError({
                "employment_status": (
                    "Activation requires exactly one valid primary assignment effective today; "
                    "future or overlapping placements cannot be selected automatically."
                )
            })
        assignment = assignments[0]
        if errors := _placement_errors(assignment, today):
            raise ValidationError({"employment_status": errors})

        operations = list(
            EmployeeDeactivationOperation.objects.select_for_update().filter(
                employee=employee,
                reactivated_at__isnull=True,
            ).order_by("-deactivated_at", "-pk")
        )
        operation = operations[0] if len(operations) == 1 else None
        if len(operations) > 1:
            pending = EmployeeScheduleDeactivation.objects.filter(
                operation__in=operations, restored_at__isnull=True,
            )
            skipped = pending.count()
            reason = "Multiple unclosed deactivation operations exist; no cancelled schedules were restored."
            result.skipped_count += skipped
            result.retained_cancelled_count += skipped
            if skipped:
                result.retained_cancelled_reasons[reason] = skipped
            result.blocking_conflicts.append(
                reason
            )
        elif operation is not None:
            if operation.assignment_id == assignment.pk:
                restored = _restore_operation_schedules(operation, assignment, actor_user, now)
                _merge_lifecycle_result(result, restored)
            else:
                pending = operation.schedule_records.filter(restored_at__isnull=True)
                skipped = pending.count()
                reason = "The effective placement changed; schedules from the former assignment were not restored."
                result.skipped_count += skipped
                result.retained_cancelled_count += skipped
                if skipped:
                    result.retained_cancelled_reasons[reason] = skipped
                pending.update(
                    restoration_skipped_reason=reason
                )
                result.blocking_conflicts.append(
                    "The effective assignment changed. Schedules from the former branch were intentionally not restored."
                )
            operation.reactivated_at = now
            operation.reactivated_by = actor_user
            operation.reactivation_assignment = assignment
            operation.restored_schedule_count = result.restored_count
            operation.skipped_schedule_count = result.skipped_count
            operation.save(update_fields=[
                "reactivated_at", "reactivated_by", "reactivation_assignment",
                "restored_schedule_count", "skipped_schedule_count",
            ])

        if operation is None or operation.assignment_id != assignment.pk:
            generated = _generate_assignment_schedules(employee, assignment, actor_user, today)
            _merge_lifecycle_result(result, generated)
        else:
            from employees.services.contract_scheduling import generate_contract_schedules

            generated = generate_contract_schedules(
                employee, actor_user=actor_user, today=today, assignment=assignment,
            )
            result.created_count += generated.created_count
            result.skipped_count += generated.skipped_existing_count
            result.conflict_count += generated.conflict_count
            result.pending_reasons.extend(generated.pending_reasons)
            result.conflicts.extend(generated.conflicts)
        _merge_lifecycle_result(
            result,
            _prepare_future_assignment_schedules(employee, actor_user, today),
        )
        log_action(
            actor_user=actor_user,
            office=assignment.position.office,
            action=AuditLog.Action.UPDATE,
            entity_type="Employee",
            object_id=employee.pk,
            before_data={"employment_status": previous_status},
            after_data={
                "employment_status": current_status,
                "assignment_id": assignment.pk,
                "restored_schedule_count": result.restored_count,
                "skipped_schedule_count": result.skipped_count,
                "retained_cancelled_schedule_count": result.retained_cancelled_count,
                "created_schedule_count": result.created_count,
            },
            reason="Employee explicitly reactivated against the one valid current primary assignment.",
            ip_address=ip_address,
        )
        return result

    old_assignment_id = previous_state.get("primary_assignment_id")
    assignments = effective_primary_assignments(employee, today, lock=True)
    current_assignment = assignments[0] if len(assignments) == 1 else None
    if current_status == Employee.EmploymentStatus.ACTIVE and len(assignments) > 1:
        result.blocking_conflicts.append(
            "Multiple primary assignments are effective today; assignment schedules were not reconciled."
        )
        return result
    if (
        current_status == Employee.EmploymentStatus.ACTIVE
        and current_assignment is not None
        and old_assignment_id != current_assignment.pk
        and previous_state
    ):
        previous_assignment = EmployeeAssignment.objects.filter(
            pk=old_assignment_id, employee=employee,
        ).first() if old_assignment_id else None
        if previous_assignment:
            result.cancelled_count += _cancel_assignment_schedules(
                previous_assignment, current_assignment.start_date, now, actor_user,
            )
        generated = _generate_assignment_schedules(employee, current_assignment, actor_user, today)
        _merge_lifecycle_result(result, generated)
        _merge_lifecycle_result(
            result,
            _prepare_future_assignment_schedules(employee, actor_user, today),
        )
        return result

    if current_status == Employee.EmploymentStatus.ACTIVE and previous_state and old_assignment_id:
        previous_assignment = EmployeeAssignment.objects.filter(
            pk=old_assignment_id, employee=employee,
        ).first()
        if previous_assignment is not None:
            previous_end = previous_state.get("primary_assignment_effective_end_date")
            current_end = previous_assignment.effective_end_date
            if (
                current_end is not None
                and (previous_end is None or current_end < previous_end)
            ):
                result.cancelled_count += _cancel_assignment_schedules(
                    previous_assignment,
                    current_end + timedelta(days=1),
                    now,
                    actor_user,
                )

    from employees.services.contract_scheduling import synchronize_employee

    synchronized = synchronize_employee(
        employee, actor_user=actor_user, previous=previous_state, today=today,
    )
    result.created_count += synchronized.created_count
    result.cancelled_count += synchronized.cancelled_count
    result.restored_count += synchronized.restored_count
    result.skipped_count += synchronized.skipped_existing_count
    result.skipped_existing_count += synchronized.skipped_existing_count
    result.conflict_count += synchronized.conflict_count
    result.eligible = synchronized.eligible
    result.pending_reasons.extend(synchronized.pending_reasons)
    result.conflicts.extend(synchronized.conflicts)
    if current_status == Employee.EmploymentStatus.ACTIVE:
        _merge_lifecycle_result(
            result,
            _prepare_future_assignment_schedules(employee, actor_user, today),
        )
    return result


def _cancel_assignment_schedules(assignment, effective_start, now, actor_user):
    schedules = EmployeeSchedule.objects.filter(
        employee_assignment=assignment,
        work_date__gte=effective_start,
        status__in=EmployeeSchedule.LIVE_STATUSES,
        scheduled_start_at__gt=now,
        cancellation_reason="",
        cancelled_by_holiday__isnull=True,
    ).order_by("pk").select_for_update()
    cancelled = 0
    for schedule in schedules:
        if _has_schedule_evidence(schedule, lock=True) or _has_protected_request(schedule):
            continue
        previous_status = schedule.status
        schedule.status = EmployeeSchedule.Status.CANCELLED
        schedule.cancellation_reason = EmployeeSchedule.CancellationReason.ASSIGNMENT_TRANSITION
        schedule.save(update_fields=["status", "cancellation_reason", "updated_at"])
        log_action(
            actor_user=actor_user,
            office=schedule.shift.office,
            action=AuditLog.Action.UPDATE,
            entity_type="EmployeeSchedule",
            object_id=schedule.pk,
            before_data={"status": previous_status, "assignment_id": assignment.pk},
            after_data={
                "status": schedule.status,
                "cancellation_reason": schedule.cancellation_reason,
            },
            reason="Schedule cancelled because its primary assignment ends before this work date.",
        )
        cancelled += 1
    return cancelled


@schedule_atomic()
def deactivate_employee(employee_id, *, actor_user=None, ip_address=None):
    lock_employee_schedule_scope(employee_id)
    employee = Employee.objects.select_for_update().get(pk=employee_id)
    if employee.employment_status != Employee.EmploymentStatus.ACTIVE:
        raise ValidationError({"employment_status": "Only an active employee can be deactivated."})
    previous_state = {
        "employment_status": employee.employment_status,
    }
    from employees.services.contract_scheduling import snapshot_employee_state

    previous_state.update(snapshot_employee_state(employee))
    employee.employment_status = Employee.EmploymentStatus.INACTIVE
    employee.save(update_fields=["employment_status", "updated_at"])
    result = transition_employee_state(
        employee, previous_state=previous_state, actor_user=actor_user, ip_address=ip_address,
    )
    return employee, result


@schedule_atomic()
def activate_employee(employee_id, *, actor_user=None, ip_address=None):
    lock_employee_schedule_scope(employee_id)
    employee = Employee.objects.select_for_update().get(pk=employee_id)
    if employee.employment_status != Employee.EmploymentStatus.INACTIVE:
        raise ValidationError({"employment_status": "Only an inactive employee can be reactivated."})
    previous_state = {
        "employment_status": employee.employment_status,
    }
    from employees.services.contract_scheduling import snapshot_employee_state

    previous_state.update(snapshot_employee_state(employee))
    employee.employment_status = Employee.EmploymentStatus.ACTIVE
    employee.save(update_fields=["employment_status", "updated_at"])
    result = transition_employee_state(
        employee, previous_state=previous_state, actor_user=actor_user, ip_address=ip_address,
    )
    return employee, result
