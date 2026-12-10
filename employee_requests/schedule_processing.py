from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime

from django.utils import timezone

from attendance.models import AttendanceRecord, EmployeeSchedule
from attendance.services.workflow import AUTOMATIC_ABSENCE_NOTE
from audittrail.models import AuditLog
from audittrail.services import log_action
from employees.models import Employee
from employee_requests.models import EmployeeRequest, LeaveType

from .attendance_adjustments import (
    adjustment_targets, apply_attendance_adjustments, describe_adjustments,
)
from .workflow_permissions import can_process_request

LEAVE_CANCEL_NOTE_PREFIX = "Cancelled - Approved leave (Request "


@dataclass
class ScheduleProcessingTarget:
    schedule_id: int
    work_date: str
    starts_at: datetime
    ends_at: datetime
    schedule_status: str
    schedule_source: str
    shift: str
    has_actual_attendance: bool
    existing_cancel_note: str
    action: str
    reason: str


@dataclass
class ScheduleProcessingPreview:
    request_id: int
    request_number: str
    supported: bool
    can_apply: bool
    block_reason: str = ""
    warning: str = ""
    targets: list[ScheduleProcessingTarget] = field(default_factory=list)
    adjustments: list[dict] = field(default_factory=list)
    fingerprint: str = ""
    request_status: str = ""
    request_type: str = ""
    duration_type: str = ""
    start_date: str = ""
    end_date: str = ""

    @property
    def affected_ids(self):
        return [t.schedule_id for t in self.targets if t.action == "cancel"]

    @property
    def zero_matches(self):
        return self.supported and len(self.targets) == 0 and not self.block_reason


def _fingerprint(request_record, targets, records=(), adjustments=()):
    parts = [
        str(request_record.pk),
        request_record.request_number,
        request_record.status,
        request_record.request_type,
        request_record.duration_type or "",
        str(request_record.start_date),
        str(request_record.end_date),
        str(request_record.branch_id or ""),
        str(request_record.employee_assignment_id or ""),
        str(request_record.schedule_processed_at or ""),
        str(request_record.updated_at or ""),
    ]
    if request_record.leave_type_id:
        parts.extend((str(request_record.leave_type_id), request_record.leave_type.code, request_record.leave_type.name))
    for t in targets:
        parts.extend((
            str(t.schedule_id), t.work_date, t.starts_at.isoformat(), t.ends_at.isoformat(),
            t.schedule_status, t.existing_cancel_note, t.action, t.reason,
        ))
    for record in records:
        parts.extend((str(record.pk), str(record.updated_at)))
    parts.append(json.dumps(adjustments, sort_keys=True))
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _leave_attendance_conflict(record):
    if record is None:
        return ""
    if record.leave_request_id or record.leave_type_id:
        return "Attendance already has processed leave attribution."
    if record.reviewed_at or record.reviewed_by_id or record.review_status != AttendanceRecord.ReviewStatus.NOT_REQUIRED:
        return "Attendance has a review decision or is pending review."
    if (
        record.first_check_in_at or record.last_check_out_at or record.total_work_minutes
        or record.late_minutes or record.early_leave_minutes or record.approved_overtime_minutes
        or record.events.exists()
    ):
        return "Attendance contains punches, events, corrections or recorded minutes."
    if record.status == AttendanceRecord.Status.SCHEDULED and not record.remarks:
        return ""
    if record.status == AttendanceRecord.Status.ABSENT and record.remarks.strip() == AUTOMATIC_ABSENCE_NOTE:
        return ""
    return f"Existing attendance ({record.get_status_display()}) requires manual review."


def _leave_schedules(request_record):
    return EmployeeSchedule.objects.filter(
        employee_assignment_id=request_record.employee_assignment_id,
        work_date__range=(request_record.start_date, request_record.end_date),
    ).order_by("work_date", "pk")


