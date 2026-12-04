from django.utils import timezone

from attendance.models import AttendanceEvent, AttendanceRecord

from .models import EmployeeRequest


def adjustment_targets(request_record):
    return AttendanceRecord.objects.filter(
        schedule__employee_assignment_id=request_record.employee_assignment_id,
        schedule__work_date__range=(request_record.start_date, request_record.end_date),
    ).filter(
        **({"pk": request_record.attendance_record_id} if request_record.attendance_record_id else {})
    ).order_by("pk")


def describe_adjustments(request_record, records):
    kind = request_record.request_type
    types = EmployeeRequest.RequestType
    if kind == types.BUSINESS_TRIP:
        if not request_record.travel_destination:
            raise ValueError("The travel destination is missing. Record the destination before completing processing.")
        return []
    if kind == types.ATTENDANCE_CORRECTION and not request_record.attendance_record_id:
        raise ValueError("An attendance correction requires a specific attendance record.")
    if not records:
        raise ValueError("No attendance records match this assignment and request period.")
    starts = request_record.requested_check_in_at
    ends = request_record.requested_check_out_at
    if kind in {types.OVERTIME, types.ATTENDANCE_CORRECTION} and len(records) != 1:
        raise ValueError("The approved interval or correction must identify exactly one attendance record.")

    adjustments = []
    for record in records:
        result = {"attendance_record_id": record.pk}
        if kind == types.ABSENCE_PERMISSION:
            if record.status != AttendanceRecord.Status.ABSENT or record.first_check_in_at or record.last_check_out_at:
                continue
            result["description"] = f"Approved absence permission ({request_record.get_duration_type_display()})"
        elif kind == types.LATE_ARRIVAL:
            if not record.late_minutes:
                continue
            result["description"] = f"Approved late arrival ({record.late_minutes} recorded minutes)"
        elif kind == types.EARLY_DEPARTURE:
            if not record.early_leave_minutes:
                continue
            result["description"] = f"Approved early departure ({record.early_leave_minutes} recorded minutes)"
        elif kind == types.ATTENDANCE_CORRECTION:
            if not (starts or ends):
                raise ValueError("An approved correction must include a corrected timestamp.")
            effective_in = starts or record.first_check_in_at
            effective_out = ends or record.last_check_out_at
            if effective_in and effective_out and effective_out <= effective_in:
                raise ValueError("Corrected check-out must follow the effective check-in.")
            result["description"] = "Approved attendance timestamp correction"
            result["timestamps"] = {
                label: timestamp.isoformat()
                for label, timestamp in (("check-in", starts), ("check-out", ends))
                if timestamp is not None
            }
        elif kind == types.OVERTIME:
            if (
                not (starts and ends and record.first_check_in_at and record.last_check_out_at)
                or not record.first_check_in_at <= starts < ends <= record.last_check_out_at
            ):
                raise ValueError("The approved overtime interval must fall within recorded attendance.")
            minutes = int((ends - starts).total_seconds() // 60)
            if not minutes or record.approved_overtime_minutes:
                raise ValueError("An interval under one minute or a record with existing approved overtime needs manual review.")
            result["description"] = f"Approved overtime ({minutes} minutes)"
            result["approved_overtime_minutes"] = minutes
        adjustments.append(result)

    if not adjustments:
        raise ValueError("No attendance records show the exception covered by this request.")
    return adjustments


def apply_attendance_adjustments(request_record, records, adjustments, *, actor_user):
    by_id = {record.pk: record for record in records}
    for result in adjustments:
        record = by_id[result["attendance_record_id"]]
        description = result["description"]
        event_ids = []
        for label, timestamp in (
            ("check-in", request_record.requested_check_in_at),
            ("check-out", request_record.requested_check_out_at),
        ):
            if label not in result.get("timestamps", {}):
                continue
            event = AttendanceEvent.objects.create(
                attendance_record=record,
                event_type=AttendanceEvent.EventType.CORRECTION,
                source=AttendanceEvent.Source.APPROVED_CORRECTION,
                occurred_at=timestamp,
                created_by_user=actor_user,
                reason=f"Request {request_record.request_number}: corrected {label}",
            )
            event_ids.append(event.pk)
        if event_ids:
            result["correction_event_ids"] = event_ids
            description += " (" + ", ".join(
                f"{label} {timezone.localtime(value):%Y-%m-%d %H:%M}"
                for label, value in (
                    ("check-in", request_record.requested_check_in_at),
                    ("check-out", request_record.requested_check_out_at),
                )
                if value is not None
            ) + ")"
        record.remarks = f"{record.remarks}\n{description} (Request {request_record.request_number})".strip()
        fields = ["remarks", "updated_at"]
        if "approved_overtime_minutes" in result:
            record.approved_overtime_minutes = result["approved_overtime_minutes"]
            fields.append("approved_overtime_minutes")
        record.save(update_fields=fields)
