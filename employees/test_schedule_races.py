from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import connections
from django.db.models import Count
from django.test import Client, TransactionTestCase
from django.urls import reverse
from attendance import test_kiosk, test_schedule_recovery, test_shift_save_atomicity
from attendance.models import AttendanceDevice, AttendanceEvent, AttendancePolicy, AttendanceRecord, EmployeeSchedule
from attendance.services.schedule_recovery import recover_legacy_cancelled_schedule
from attendance.services.scheduling import schedule_atomic
from attendance.services.workflow import mark_incomplete_sessions
from employee_requests.schedule_processing import apply_schedule_processing
from employee_requests import test_approved_routing
from employees.models import Employee, EmployeeAssignment
from employees.services.lifecycle import (
    activate_employee, deactivate_employee, lock_employee_schedule_scope, save_employee_assignment,
)
from employees.services.contract_scheduling import generate_contract_schedules
from employees import test_lifecycle
from organization.models import Office, Position

def concurrently(*operations):
    gate=Barrier(len(operations))
    def run(operation):
        try:
            gate.wait(timeout=10)
            return operation()
        finally:
            connections.close_all()
    with ThreadPoolExecutor(max_workers=len(operations)) as pool:
        tasks=[pool.submit(run,operation) for operation in operations]
        return [task.result(timeout=30) for task in tasks]