def build_schedule_processing_preview(request_record, *, actor_user=None, records=None):
    request_record = EmployeeRequest.objects.select_related(
        "employee_assignment__position__office",
        "employee_assignment__position__department",
        "employee_assignment__employee",
        "branch", "leave_type",
    ).get(pk=request_record.pk)
    preview = ScheduleProcessingPreview(
        request_id=request_record.pk,
        request_number=request_record.request_number,
        supported=False,
        can_apply=False,
        request_status=request_record.status,
        request_type=request_record.request_type,
        duration_type=request_record.duration_type or EmployeeRequest.DurationType.FULL_DAY,
        start_date=str(request_record.start_date),
        end_date=str(request_record.end_date),
    )

    if request_record.status != EmployeeRequest.Status.APPROVED:
        preview.block_reason = "Only approved requests can be processed by Staff HR."
        return preview
    if request_record.schedule_processed_at is not None:
        preview.supported = True
        preview.can_apply = False
        preview.block_reason = "Schedule processing has already been recorded for this request."
        preview.fingerprint = _fingerprint(request_record, [])
        return preview

    assignment = request_record.employee_assignment
    position = getattr(assignment, "position", None)
    if position is None or getattr(position, "office_id", None) is None:
        preview.block_reason = "The request's employee assignment/branch is missing or invalid; processing is blocked."
        return preview
    if request_record.branch_id and request_record.branch_id != position.office_id:
        preview.block_reason = "The request branch does not match the employee assignment office; processing is blocked."
        return preview

    duration = request_record.duration_type or EmployeeRequest.DurationType.FULL_DAY
    if request_record.request_type != EmployeeRequest.RequestType.LEAVE:
        is_trip = request_record.request_type == EmployeeRequest.RequestType.BUSINESS_TRIP
        if not is_trip and request_record.workflow_stage != EmployeeRequest.STAFF_HR_REVIEW:
            preview.block_reason = "This request belongs to an earlier workflow and requires a manual transition decision."
            return preview
        if records is None:
            records = [] if is_trip else list(adjustment_targets(request_record))
        try:
            preview.adjustments = describe_adjustments(request_record, records)
        except ValueError as exc:
            preview.block_reason = str(exc)
            return preview
        preview.supported = preview.can_apply = True
        preview.warning = (
            "Confirm completion of the approved business trip."
            if is_trip else "Confirm the approved attendance adjustments below."
        )
        preview.fingerprint = _fingerprint(request_record, [], records, preview.adjustments)
        return preview
    if duration != EmployeeRequest.DurationType.FULL_DAY:
        preview.block_reason = (
            f"{request_record.get_duration_type_display()} leave cannot be safely applied to full-day schedules without a verified target interval. "
            "Processing is blocked; no schedules were changed."
        )
        return preview

    if not request_record.leave_type_id:
        preview.block_reason = "The approved request has no leave type."
        return preview

    schedules = _leave_schedules(request_record).select_related("shift", "attendance_record")
    overlapping_leave = AttendanceRecord.objects.filter(
        schedule__employee_assignment__employee_id=assignment.employee_id,
        leave_request__isnull=False,
    )

    this_note = f"{LEAVE_CANCEL_NOTE_PREFIX}{request_record.request_number})"
    targets = []
    blockers = []
    attendance_records = []
    for sch in schedules:
        record = getattr(sch, "attendance_record", None)
        if record is not None:
            attendance_records.append(record)
        conflict = _leave_attendance_conflict(record)
        note = (sch.notes or "").strip()
        if sch.shift.office_id != position.office_id:
            action, reason = "blocked", "Schedule is outside the request branch."
        elif sch.status == EmployeeSchedule.Status.CANCELLED and sch.cancelled_by_holiday_id:
            action, reason = "noop", "Non-working day: schedule cancelled for a holiday."
        elif record and record.status in (AttendanceRecord.Status.HOLIDAY, AttendanceRecord.Status.REST_DAY):
            action, reason = "noop", f"Non-working day: {record.get_status_display()}."
        elif sch.status not in EmployeeSchedule.LIVE_STATUSES and not (
            sch.status == EmployeeSchedule.Status.CANCELLED and this_note in note
        ):
            action, reason = "blocked", f"Schedule is {sch.get_status_display()}."
        elif conflict:
            action, reason = "blocked", conflict
        elif overlapping_leave.filter(
            schedule__scheduled_start_at__lt=sch.scheduled_end_at,
            schedule__scheduled_end_at__gt=sch.scheduled_start_at,
        ).exists():
            action, reason = "blocked", "The scheduled interval overlaps another processed leave."
        elif record and record.status == AttendanceRecord.Status.ABSENT:
            action, reason = "cancel", "Replace automatic Absent with processed leave."
        else:
            action, reason = "cancel", "Cancel the work schedule and record processed leave."
        if action == "blocked":
            blockers.append(f"Schedule #{sch.pk} ({sch.work_date}): {reason}")
        targets.append(ScheduleProcessingTarget(
            schedule_id=sch.pk, work_date=str(sch.work_date),
            starts_at=sch.scheduled_start_at, ends_at=sch.scheduled_end_at, schedule_status=sch.status,
            schedule_source=getattr(sch, "schedule_source", ""), shift=str(getattr(sch, "shift", "")),
            has_actual_attendance=bool(conflict), existing_cancel_note=note, action=action, reason=reason,
        ))

    preview.supported = True
    preview.targets = targets
    if not targets:
        preview.block_reason = "No matching schedules were found for the approved request period. No schedules were changed."
        preview.can_apply = False
    elif blockers:
        preview.block_reason = "Processing blocked: " + " ".join(blockers[:6]) + (" ..." if len(blockers) > 6 else "")
        preview.can_apply = False
    elif not preview.affected_ids:
        preview.block_reason = "No eligible work schedules remain in the approved period."
    else:
        preview.can_apply = True
        preview.warning = "Review affected schedules before confirming. Confirmation records an auditable Staff HR processing action."
    preview.fingerprint = _fingerprint(request_record, targets, attendance_records)
    return preview


