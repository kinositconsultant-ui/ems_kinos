from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from attendance.models import EmployeeDeactivationOperation, EmployeeSchedule, Holiday, Shift
from attendance.services.schedule_recovery import check_deactivation_schedule_recovery
from attendance.forms import EmployeeScheduleForm
from attendance.services.scheduling import build_schedule_snapshot
from employees.models import Employee, EmployeeAssignment
from employees.services.lifecycle import activate_employee, deactivate_employee, save_employee_assignment
from organization.models import Office, Position


class LegacyScheduleRecoveryTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.office = Office.objects.create(office_code="REC", office_name="Recovery Office")
        self.position = Position.objects.create(
            office=self.office, position_code="OPS", position_title="Operations",
        )
        self.employee = Employee.objects.create(
            employee_id="EMP-REC",
            full_name="Recovery Employee",
            employment_status=Employee.EmploymentStatus.ACTIVE,
            contract_start_date=self.today - timedelta(days=10),
            contract_end_date=self.today + timedelta(days=30),
        )
        self.assignment = EmployeeAssignment.objects.create(
            employee=self.employee,
            position=self.position,
            start_date=self.today - timedelta(days=10),
            is_primary=True,
        )
        self.shift = Shift.objects.create(
            office=self.office,
            shift_code="DAY",
            name="Day",
            start_time=time(8),
            end_time=time(17),
            break_start_time=time(12),
            break_end_time=time(13),
        )
        work_date = self.today + timedelta(days=3)
        self.schedule = EmployeeSchedule(
            employee_assignment=self.assignment,
            shift=self.shift,
            work_date=work_date,
            status=EmployeeSchedule.Status.SCHEDULED,
        )
        self.schedule.apply_snapshot(build_schedule_snapshot(self.shift, work_date))
        self.schedule.full_clean()
        self.schedule.save()
        self.admin = get_user_model().objects.create_superuser(
            username="schedule-recovery-admin",
            email="schedule-recovery@example.test",
            password="test-password",
        )
        self.client.force_login(self.admin)

    def mark_as_legacy_cancelled(self):
        EmployeeSchedule.objects.filter(pk=self.schedule.pk).update(
            status=EmployeeSchedule.Status.CANCELLED,
            cancellation_reason="",
        )
        self.schedule.refresh_from_db()

    def test_preview_is_read_only_and_operator_explicitly_selects_draft(self):
        self.mark_as_legacy_cancelled()
        url = reverse("attendance:schedule-recover-legacy", args=[self.schedule.pk])

        preview = self.client.get(url)
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "Recovery is never automatic")
        self.assertEqual(EmployeeSchedule.objects.get(pk=self.schedule.pk).status, EmployeeSchedule.Status.CANCELLED)

        response = self.client.post(url, {
            "target_status": EmployeeSchedule.Status.PLANNED,
            "reason": "HR verified the original draft approval trail.",
        })
        self.assertEqual(response.status_code, 302)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.status, EmployeeSchedule.Status.PLANNED)
        self.assertEqual(self.schedule.cancellation_reason, "")

    def test_reactivation_never_guesses_legacy_status(self):
        self.mark_as_legacy_cancelled()
        self.employee.employment_status = Employee.EmploymentStatus.INACTIVE
        self.employee.save(update_fields=["employment_status", "updated_at"])

        activate_employee(self.employee.pk)

        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.status, EmployeeSchedule.Status.CANCELLED)
        self.assertEqual(self.schedule.cancellation_reason, "")

    def test_known_cancellation_cause_is_blocked_from_legacy_recovery(self):
        self.schedule.status = EmployeeSchedule.Status.CANCELLED
        self.schedule.cancellation_reason = EmployeeSchedule.CancellationReason.MANUAL
        self.schedule.save(update_fields=["status", "cancellation_reason", "updated_at"])
        url = reverse("attendance:schedule-recover-legacy", args=[self.schedule.pk])

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "recorded cancellation cause protects this schedule")
        self.assertNotContains(response, 'name="target_status"')

    def test_schedule_edit_cannot_bypass_explicit_recovery(self):
        self.mark_as_legacy_cancelled()
        form = EmployeeScheduleForm(
            data={
                "office": self.office.pk,
                "employee_assignment": self.assignment.pk,
                "shift": self.shift.pk,
                "work_date": self.schedule.work_date.isoformat(),
                "status": EmployeeSchedule.Status.SCHEDULED,
                "notes": "",
            },
            instance=self.schedule,
            user=self.admin,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("status", form.errors)
        self.assertEqual(
            EmployeeSchedule.objects.get(pk=self.schedule.pk).status,
            EmployeeSchedule.Status.CANCELLED,
        )

    def test_deactivation_recovery_preserves_status_and_get_is_read_only(self):
        Holiday.objects.create(
            office=self.office,
            name="Temporary recovery blocker",
            start_date=self.schedule.work_date,
            end_date=self.schedule.work_date,
            holiday_type=Holiday.HolidayType.OFFICE,
        )
        deactivate_employee(self.employee.pk, actor_user=self.admin)
        operation = EmployeeDeactivationOperation.objects.get(employee=self.employee)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.status, EmployeeSchedule.Status.CANCELLED)
        self.assertEqual(
            operation.schedule_records.get(schedule=self.schedule).previous_status,
            EmployeeSchedule.Status.SCHEDULED,
        )

        activate_employee(self.employee.pk, actor_user=self.admin)
        event = operation.schedule_records.get(schedule=self.schedule)
        self.assertIsNone(event.restored_at)
        self.assertTrue(event.restoration_skipped_reason)

        Holiday.objects.filter(name="Temporary recovery blocker").update(is_active=False)
        url = reverse("attendance:schedule-recover-deactivation", args=[self.schedule.pk])
        preview = self.client.get(url)
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "previous status was")
        self.assertContains(preview, "Published")
        self.assertEqual(
            EmployeeSchedule.objects.get(pk=self.schedule.pk).status,
            EmployeeSchedule.Status.CANCELLED,
        )
        self.assertIsNone(event.__class__.objects.get(pk=event.pk).restored_at)

        response = self.client.post(url, {
            "reason": "HR reviewed the cancellation provenance and cleared blocker.",
        })
        self.assertEqual(response.status_code, 302)
        self.schedule.refresh_from_db()
        event.refresh_from_db()
        self.assertEqual(self.schedule.status, EmployeeSchedule.Status.SCHEDULED)
        self.assertEqual(self.schedule.cancellation_reason, "")
        self.assertIsNotNone(event.restored_at)
        self.assertEqual(event.restored_by, self.admin)

        repeat = self.client.post(url, {
            "reason": "Attempt to repeat the same recovery operation.",
        })
        self.assertEqual(repeat.status_code, 200)
        self.assertEqual(
            EmployeeSchedule.objects.get(pk=self.schedule.pk).status,
            EmployeeSchedule.Status.SCHEDULED,
        )

    def test_old_placement_schedule_is_not_recoverable_after_future_transfer_takes_effect(self):
        admin = self.admin
        transfer_date = self.today + timedelta(days=2)
        deactivate_employee(self.employee.pk, actor_user=admin)
        destination_office = Office.objects.create(
            office_code="REC2", office_name="Destination Recovery Office",
        )
        destination_position = Position.objects.create(
            office=destination_office,
            position_code="OPS2",
            position_title="Destination Operations",
        )
        save_employee_assignment(
            EmployeeAssignment(
                employee=self.employee,
                position=destination_position,
                assignment_type=EmployeeAssignment.AssignmentType.PRIMARY,
                start_date=transfer_date,
                is_primary=True,
                assigned_by=admin,
            ),
            transition_assignment_ids=[self.assignment.pk],
            actor_user=admin,
        )
        activate_employee(self.employee.pk, actor_user=admin)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.status, EmployeeSchedule.Status.CANCELLED)

        effective_at = timezone.make_aware(
            datetime.combine(transfer_date, time(8)),
            timezone.get_current_timezone(),
        )
        check = check_deactivation_schedule_recovery(self.schedule, now=effective_at)
        self.assertFalse(check.allowed)
        self.assertIn("effective assignment changed", check.reason)

    def test_explicit_deactivation_recovery_preserves_previous_draft_status(self):
        self.schedule.status = EmployeeSchedule.Status.PLANNED
        self.schedule.save(update_fields=["status", "updated_at"])
        Holiday.objects.create(
            office=self.office,
            name="Draft recovery blocker",
            start_date=self.schedule.work_date,
            end_date=self.schedule.work_date,
            holiday_type=Holiday.HolidayType.OFFICE,
        )
        deactivate_employee(self.employee.pk, actor_user=self.admin)
        activate_employee(self.employee.pk, actor_user=self.admin)
        Holiday.objects.filter(name="Draft recovery blocker").update(is_active=False)

        response = self.client.post(
            reverse("attendance:schedule-recover-deactivation", args=[self.schedule.pk]),
            {"reason": "HR verified the saved draft and cleared the temporary blocker."},
        )

        self.assertEqual(response.status_code, 302)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.status, EmployeeSchedule.Status.PLANNED)