class EmployeeScheduleRaceTests(TransactionTestCase):
    def test_transfer_races_legacy_schedule_recovery(self):
        fixture = test_schedule_recovery.LegacyScheduleRecoveryTests()
        fixture.client = Client()
        fixture.setUp()
        fixture.mark_as_legacy_cancelled()
        office = Office.objects.create(office_code="DEST", office_name="Destination")
        position = Position.objects.create(office=office, position_code="DEST", position_title="Destination")
        transfer = EmployeeAssignment(
            employee=fixture.employee, position=position, is_primary=True,
            assignment_type=EmployeeAssignment.AssignmentType.PRIMARY,
            start_date=fixture.schedule.work_date,
        )

        def recover():
            try:
                return recover_legacy_cancelled_schedule(
                    fixture.schedule.pk, target_status=EmployeeSchedule.Status.SCHEDULED,
                    reason="Verified original published schedule", actor_user=fixture.admin,
                )
            except ValidationError as exc:
                self.assertIn("assignment", str(exc).lower())

        concurrently(
            recover,
            lambda: save_employee_assignment(
                transfer, transition_assignment_ids=[fixture.assignment.pk], actor_user=fixture.admin,
            ),
        )
        fixture.assignment.refresh_from_db()
        fixture.schedule.refresh_from_db()
        self.assertEqual(fixture.assignment.end_date, transfer.start_date - timedelta(days=1))
        self.assertEqual(fixture.schedule.status, EmployeeSchedule.Status.CANCELLED)

    def test_schedule_edit_races_finalization(self):
        fixture = test_lifecycle.EmployeeLifecycleTests()
        fixture.setUp()
        admin = fixture.make_admin()
        schedule = fixture.make_schedule(-1)
        AttendancePolicy.objects.create(
            office=fixture.office, policy_name="Edit race", effective_from=schedule.work_date, closing_after_end_minutes=0,
        )
        client = Client()
        client.force_login(admin)
        response, _ = concurrently(
            lambda: client.post(reverse("attendance:schedule-update", args=[schedule.pk]), {
                "office": fixture.office.pk, "employee_assignment": fixture.assignment.pk,
                "shift": fixture.shift.pk, "work_date": schedule.work_date,
                "status": EmployeeSchedule.Status.SCHEDULED, "notes": "Edited concurrently", "action": "save",
            }),
            lambda: mark_incomplete_sessions(
                now=schedule.scheduled_end_at, start_date=schedule.work_date, end_date=schedule.work_date,
            ),
        )
        self.assertEqual(response.status_code, 302)
        schedule.refresh_from_db()
        self.assertEqual(schedule.notes, "Edited concurrently")
        self.assertEqual(AttendanceRecord.objects.get(schedule=schedule).status, AttendanceRecord.Status.ABSENT)

    def test_shift_timing_confirmation_races_verified_check_in(self):
        fixture = test_shift_save_atomicity.ShiftSaveEndpointTests()
        fixture.client = Client()
        fixture.setUp()
        shift = fixture.make_timing_shift()
        schedule = fixture.make_timing_schedule(shift, fixture.work_date)
        device = AttendanceDevice.objects.create(
            office=shift.office, device_code="RACE-DEVICE", device_name="Race Kiosk",
            device_type=AttendanceDevice.DeviceType.KIOSK, status=AttendanceDevice.Status.ACTIVE,
        )
        AttendancePolicy.objects.create(
            office=shift.office, policy_name="Capture race", effective_from=schedule.work_date, closing_after_end_minutes=60,
        )
        edit_url = reverse("attendance:shift-update", args=[shift.pk])
        data = fixture.timing_edit_data(shift)
        kiosk_client = Client()
        kiosk_client.cookies.update(fixture.client.cookies)
        verified = {
            "employee_id": schedule.employee.pk, "match_result": "matched", "match_score": 0.99,
            "liveness_result": "passed", "liveness_score": 0.99,
        }
        with (
            patch("attendance.views.timezone.now", return_value=schedule.scheduled_start_at - timedelta(minutes=10)),
            patch("attendance.views.verify_attendance_frame", return_value=verified),
        ):
            preview = fixture.client.post(edit_url, {**data, "action": "preview"})
            response, capture = concurrently(
                lambda: fixture.client.post(edit_url, {**data, "schedule_preview_token": preview.context["schedule_preview_token"]}),
                lambda: kiosk_client.post(reverse("attendance:kiosk-verify"), {
                    "device_id": device.pk, "image": test_kiosk.KioskFixtureMixin._encoded_image(),
                }),
            )
        self.assertEqual(capture.status_code, 200, capture.content)
        self.assertIn(response.status_code, (200, 302))
        schedule.refresh_from_db()
        self.assertEqual(schedule.scheduled_work_minutes, 480 if response.status_code == 302 else 420)
        self.assertEqual(AttendanceEvent.objects.filter(attendance_record__schedule=schedule).count(), 1)

    def test_hr_leave_processing_races_finalization(self):
        test_approved_routing.ApprovedRoutingTests.setUpTestData()
        fixture=test_approved_routing.ApprovedRoutingTests()
        fixture.setUp()
        day=fixture.day-timedelta(days=5)
        schedule=fixture.make_schedule(day)
        AttendancePolicy.objects.create(office=fixture.branch,policy_name="Race policy",effective_from=day,closing_after_end_minutes=15)
        request=fixture.approved_leave(day,day)
        results=concurrently(
            lambda: apply_schedule_processing(request,actor_user=fixture.hr,office=fixture.branch),
            lambda: mark_incomplete_sessions(now=fixture.at(day,23),start_date=day,end_date=day),
        )
        record=AttendanceRecord.objects.get(schedule=schedule)
        self.assertEqual(record.status,AttendanceRecord.Status.ON_LEAVE,results)
        self.assertEqual(record.leave_request_id,request.pk)
        self.assertEqual(mark_incomplete_sessions(now=fixture.at(day,23),start_date=day,end_date=day),0)

    def test_activation_races_locked_contract_generation(self):
        fixture=test_lifecycle.EmployeeLifecycleTests()
        fixture.setUp()
        admin=fixture.make_admin()
        employee=fixture.employee
        Employee.objects.filter(pk=employee.pk).update(automatic_schedule_enabled=True,automatic_schedule_shift=fixture.shift)
        deactivate_employee(employee.pk,actor_user=admin)
        def generate():
            with schedule_atomic():
                lock_employee_schedule_scope(employee.pk)
                return generate_contract_schedules(Employee.objects.get(pk=employee.pk),actor_user=admin)
        concurrently(lambda: activate_employee(employee.pk,actor_user=admin),generate)
        schedules=EmployeeSchedule.objects.filter(employee_assignment=fixture.assignment,status="scheduled")
        self.assertTrue(schedules.exists())
        self.assertFalse(schedules.values("work_date").annotate(n=Count("pk")).filter(n__gt=1).exists())
        self.assertEqual(Employee.objects.get(pk=employee.pk).employment_status,Employee.EmploymentStatus.ACTIVE)