def apply_schedule_processing(request_record, *, actor_user, office, ip_address=None, fingerprint=""):
    from django.core.exceptions import PermissionDenied
    from django.db import transaction as db_transaction
    from . import workflows

    with db_transaction.atomic():
        locked = workflows.lock_request(request_record.pk)
        if not can_process_request(actor_user, locked) or office.pk != locked.branch_id:
            raise PermissionDenied("You are not authorized to process this request.")
        workflow_task = None
        if locked.workflow_version_id:
            from django.contrib.auth import get_user_model

            actor_user = get_user_model().objects.get(pk=actor_user.pk)
            if workflows.read_only(actor_user) or not can_process_request(actor_user, locked):
                raise PermissionDenied("You are not authorized to process this request.")
            if locked.schedule_processed_at is None:
                workflow_task = locked.workflow_tasks.select_for_update().filter(
                    state=workflows.State.ACTIVE, step__action=workflows.Action.PROCESS,
                ).first()
                if workflow_task is None or not workflows.can_act(actor_user, workflow_task):
                    raise PermissionDenied("The processing step is not assigned to this account.")
        before = {"schedule_processed_at": str(locked.schedule_processed_at) if locked.schedule_processed_at else None}
        if locked.schedule_processed_at is not None:
            return locked, "already_processed", []
        if locked.request_type == EmployeeRequest.RequestType.LEAVE:
            # Serialize leave for this employee across assignments, and lock the
            # schedules before previewing attendance, as the scan path does.
            Employee.objects.select_for_update().get(pk=locked.employee_assignment.employee_id)
            if locked.leave_type_id:
                LeaveType.objects.select_for_update().get(pk=locked.leave_type_id)
            schedule_ids = list(_leave_schedules(locked).select_for_update().values_list("pk", flat=True))
            list(AttendanceRecord.objects.select_for_update().filter(schedule_id__in=schedule_ids))
        records = (
            list(adjustment_targets(locked).select_for_update())
            if locked.workflow_stage == EmployeeRequest.STAFF_HR_REVIEW
            and locked.request_type in EmployeeRequest.DIRECT_HR_TYPES
            and locked.status == EmployeeRequest.Status.APPROVED
            else []
        )
        preview = build_schedule_processing_preview(locked, actor_user=actor_user, records=records)
        if fingerprint and fingerprint != preview.fingerprint:
            raise ValueError("The request or its target schedules changed since preview. Review the updated preview before confirming.")
        if not preview.can_apply:
            raise ValueError(preview.block_reason or "Schedule processing cannot be applied safely.")

        schedule_qs = EmployeeSchedule.objects.select_for_update().filter(
            pk__in=preview.affected_ids, employee_assignment=locked.employee_assignment,
            work_date__range=(locked.start_date, locked.end_date),
        )
        locked_schedules = {s.pk: s for s in schedule_qs}
        if set(locked_schedules) != set(preview.affected_ids):
            raise ValueError("Target schedules changed since preview. Review the updated preview before confirming.")
        this_note = f"{LEAVE_CANCEL_NOTE_PREFIX}{locked.request_number})"
        results = []
        for sid in preview.affected_ids:
            sch = locked_schedules[sid]
            record = AttendanceRecord.objects.filter(schedule=sch).first()
            if conflict := _leave_attendance_conflict(record):
                raise ValueError(f"Schedule #{sch.pk}: {conflict}")
            if sch.status not in EmployeeSchedule.LIVE_STATUSES and not (
                sch.status == EmployeeSchedule.Status.CANCELLED and this_note in sch.notes
            ):
                raise ValueError(f"Schedule #{sch.pk} status changed to '{sch.status}'. Processing blocked.")
            sch.status = EmployeeSchedule.Status.CANCELLED
            existing = (sch.notes or "").strip()
            if this_note not in existing:
                sch.notes = f"{existing}\n{this_note}".strip()
            sch.save(update_fields=["status", "notes", "updated_at"])
            record = record or AttendanceRecord(schedule=sch)
            previous_status = record.status if record.pk else None
            record.status = AttendanceRecord.Status.ON_LEAVE
            record.leave_request = locked
            record.leave_type = locked.leave_type
            record.leave_type_code = locked.leave_type.code
            record.leave_type_name = locked.leave_type.name
            record.save()
            results.append({
                "schedule_id": sch.pk, "work_date": str(sch.work_date), "result": "cancelled",
                "attendance_record_id": record.pk, "previous_attendance_status": previous_status,
                "attendance_status": record.status, "leave_type_code": record.leave_type_code,
                "leave_type_name": record.leave_type_name,
            })
        if preview.adjustments:
            apply_attendance_adjustments(locked, records, preview.adjustments, actor_user=actor_user)
            results.extend(preview.adjustments)
        now = timezone.now()
        locked.schedule_processed_at = now
        locked.schedule_processed_by = actor_user
        locked.save(update_fields=["schedule_processed_at", "schedule_processed_by", "updated_at"])
        log_action(
            actor_user=actor_user,
            office=office,
            action=AuditLog.Action.UPDATE,
            entity_type="EmployeeRequest",
            object_id=locked.pk,
            before_data=before,
            after_data={
                "schedule_processed_at": now.isoformat(),
                "schedule_processed_by_id": getattr(actor_user, "pk", None),
                "affected_schedule_ids": preview.affected_ids,
                "results": results,
            },
            reason=f"Staff HR processed approved {locked.get_request_type_display()} (preview confirmed).",
            ip_address=ip_address,
        )
        if workflow_task is not None:
            workflows.complete(workflow_task, actor_user, "processed")
        return locked, "applied", results
