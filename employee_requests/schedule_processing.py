from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db.models import Q
from django.utils import timezone

from attendance.models import AttendanceEvent, AttendanceRecord, EmployeeSchedule, FaceVerificationLog
from attendance.services.scheduling import holidays_on, schedule_access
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
    uncovered_dates: list[tuple] = field(default_factory=list)
    adjustments: list[dict] = field(default_factory=list)
    fingerprint: str = ""
    request_status: str = ""
    request_type: str = ""
    duration_type: str = ""
    start_date: str = ""
    end_date: str = ""

    @property
    def affected_ids(self):
        return [t.schedule_id for t in self.targets if t.action in ("cancel", "cover")]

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
    if record.business_trip_request_id:
        return "Attendance already has processed Business Trip attribution."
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


def _request_schedules(request_record):
    return EmployeeSchedule.objects.filter(
        employee_assignment_id=request_record.employee_assignment_id,
        work_date__range=(request_record.start_date, request_record.end_date),
    ).order_by("work_date", "pk")


def _trip_conflict(record):
    if record is None:
        return ""
    if record.business_trip_request_id or record.leave_request_id or record.leave_type_id:
        return "Attendance already has processed Business Trip or Leave attribution."
    if record.status == AttendanceRecord.Status.ON_LEAVE:
        return "Attendance is already classified as Leave."
    if (
        record.reviewed_at or record.reviewed_by_id
        or record.review_status in (record.ReviewStatus.APPROVED, record.ReviewStatus.REJECTED)
    ):
        return "Attendance has an existing review decision."
    if record.events.filter(source=AttendanceEvent.Source.APPROVED_CORRECTION).exists() or record.requests.filter(
        status=EmployeeRequest.Status.APPROVED,
        request_type__in=EmployeeRequest.DIRECT_HR_TYPES,
    ).exists():
        return "Attendance is linked to an approved correction or adjustment."
    if record.status == AttendanceRecord.Status.ABSENT and (
        _leave_attendance_conflict(record)
        or FaceVerificationLog.objects.filter(schedule_id=record.schedule_id).exists()
    ):
        return "Absent attendance cannot be verified as an automatic no-show without evidence."
    return ""


