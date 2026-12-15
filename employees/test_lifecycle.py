from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from attendance.models import (
    AttendanceRecord,
    EmployeeDeactivationOperation,
    EmployeeSchedule,
    EmployeeScheduleDeactivation,
    Holiday,
    Shift,
)
from attendance.services.scheduling import build_schedule_snapshot
from employees.forms import EmployeeAssignmentForm
from employees.models import Employee, EmployeeAssignment, UserEmployeeLink
from employees.services.contract_scheduling import generate_contract_schedules
from employees.services.lifecycle import (
    activate_employee,
    deactivate_employee,
    effective_primary_assignments,
    save_employee_assignment,
)
from organization.models import Office, Position


class EmployeeLifecycleTests(TestCase):
    def setUp(self):
        today = timezone.localdate()
        self.today = today
        self.office = Office.objects.create(office_code="LIFE", office_name="Lifecycle Office")
        self.other_office = Office.objects.create(office_code="LIFE2", office_name="Transfer Office")
        self.position = Position.objects.create(
            office=self.office, position_code="OPS", position_title="Operations",
        )
        self.other_position = Position.objects.create(
            office=self.other_office, position_code="SUP", position_title="Support",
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
        self.employee = Employee.objects.create(
            employee_id="EMP-LIFE",
            full_name="Lifecycle Employee",
            employment_status=Employee.EmploymentStatus.ACTIVE,
            contract_start_date=today - timedelta(days=10),
            contract_end_date=today + timedelta(days=30),
        )
        self.assignment = EmployeeAssignment.objects.create(
            employee=self.employee,
            position=self.position,
            start_date=today - timedelta(days=10),
            is_primary=True,
        )

    def make_schedule(self, offset, status=EmployeeSchedule.Status.SCHEDULED):
        work_date = self.today + timedelta(days=offset)
        schedule = EmployeeSchedule(
            employee_assignment=self.assignment,
            shift=self.shift,
            work_date=work_date,
            status=status,
        )
        schedule.apply_snapshot(build_schedule_snapshot(self.shift, work_date))
        schedule.full_clean()
        schedule.save()
        return schedule

    def test_lock_primary_assignment_with_optional_department(self):
        from organization.models import Department

        department = Department.objects.create(
            office=self.office, department_name="Finance", department_code="FIN",
        )
        for value in (None, department):
            with self.subTest(department=value):
                Position.objects.filter(pk=self.position.pk).update(department=value)
                locked, = effective_primary_assignments(self.employee, self.today, lock=True)
                self.assertEqual(locked.pk, self.assignment.pk)
                self.assertEqual(locked.position.department, value)

    def make_admin(self):
        user = get_user_model().objects.create_superuser(
            username="lifecycle-admin",
            email="lifecycle-admin@example.test",
            password="test-password",
        )
        return user

    def test_explicit_deactivate_reactivate_restores_published_and_draft_without_publishing(self):
        published = self.make_schedule(3)
        draft = self.make_schedule(4, EmployeeSchedule.Status.PLANNED)
        admin = self.make_admin()
        self.client.force_login(admin)

        deactivate_url = reverse("employees:employee-deactivate", args=[self.employee.pk])
        activation_url = reverse("employees:employee-activate", args=[self.employee.pk])
        get_response = self.client.get(deactivate_url)
        self.assertEqual(get_response.status_code, 200)
        self.assertEqual(EmployeeSchedule.objects.get(pk=published.pk).status, EmployeeSchedule.Status.SCHEDULED)
        self.assertFalse(EmployeeDeactivationOperation.objects.exists())

        self.assertEqual(self.client.post(deactivate_url).status_code, 302)
        published.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(published.status, EmployeeSchedule.Status.CANCELLED)
        self.assertEqual(published.cancellation_reason, EmployeeSchedule.CancellationReason.EMPLOYEE_DEACTIVATION)
        self.assertEqual(draft.status, EmployeeSchedule.Status.CANCELLED)
        self.assertEqual(EmployeeScheduleDeactivation.objects.count(), 2)
        with self.assertRaises(ValidationError):
            deactivate_employee(self.employee.pk)

        activation_preview = self.client.get(activation_url)
        self.assertEqual(activation_preview.status_code, 200)
        self.assertEqual(Employee.objects.get(pk=self.employee.pk).employment_status, Employee.EmploymentStatus.INACTIVE)
        self.assertEqual(self.client.post(activation_url).status_code, 302)
        published.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(published.status, EmployeeSchedule.Status.SCHEDULED)
        self.assertEqual(draft.status, EmployeeSchedule.Status.PLANNED)
        self.assertEqual(published.cancellation_reason, "")
        self.assertFalse(AttendanceRecord.objects.filter(schedule__in=[published, draft]).exists())
        deactivate_employee(self.employee.pk)
        published.refresh_from_db()
        self.assertEqual(published.status, EmployeeSchedule.Status.CANCELLED)
        activate_employee(self.employee.pk)
        published.refresh_from_db()
        self.assertEqual(published.status, EmployeeSchedule.Status.SCHEDULED)
        self.assertEqual(EmployeeDeactivationOperation.objects.count(), 2)

    def test_active_future_transfer_closes_old_placement_and_cancels_post_transfer_schedule(self):
        old_schedule = self.make_schedule(2)
        admin = self.make_admin()
        self.client.force_login(admin)
        url = reverse("employees:assignment-create")
        data = {
            "employee": self.employee.pk,
            "office": self.other_office.pk,
            "department": "",
            "position": self.other_position.pk,
            "assignment_type": EmployeeAssignment.AssignmentType.PRIMARY,
            "start_date": (self.today + timedelta(days=1)).isoformat(),
            "end_date": "",
            "is_primary": "on",
            "assignment_reason": "Effective branch transfer",
            "primary_transition_confirmed": "on",
        }

        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.assignment.refresh_from_db()
        old_schedule.refresh_from_db()
        self.employee.refresh_from_db()
        new_assignment = EmployeeAssignment.objects.get(
            employee=self.employee, position=self.other_position,
        )
        self.assertEqual(self.assignment.end_date, self.today)
        self.assertEqual(new_assignment.start_date, self.today + timedelta(days=1))
        self.assertEqual(self.employee.employment_status, Employee.EmploymentStatus.ACTIVE)
        self.assertEqual(old_schedule.status, EmployeeSchedule.Status.CANCELLED)
        self.assertEqual(
            old_schedule.cancellation_reason,
            EmployeeSchedule.CancellationReason.ASSIGNMENT_TRANSITION,
        )

    def test_failed_schedule_reconciliation_rolls_back_deactivation_and_audit_operation(self):
        schedule = self.make_schedule(2)
        with patch(
            "employees.services.lifecycle._cancel_future_employee_schedules",
            side_effect=RuntimeError("forced lifecycle failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "forced lifecycle failure"):
                deactivate_employee(self.employee.pk)

        self.employee.refresh_from_db()
        schedule.refresh_from_db()
        self.assertEqual(self.employee.employment_status, Employee.EmploymentStatus.ACTIVE)
        self.assertEqual(schedule.status, EmployeeSchedule.Status.SCHEDULED)
        self.assertFalse(EmployeeDeactivationOperation.objects.exists())

    def test_manual_holiday_and_attendance_schedules_are_never_restored(self):
        manual = self.make_schedule(3)
        manual.status = EmployeeSchedule.Status.CANCELLED
        manual.save(update_fields=["status", "updated_at"])

        holiday = self.make_schedule(4)
        holiday_row = Holiday.objects.create(
            name="Protected holiday",
            start_date=holiday.work_date,
            end_date=holiday.work_date,
            holiday_type=Holiday.HolidayType.NATIONAL,
        )
        holiday.status = EmployeeSchedule.Status.CANCELLED
        holiday.cancelled_by_holiday = holiday_row
        holiday.cancellation_reason = EmployeeSchedule.CancellationReason.HOLIDAY
        holiday.save(update_fields=["status", "cancelled_by_holiday", "cancellation_reason", "updated_at"])

        worked = self.make_schedule(5)
        AttendanceRecord.objects.create(schedule=worked)

        _, result = deactivate_employee(self.employee.pk)
        self.assertEqual(result.cancelled_count, 0)
        self.assertEqual(result.skipped_count, 1)
        _, activation = activate_employee(self.employee.pk)
        self.assertEqual(activation.restored_count, 0)

        manual.refresh_from_db()
        holiday.refresh_from_db()
        worked.refresh_from_db()
        self.assertEqual(manual.cancellation_reason, EmployeeSchedule.CancellationReason.MANUAL)
        self.assertEqual(holiday.cancellation_reason, EmployeeSchedule.CancellationReason.HOLIDAY)
        self.assertEqual(worked.status, EmployeeSchedule.Status.SCHEDULED)
        self.assertFalse(EmployeeScheduleDeactivation.objects.filter(schedule__in=[manual, holiday, worked]).exists())

    def test_past_and_started_schedules_are_not_cancelled_or_revived(self):
        past = self.make_schedule(-1)
        started = self.make_schedule(5)
        started.scheduled_start_at = timezone.now() - timedelta(minutes=1)
        started.scheduled_break_start_at = timezone.now() + timedelta(hours=1)
        started.scheduled_break_end_at = timezone.now() + timedelta(hours=2)
        started.scheduled_end_at = timezone.now() + timedelta(hours=3)
        started.timing_override = True
        started.save(update_fields=[
            "scheduled_start_at", "scheduled_break_start_at", "scheduled_break_end_at",
            "scheduled_end_at", "timing_override", "updated_at",
        ])

        with patch("employees.services.lifecycle.timezone.now", return_value=timezone.now()):
            _, result = deactivate_employee(self.employee.pk)
        self.assertEqual(result.cancelled_count, 0)
        past.refresh_from_db()
        started.refresh_from_db()
        self.assertEqual(past.status, EmployeeSchedule.Status.SCHEDULED)
        self.assertEqual(started.status, EmployeeSchedule.Status.SCHEDULED)
        self.assertFalse(AttendanceRecord.objects.filter(schedule__in=[past, started]).exists())
        self.assertFalse(EmployeeScheduleDeactivation.objects.exists())

    def test_activation_requires_one_effective_assignment_and_rolls_back_status(self):
        future = EmployeeAssignment.objects.create(
            employee=self.employee,
            position=self.other_position,
            start_date=self.today + timedelta(days=5),
            is_primary=False,
        )
        self.employee.employment_status = Employee.EmploymentStatus.INACTIVE
        self.employee.save(update_fields=["employment_status", "updated_at"])
        self.assignment.end_date = self.today - timedelta(days=1)
        self.assignment.save(update_fields=["end_date", "updated_at"])

        with self.assertRaises(ValidationError):
            activate_employee(self.employee.pk)
        self.employee.refresh_from_db()
        self.assertEqual(self.employee.employment_status, Employee.EmploymentStatus.INACTIVE)
        self.assertTrue(EmployeeAssignment.objects.filter(pk=future.pk).exists())

    def test_inactive_employee_transfer_requires_visible_confirmation_and_keeps_accounts_inactive_or_active(self):
        admin = self.make_admin()
        linked_user = get_user_model().objects.create_user(
            username="linked-lifecycle-account",
            email="linked-lifecycle@example.test",
            password="test-password",
            is_active=True,
        )
        UserEmployeeLink.objects.create(user=linked_user, employee=self.employee)
        self.employee.employment_status = Employee.EmploymentStatus.INACTIVE
        self.employee.save(update_fields=["employment_status", "updated_at"])
        self.client.force_login(admin)
        url = reverse("employees:assignment-create")
        transfer_date = self.today + timedelta(days=1)
        data = {
            "employee": self.employee.pk,
            "office": self.other_office.pk,
            "department": "",
            "position": self.other_position.pk,
            "assignment_type": EmployeeAssignment.AssignmentType.PRIMARY,
            "start_date": transfer_date.isoformat(),
            "end_date": "",
            "is_primary": "on",
            "assignment_reason": "Branch transfer",
        }

        preview = self.client.post(url, data)
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, f"{transfer_date - timedelta(days=1)}")
        self.assertIn("primary_transition_confirmed", preview.context["form"].errors)
        self.assertEqual(self.employee.assignments.count(), 1)
        self.assertIsNone(self.assignment.end_date)

        saved = self.client.post(url, {**data, "primary_transition_confirmed": "on"})
        self.assertEqual(
            saved.status_code,
            302,
            saved.context["form"].errors if saved.context and "form" in saved.context else saved.content,
        )
        self.employee.refresh_from_db()
        linked_user.refresh_from_db()
        new_assignment = EmployeeAssignment.objects.get(
            employee=self.employee, position=self.other_position,
        )
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.end_date, transfer_date - timedelta(days=1))
        self.assertEqual(new_assignment.start_date, transfer_date)
        self.assertEqual(self.employee.employment_status, Employee.EmploymentStatus.INACTIVE)
        self.assertTrue(linked_user.is_active)
        self.assertFalse(EmployeeSchedule.objects.filter(employee_assignment=new_assignment).exists())

    @patch("django.utils.timezone.now", return_value=datetime(2026, 12, 11, 10, tzinfo=ZoneInfo("Asia/Dili")))
    def test_reactivation_restores_last_old_day_and_prepares_future_branch_contract_schedules(self, clock):
        admin = self.make_admin()
        self.today = date(2026, 12, 11)
        EmployeeAssignment.objects.filter(pk=self.assignment.pk).update(start_date=date(2026, 12, 1))
        self.assignment.refresh_from_db()
        Employee.objects.filter(pk=self.employee.pk).update(
            contract_start_date=date(2026, 12, 1), contract_end_date=date(2026, 12, 31),
        )
        self.employee.refresh_from_db()
        historical = self.make_schedule(-1)
        historical_record = AttendanceRecord.objects.create(schedule=historical, status=AttendanceRecord.Status.PRESENT)
        transfer_date = self.today + timedelta(days=4)
        old_last_day = self.make_schedule(3)
        old_after_transfer = self.make_schedule(4)
        approved_leave = self.make_schedule(0, EmployeeSchedule.Status.CANCELLED)
        approved_leave.cancellation_reason = EmployeeSchedule.CancellationReason.APPROVED_LEAVE
        approved_leave.save(update_fields=["cancellation_reason", "updated_at"])

        self.employee.automatic_schedule_enabled = True
        self.employee.automatic_schedule_shift = self.shift
        self.employee.save(update_fields=[
            "automatic_schedule_enabled", "automatic_schedule_shift", "updated_at",
        ])
        deactivate_employee(self.employee.pk, actor_user=admin)
        old_last_day.refresh_from_db()
        old_after_transfer.refresh_from_db()
        self.assertEqual(old_last_day.cancellation_reason, EmployeeSchedule.CancellationReason.EMPLOYEE_DEACTIVATION)
        self.assertEqual(old_after_transfer.cancellation_reason, EmployeeSchedule.CancellationReason.EMPLOYEE_DEACTIVATION)

        destination_shift = Shift.objects.create(
            office=self.other_office,
            shift_code="FUTURE",
            name="Future branch day",
            start_time=time(8),
            end_time=time(17),
            break_start_time=time(12),
            break_end_time=time(13),
        )
        self.employee.refresh_from_db()
        self.employee.automatic_schedule_shift = destination_shift
        self.employee.save(update_fields=["automatic_schedule_shift", "updated_at"])
        destination_assignment, _, _, _ = save_employee_assignment(
            EmployeeAssignment(
                employee=self.employee,
                position=self.other_position,
                assignment_type=EmployeeAssignment.AssignmentType.PRIMARY,
                start_date=transfer_date,
                is_primary=True,
                assigned_by=admin,
            ),
            transition_assignment_ids=[self.assignment.pk],
            actor_user=admin,
        )
        self.assertEqual(Employee.objects.get(pk=self.employee.pk).employment_status, Employee.EmploymentStatus.INACTIVE)
        self.assertFalse(EmployeeSchedule.objects.filter(employee_assignment=destination_assignment).exists())

        _, result = activate_employee(self.employee.pk, actor_user=admin)

        old_last_day.refresh_from_db()
        old_after_transfer.refresh_from_db()
        approved_leave.refresh_from_db()
        self.assertEqual(old_last_day.status, EmployeeSchedule.Status.SCHEDULED)
        self.assertEqual(old_after_transfer.status, EmployeeSchedule.Status.CANCELLED)
        self.assertEqual(approved_leave.status, EmployeeSchedule.Status.CANCELLED)
        self.assertEqual(approved_leave.cancellation_reason, EmployeeSchedule.CancellationReason.APPROVED_LEAVE)
        self.assertFalse(approved_leave.deactivation_records.exists())

        destination_schedule = EmployeeSchedule.objects.get(
            employee_assignment=destination_assignment,
            work_date=transfer_date,
            schedule_source=EmployeeSchedule.ScheduleSource.CONTRACT,
        )
        self.assertEqual(destination_schedule.shift, destination_shift)
        self.assertEqual(destination_schedule.status, EmployeeSchedule.Status.SCHEDULED)
        self.assertEqual(result.restored_count, 1)
        self.assertGreater(result.created_count, 0)
        self.assertGreater(result.retained_cancelled_count, 0)
        self.assertTrue(any("assignment" in reason.lower() for reason in result.retained_cancelled_reasons))
        self.assertEqual(
            [assignment.pk for assignment in effective_primary_assignments(self.employee, transfer_date)],
            [destination_assignment.pk],
        )
        for day, expected_assignment in (
            (11, self.assignment), (14, self.assignment), (15, destination_assignment), (16, destination_assignment),
        ):
            clock.return_value = datetime(2026, 12, day, 10, tzinfo=ZoneInfo("Asia/Dili"))
            with self.subTest(day=day):
                self.assertEqual(
                    [assignment.pk for assignment in effective_primary_assignments(self.employee)],
                    [expected_assignment.pk],
                )
        self.assertEqual(AttendanceRecord.objects.get(pk=historical_record.pk).schedule.shift.office_id, self.office.pk)

        repeated = generate_contract_schedules(
            self.employee,
            actor_user=admin,
            today=transfer_date,
            assignment=destination_assignment,
        )
        self.assertEqual(repeated.created_count, 0)
        self.assertEqual(
            EmployeeSchedule.objects.filter(
                employee_assignment=destination_assignment,
                work_date=transfer_date,
                schedule_source=EmployeeSchedule.ScheduleSource.CONTRACT,
            ).count(),
            1,
        )

    def test_deactivation_cycles_preserve_multiple_linked_account_states_and_permissions(self):
        permission = Permission.objects.get(
            content_type__app_label="employees",
            codename="view_employee",
        )
        accounts = []
        for username, is_active in (("lifecycle-account-a", True), ("lifecycle-account-b", False)):
            user = get_user_model().objects.create_user(
                username=username,
                email=f"{username}@example.test",
                password="test-password",
                is_active=is_active,
            )
            group = Group.objects.create(name=f"group-{username}")
            user.groups.add(group)
            user.user_permissions.add(permission)
            UserEmployeeLink.objects.create(user=user, employee=self.employee)
            accounts.append(user)
        before = {
            user.pk: (user.is_active, user.get_all_permissions())
            for user in accounts
        }

        deactivate_employee(self.employee.pk)
        activate_employee(self.employee.pk)

        for user in accounts:
            user.refresh_from_db()
            self.assertEqual((user.is_active, user.get_all_permissions()), before[user.pk])

    def test_admin_assignment_entry_point_requires_and_applies_confirmed_transfer(self):
        admin = self.make_admin()
        self.client.force_login(admin)
        url = reverse("admin:employees_employeeassignment_add")
        data = {
            "employee": self.employee.pk,
            "office": self.other_office.pk,
            "department": "",
            "position": self.other_position.pk,
            "assignment_type": EmployeeAssignment.AssignmentType.PRIMARY,
            "start_date": (self.today + timedelta(days=1)).isoformat(),
            "end_date": "",
            "is_primary": "on",
            "assignment_reason": "Admin branch transfer",
        }

        preview = self.client.post(url, data)
        self.assertEqual(preview.status_code, 200)
        self.assertIn("primary_transition_confirmed", preview.context["adminform"].form.errors)
        self.assertEqual(self.employee.assignments.count(), 1)

        saved = self.client.post(url, {**data, "primary_transition_confirmed": "on"})
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(
            EmployeeAssignment.objects.filter(employee=self.employee, position=self.other_position).count(),
            1,
        )

    def test_form_reports_overlap_as_confirmation_instead_of_saving(self):
        data = {
            "employee": self.employee.pk,
            "office": self.other_office.pk,
            "department": "",
            "position": self.other_position.pk,
            "assignment_type": EmployeeAssignment.AssignmentType.PRIMARY,
            "start_date": (self.today + timedelta(days=1)).isoformat(),
            "end_date": "",
            "is_primary": "on",
            "assignment_reason": "Transfer",
        }
        form = EmployeeAssignmentForm(data=data, user=self.make_admin())
        self.assertFalse(form.is_valid())
        self.assertIn("primary_transition_confirmed", form.errors)
        self.assertIn("Operations", form.primary_transition_preview)

    def test_assignment_get_prefills_current_placement_and_exposes_destination_fields(self):
        admin = self.make_admin()
        self.client.force_login(admin)
        response = self.client.get(
            f"{reverse('employees:assignment-create')}?employee={self.employee.pk}"
        )
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertEqual(str(form["office"].value()), str(self.office.pk))
        self.assertEqual(form["department"].value(), "")
        self.assertEqual(str(form["position"].value()), str(self.position.pk))
        self.assertContains(response, "Destination branch / office")
        self.assertContains(response, "placement_fields.js")

    def test_forged_branch_position_pair_is_rejected_without_writes(self):
        admin = self.make_admin()
        self.client.force_login(admin)
        data = {
            "employee": self.employee.pk,
            "office": self.office.pk,
            "department": "",
            "position": self.other_position.pk,
            "assignment_type": EmployeeAssignment.AssignmentType.PRIMARY,
            "start_date": (self.today + timedelta(days=1)).isoformat(),
            "end_date": "",
            "is_primary": "on",
            "assignment_reason": "Forged destination pair",
        }
        response = self.client.post(reverse("employees:assignment-create"), data)
        self.assertEqual(response.status_code, 200)
        self.assertIn("position", response.context["form"].errors)
        self.assertEqual(str(response.context["form"]["office"].value()), str(self.office.pk))
        self.assertEqual(str(response.context["form"]["position"].value()), str(self.other_position.pk))
        self.assertEqual(self.employee.assignments.count(), 1)

    def test_create_and_edit_endpoints_reject_missing_start_without_writes(self):
        admin = self.make_admin()
        self.client.force_login(admin)
        payload = {
            "employee": self.employee.pk,
            "office": self.office.pk,
            "department": "",
            "position": self.position.pk,
            "assignment_type": EmployeeAssignment.AssignmentType.PRIMARY,
            "start_date": "",
            "end_date": (self.today + timedelta(days=5)).isoformat(),
            "is_primary": "on",
            "assignment_reason": "Invalid incomplete input",
        }

        create = self.client.post(reverse("employees:assignment-create"), payload)
        self.assertEqual(create.status_code, 200)
        self.assertIn("start_date", create.context["form"].errors)
        self.assertEqual(self.employee.assignments.count(), 1)

        edit = self.client.post(
            reverse("employees:assignment-update", args=[self.assignment.pk]),
            payload,
        )
        self.assertEqual(edit.status_code, 200)
        self.assertIn("start_date", edit.context["form"].errors)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.start_date, self.today - timedelta(days=10))

    @patch("django.utils.timezone.now", return_value=datetime(2026, 12, 15, 9, tzinfo=ZoneInfo("Asia/Dili")))
    def test_edit_existing_future_assignment_reconciles_without_self_overlap(self, clock):
        self.enterContext(timezone.override(ZoneInfo("Asia/Dili")))
        self.today = timezone.localdate()
        Employee.objects.filter(pk=self.employee.pk).update(
            contract_start_date=date(2026, 12, 1), contract_end_date=date(2026, 12, 31),
        )
        self.employee.refresh_from_db()
        self.assignment.start_date = date(2026, 12, 1)
        self.assignment.save(update_fields=["start_date"])
        self.client.force_login(self.make_admin())
        start = date(2026, 12, 18)  # Friday, followed by two non-working days.
        self.assignment.end_date = start - timedelta(days=1)
        self.assignment.save(update_fields=["end_date"])
        destination = EmployeeAssignment.objects.create(
            employee=self.employee, position=self.other_position, start_date=start, is_primary=True,
        )
        shift = Shift.objects.create(
            office=self.other_office, shift_code="NIGHT", name="Destination night shift",
            start_time=time(22), end_time=time(7), break_start_time=time(2), break_end_time=time(3),
        )
        self.employee.automatic_schedule_enabled = True
        self.employee.automatic_schedule_shift = shift
        self.employee.save(update_fields=["automatic_schedule_enabled", "automatic_schedule_shift"])
        schedules = EmployeeSchedule.objects.filter(employee_assignment=destination)
        self.assertFalse(schedules.exists())
        url = reverse("employees:assignment-update", args=[destination.pk])
        data = {
            "employee": self.employee.pk, "office": self.other_office.pk, "department": "",
            "position": self.other_position.pk, "assignment_type": destination.assignment_type,
            "start_date": start.isoformat(), "end_date": "", "is_primary": "on",
            "assignment_reason": "Reconcile an existing transfer",
        }
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302, response.context and response.context["form"].errors)
        self.assertFalse(schedules.filter(work_date__in=[date(2026, 12, 19), date(2026, 12, 20)]).exists())
        first = schedules.get(work_date=start)
        self.assertEqual(first.shift_id, shift.pk)
        self.assertEqual(first.scheduled_work_minutes, 480)
        generated = set(schedules.values_list("pk", flat=True))
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302, response.context and response.context["form"].errors)
        self.assertEqual(set(schedules.values_list("pk", flat=True)), generated)
        self.assertEqual(effective_primary_assignments(self.employee, self.today), [self.assignment])
        self.assertEqual(effective_primary_assignments(self.employee, start), [destination])