def _trip_preview(request_record, preview, position):
    if (
        request_record.duration_type != EmployeeRequest.DurationType.FULL_DAY
        or request_record.requested_check_in_at or request_record.requested_check_out_at
    ):
        preview.block_reason = "Only verified full-day Business Trips can cover a work schedule."
        return preview
    if not request_record.travel_destination.strip():
        preview.block_reason = "The approved trip has no travel destination."
        return preview

    # Full-day coverage follows the work date, including the stored end of overnight work.
    schedules = list(_request_schedules(request_record).select_related("shift", "attendance_record"))
    attributed = AttendanceRecord.objects.filter(
        schedule__employee_assignment__employee_id=request_record.employee_assignment.employee_id,
    ).filter(
        Q(business_trip_request__isnull=False) | Q(leave_request__isnull=False)
    )
    records = []
    covered_intervals = []
    for schedule in schedules:
        record = getattr(schedule, "attendance_record", None)
        if record:
            records.append(record)
        note = (schedule.notes or "").strip()
        conflict = _trip_conflict(record)
        if schedule.shift.office_id != position.office_id:
            action, reason = "blocked", "Schedule is outside the request branch."
        elif (
            schedule.status in EmployeeSchedule.LIVE_STATUSES and schedule.is_holiday
            or schedule.status == EmployeeSchedule.Status.CANCELLED and schedule.cancelled_by_holiday_id
            or record and record.status in (AttendanceRecord.Status.HOLIDAY, AttendanceRecord.Status.REST_DAY)
        ):
            action, reason = "noop", "Non-working schedule."
        elif schedule.status not in (EmployeeSchedule.Status.SCHEDULED, EmployeeSchedule.Status.COMPLETED):
            action, reason = "blocked", f"Schedule is {schedule.get_status_display()}."
        elif conflict:
            action, reason = "blocked", conflict
        elif (
            timezone.is_naive(schedule.scheduled_start_at) or timezone.is_naive(schedule.scheduled_end_at)
            or schedule.scheduled_start_at >= schedule.scheduled_end_at
        ):
            action, reason = "blocked", "The stored schedule interval is invalid."
        elif any(
            start < schedule.scheduled_end_at and end > schedule.scheduled_start_at
            for start, end in covered_intervals
        ):
            action, reason = "blocked", "This interval overlaps another schedule in the same preview."
        elif attributed.filter(
            schedule__scheduled_start_at__lt=schedule.scheduled_end_at,
            schedule__scheduled_end_at__gt=schedule.scheduled_start_at,
        ).exists():
            action, reason = "blocked", "The scheduled interval overlaps another processed Business Trip or Leave."
        elif record and record.status == AttendanceRecord.Status.ABSENT:
            action, reason = "cover", "Reconcile the automatic no-show and record Business Trip."
        else:
            action, reason = "cover", "Record Business Trip with optional attendance."
        if action == "cover":
            covered_intervals.append((schedule.scheduled_start_at, schedule.scheduled_end_at))
        preview.targets.append(ScheduleProcessingTarget(
            schedule_id=schedule.pk, work_date=str(schedule.work_date),
            starts_at=schedule.scheduled_start_at, ends_at=schedule.scheduled_end_at,
            schedule_status=schedule.status, schedule_source=schedule.schedule_source, shift=str(schedule.shift),
            has_actual_attendance=bool(record and (
                record.first_check_in_at or record.last_check_out_at or record.events.exists()
            )),
            existing_cancel_note=note, action=action, reason=reason,
        ))

    scheduled_dates = {schedule.work_date for schedule in schedules}
    for offset in range((request_record.end_date - request_record.start_date).days + 1):
        day = request_record.start_date + timedelta(days=offset)
        if day not in scheduled_dates:
            reason = "Non-working date (holiday)" if holidays_on(position.office, day).exists() else "Missing schedule"
            preview.uncovered_dates.append((day.isoformat(), reason))

    preview.supported = True
    if any(target.action == "blocked" for target in preview.targets):
        preview.block_reason = "Resolve the schedule conflicts shown below before processing."
    elif not preview.affected_ids:
        preview.block_reason = "No eligible work schedules were found in the approved period."
    else:
        preview.can_apply = True
        preview.warning = "Covered schedules remain available for attendance under the usual attendance rules."
    preview.fingerprint = _fingerprint(request_record, preview.targets, records, preview.uncovered_dates)
    return preview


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
    if request_record.request_type == EmployeeRequest.RequestType.BUSINESS_TRIP:
        return _trip_preview(request_record, preview, position)
    if request_record.request_type != EmployeeRequest.RequestType.LEAVE:
        if request_record.workflow_stage != EmployeeRequest.STAFF_HR_REVIEW:
            preview.block_reason = "This request belongs to an earlier workflow and requires a manual transition decision."
            return preview
        if records is None:
            records = list(adjustment_targets(request_record))
        try:
            preview.adjustments = describe_adjustments(request_record, records)
        except ValueError as exc:
            preview.block_reason = str(exc)
            return preview
        preview.supported = preview.can_apply = True
        preview.warning = "Confirm the approved attendance adjustments below."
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

    schedules = _request_schedules(request_record).select_related("shift", "attendance_record")
    overlapping_coverage = AttendanceRecord.objects.filter(
        schedule__employee_assignment__employee_id=assignment.employee_id,
    ).filter(Q(leave_request__isnull=False) | Q(business_trip_request__isnull=False))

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
        elif sch.status in EmployeeSchedule.LIVE_STATUSES and sch.is_holiday:
            action, reason = "noop", "Non-working day: holiday."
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
        elif overlapping_coverage.filter(
            schedule__scheduled_start_at__lt=sch.scheduled_end_at,
            schedule__scheduled_end_at__gt=sch.scheduled_start_at,
        ).exists():
            action, reason = "blocked", "The scheduled interval overlaps another processed Leave or Business Trip."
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


@schedule_access()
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
        is_trip = locked.request_type == EmployeeRequest.RequestType.BUSINESS_TRIP
        if is_trip or locked.request_type == EmployeeRequest.RequestType.LEAVE:
            # Serialize coverage across assignments and use the finalizer's lock order.
            Employee.objects.select_for_update().get(pk=locked.employee_assignment.employee_id)
            if locked.leave_type_id:
                LeaveType.objects.select_for_update().get(pk=locked.leave_type_id)
            schedule_ids = list(_request_schedules(locked).order_by("pk").select_for_update().values_list("pk", flat=True))
            list(AttendanceRecord.objects.select_for_update().filter(schedule_id__in=schedule_ids).order_by("pk"))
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
            if is_trip:
                record = record or AttendanceRecord(schedule=sch)
                previous_status = record.status if record.pk else None
                record.business_trip_request = locked
                if record.status == AttendanceRecord.Status.ABSENT:
                    record.status = AttendanceRecord.Status.SCHEDULED
                    record.remarks = ""
                record.save()
                results.append({
                    "schedule_id": sch.pk, "work_date": str(sch.work_date), "result": "business_trip",
                    "attendance_record_id": record.pk, "previous_attendance_status": previous_status,
                    "attendance_status": record.status, "duty": "business_trip",
                })
                continue
            if conflict := _leave_attendance_conflict(record):
                raise ValueError(f"Schedule #{sch.pk}: {conflict}")
            if sch.status not in EmployeeSchedule.LIVE_STATUSES and not (
                sch.status == EmployeeSchedule.Status.CANCELLED and this_note in sch.notes
            ):
                raise ValueError(f"Schedule #{sch.pk} status changed to '{sch.status}'. Processing blocked.")
            sch.status = EmployeeSchedule.Status.CANCELLED
            sch.cancellation_reason = EmployeeSchedule.CancellationReason.APPROVED_LEAVE
            existing = (sch.notes or "").strip()
            if this_note not in existing:
                sch.notes = f"{existing}\n{this_note}".strip()
            sch.save(update_fields=["status", "cancellation_reason", "notes", "updated_at"])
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
