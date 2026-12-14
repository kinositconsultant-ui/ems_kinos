from datetime import time, timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.messages import SUCCESS, get_messages
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from audittrail.models import AuditLog
from employees.models import Employee, EmployeeAssignment, UserEmployeeLink
from organization.models import Office, Position

from .models import AttendanceRecord, EmployeeSchedule, Shift
from .services.scheduling import build_schedule_snapshot, sync_shift_general_schedule_changes
from .services.workflow import schedule_attendance_eligibility


class ShiftSaveEndpointTests(TestCase):
    def setUp(self):
        self.today = timezone.localdate()
        self.work_date = self.today + timedelta(days=2)
        self.headquarters = Office.objects.create(
            office_code="TEST-HQ",
            office_name="Test Headquarters",
            office_type=Office.OfficeType.HEADQUARTERS,
        )
        self.branch = Office.objects.create(
            office_code="TEST-BR",
            office_name="Test Branch",
            office_type=Office.OfficeType.BRANCH,
        )
        self.foreign_branch = Office.objects.create(
            office_code="TEST-FB",
            office_name="Foreign Test Branch",
            office_type=Office.OfficeType.BRANCH,
        )

        self.branch_hr_group = Group.objects.create(name="Staff HR")
        for codename in ("add_shift", "change_shift", "view_shift"):
            permission = Permission.objects.get(
                content_type__app_label="attendance",
                codename=codename,
            )
            self.branch_hr_group.permissions.add(permission)

        self.branch_hr_employee, self.branch_hr_assignment = self._make_assignment(
            "SHIFT-HR", self.branch, is_primary=True
        )
        self.branch_hr = get_user_model().objects.create_user(
            username="shift-test-branch-hr",
            password="test-password",
        )
        UserEmployeeLink.objects.create(user=self.branch_hr, employee=self.branch_hr_employee)
        self.branch_hr.groups.add(self.branch_hr_group)
        _, self.branch_worker_assignment = self._make_assignment("SHIFT-BW", self.branch)
        _, self.foreign_assignment = self._make_assignment("SHIFT-FW", self.foreign_branch)
        _, self.expired_assignment = self._make_assignment(
            "SHIFT-EXP", self.branch, end_date=self.today
        )
        _, self.inactive_assignment = self._make_assignment(
            "SHIFT-INACTIVE",
            self.branch,
            employment_status=Employee.EmploymentStatus.INACTIVE,
        )
        hq_employee, self.hq_assignment = self._make_assignment(
            "SHIFT-HQW", self.headquarters, is_primary=True,
        )
        self.hq_hr = get_user_model().objects.create_user(username="shift-test-hq-hr")
        UserEmployeeLink.objects.create(user=self.hq_hr, employee=hq_employee)
        self.hq_hr.groups.add(self.branch_hr_group)

        self.hq_admin = get_user_model().objects.create_superuser(
            username="shift-test-hq-admin",
            email="shift-test-hq-admin@example.test",
            password="test-password",
        )
        self.client.force_login(self.hq_admin)

    def _make_assignment(
        self,
        employee_id,
        office,
        *,
        is_primary=False,
        end_date=None,
        employment_status=Employee.EmploymentStatus.ACTIVE,
    ):
        employee = Employee.objects.create(
            employee_id=employee_id,
            full_name=employee_id,
            hire_date=self.today - timedelta(days=365),
            employment_status=employment_status,
        )
        position = Position.objects.create(
            office=office,
            position_code=f"POS-{employee_id}",
            position_title="Test position",
        )
        assignment = EmployeeAssignment.objects.create(
            employee=employee,
            position=position,
            start_date=self.today - timedelta(days=365),
            end_date=end_date,
            is_primary=is_primary,
        )
        return employee, assignment

    def _shift_data(self, office, shift_code, *, name=None, work_date=None):
        work_date = work_date or self.work_date
        return {
            "office": str(office.pk),
            "shift_code": shift_code,
            "name": name or shift_code,
            "start_time": "08:00",
            "break_start_time": "12:00",
            "break_end_time": "13:00",
            "end_time": "17:00",
            "grace_period_minutes": "5",
            "early_checkin_window_minutes": "30",
            "is_active": "on",
            "recurring_schedule_enabled": "on",
            "recurrence_start_date": work_date.isoformat(),
            "recurrence_end_date": work_date.isoformat(),
            "working_days": [str(work_date.weekday())],
            "target_assignment_mode": Shift.TargetAssignmentMode.ALL_ELIGIBLE,
            "action": "save",
        }

    def _create_shift(self, user, office, code):
        self.client.force_login(user)
        return self.client.post(
            reverse("attendance:shift-create"),
            self._shift_data(office, code),
        )

    def _assert_generated_for(self, shift, expected_assignment_ids):
        schedules = EmployeeSchedule.objects.filter(
            shift=shift,
            schedule_source=EmployeeSchedule.ScheduleSource.GENERATED,
        )
        self.assertSetEqual(
            set(schedules.values_list("employee_assignment_id", flat=True)),
            set(expected_assignment_ids),
        )
        self.assertEqual(schedules.count(), len(expected_assignment_ids))
        self.assertTrue(all(schedule.work_date == self.work_date for schedule in schedules))

    def test_headquarters_user_creates_in_scope_shift_and_schedules(self):
        response = self._create_shift(self.hq_hr, self.headquarters, "HQ-CREATE")

        self.assertRedirects(response, reverse("attendance:shift-list"))
        shift = Shift.objects.get(shift_code="HQ-CREATE", office=self.headquarters)
        self._assert_generated_for(shift, {self.hq_assignment.pk})
        messages = list(get_messages(response.wsgi_request))
        self.assertTrue(any(message.level == SUCCESS for message in messages))
        self.assertTrue(any("General Schedule generated" in str(message) for message in messages))

    def test_branch_user_creates_only_valid_assignments_in_its_office(self):
        response = self._create_shift(self.branch_hr, self.branch, "BR-CREATE")

        self.assertRedirects(response, reverse("attendance:shift-list"))
        shift = Shift.objects.get(shift_code="BR-CREATE", office=self.branch)
        messages = list(get_messages(response.wsgi_request))
        self.assertTrue(any(message.level == SUCCESS for message in messages))
        self.assertTrue(any("General Schedule generated" in str(message) for message in messages))
        self._assert_generated_for(
            shift,
            {self.branch_hr_assignment.pk, self.branch_worker_assignment.pk},
        )
        self.assertFalse(EmployeeSchedule.objects.filter(employee_assignment=self.foreign_assignment).exists())
        self.assertFalse(EmployeeSchedule.objects.filter(employee_assignment=self.expired_assignment).exists())
        self.assertFalse(EmployeeSchedule.objects.filter(employee_assignment=self.inactive_assignment).exists())

    def test_headquarters_user_edits_shift_and_generates_schedules(self):
        shift = Shift.objects.create(
            office=self.headquarters,
            shift_code="HQ-EDIT",
            name="Before",
            start_time=time(8),
            end_time=time(17),
            break_start_time=time(12),
            break_end_time=time(13),
        )
        self.client.force_login(self.hq_hr)
        response = self.client.post(
            reverse("attendance:shift-update", args=[shift.pk]),
            self._shift_data(self.headquarters, "HQ-EDIT", name="After"),
        )

        self.assertRedirects(response, reverse("attendance:shift-detail", args=[shift.pk]))
        shift.refresh_from_db()
        self.assertEqual(shift.name, "After")
        messages = list(get_messages(response.wsgi_request))
        self.assertTrue(any(message.level == SUCCESS for message in messages))
        self.assertTrue(any("General Schedule synced" in str(message) for message in messages))
        self._assert_generated_for(shift, {self.hq_assignment.pk})

    def test_branch_user_edits_shift_and_generates_only_branch_schedules(self):
        shift = Shift.objects.create(
            office=self.branch,
            shift_code="BR-EDIT",
            name="Before",
            start_time=time(8),
            end_time=time(17),
            break_start_time=time(12),
            break_end_time=time(13),
        )
        self.client.force_login(self.branch_hr)
        response = self.client.post(
            reverse("attendance:shift-update", args=[shift.pk]),
            self._shift_data(self.branch, "BR-EDIT", name="After"),
        )

        self.assertRedirects(response, reverse("attendance:shift-detail", args=[shift.pk]))
        shift.refresh_from_db()
        self.assertEqual(shift.name, "After")
        messages = list(get_messages(response.wsgi_request))
        self.assertTrue(any(message.level == SUCCESS for message in messages))
        self.assertTrue(any("General Schedule synced" in str(message) for message in messages))
        self._assert_generated_for(
            shift,
            {self.branch_hr_assignment.pk, self.branch_worker_assignment.pk},
        )
        self.assertFalse(EmployeeSchedule.objects.filter(employee_assignment=self.foreign_assignment).exists())

    def test_branch_user_cannot_create_or_edit_with_foreign_office(self):
        self.client.force_login(self.branch_hr)
        create_response = self.client.post(
            reverse("attendance:shift-create"),
            self._shift_data(self.foreign_branch, "FORGED-CREATE"),
        )
        shift = Shift.objects.create(
            office=self.branch,
            shift_code="FORGED-EDIT",
            name="Original",
            start_time=time(8),
            end_time=time(17),
            break_start_time=time(12),
            break_end_time=time(13),
        )
        edit_response = self.client.post(
            reverse("attendance:shift-update", args=[shift.pk]),
            self._shift_data(self.foreign_branch, "FORGED-EDIT", name="Forged"),
        )

        self.assertEqual(create_response.status_code, 200)
        self.assertEqual(edit_response.status_code, 200)
        self.assertFalse(Shift.objects.filter(shift_code="FORGED-CREATE").exists())
        shift.refresh_from_db()
        self.assertEqual(shift.office, self.branch)
        self.assertEqual(shift.name, "Original")

    def test_shift_previews_render_without_saving_or_reporting_success(self):
        shift = Shift.objects.create(
            office=self.branch, shift_code="PREVIEW-EDIT", name="Original",
            start_time=time(8), end_time=time(17),
            break_start_time=time(12), break_end_time=time(13),
        )
        self.client.force_login(self.branch_hr)
        for url, code in (
            (reverse("attendance:shift-create"), "PREVIEW-CREATE"),
            (reverse("attendance:shift-update", args=[shift.pk]), shift.shift_code),
        ):
            response = self.client.post(
                url, {**self._shift_data(self.branch, code, name="Proposed"), "action": "preview"},
            )
            self.assertContains(response, "Proposed")
            self.assertTrue(response.context["summary_rows"])
            self.assertFalse(any(message.level == SUCCESS for message in get_messages(response.wsgi_request)))
        shift.refresh_from_db()
        self.assertEqual(shift.name, "Original")
        self.assertFalse(Shift.objects.filter(shift_code="PREVIEW-CREATE").exists())
        self.assertFalse(EmployeeSchedule.objects.filter(shift=shift).exists())
        self.assertFalse(AuditLog.objects.filter(entity_type="Shift").exists())

    def test_branch_user_cannot_post_directly_to_foreign_shift(self):
        shift = Shift.objects.create(
            office=self.foreign_branch, shift_code="FOREIGN", name="Original",
            start_time=time(8), end_time=time(17),
            break_start_time=time(12), break_end_time=time(13),
        )
        self.client.force_login(self.branch_hr)
        response = self.client.post(
            reverse("attendance:shift-update", args=[shift.pk]),
            self._shift_data(self.branch, shift.shift_code, name="Forged"),
        )
        self.assertEqual(response.status_code, 404)
        shift.refresh_from_db()
        self.assertEqual(shift.name, "Original")
        self.assertEqual(shift.office, self.foreign_branch)

    def test_failed_create_rolls_back_shift_schedules_and_audit(self):
        def sync_then_fail(shift, actor_user=None):
            sync_shift_general_schedule_changes(shift, actor_user=actor_user)
            raise RuntimeError("forced schedule sync failure")

        data = self._shift_data(self.branch, "ROLLBACK-CREATE", name="Keep entered value")
        with self.assertLogs("attendance.views", level="ERROR"):
            with patch("attendance.views.sync_shift_general_schedule_changes", side_effect=sync_then_fail):
                response = self.client.post(reverse("attendance:shift-create"), data)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No changes were saved")
        self.assertContains(response, "Keep entered value")
        self.assertNotContains(response, "saved successfully")
        self.assertFalse(any(message.level == SUCCESS for message in get_messages(response.wsgi_request)))
        self.assertFalse(Shift.objects.filter(shift_code="ROLLBACK-CREATE").exists())
        self.assertFalse(EmployeeSchedule.objects.filter(schedule_source=EmployeeSchedule.ScheduleSource.GENERATED).exists())
        self.assertFalse(AuditLog.objects.filter(entity_type="Shift").exists())

    def test_failed_edit_rolls_back_shift_cancellations_and_new_schedules(self):
        shift = Shift.objects.create(
            office=self.branch,
            shift_code="ROLLBACK-EDIT",
            name="Original",
            start_time=time(8),
            end_time=time(17),
            break_start_time=time(12),
            break_end_time=time(13),
            recurring_schedule_enabled=True,
            recurrence_start_date=self.work_date,
            recurrence_end_date=self.work_date,
            working_days=[self.work_date.weekday()],
        )
        existing = EmployeeSchedule(
            employee_assignment=self.branch_worker_assignment,
            shift=shift,
            work_date=self.work_date,
            status=EmployeeSchedule.Status.SCHEDULED,
            schedule_source=EmployeeSchedule.ScheduleSource.GENERATED,
        )
        existing.apply_snapshot(build_schedule_snapshot(shift, self.work_date))
        existing.save()
        audit_count = AuditLog.objects.filter(entity_type="Shift").count()

        def sync_then_fail(updated_shift, actor_user=None):
            sync_shift_general_schedule_changes(updated_shift, actor_user=actor_user)
            raise RuntimeError("forced schedule sync failure")

        new_work_date = self.work_date + timedelta(days=7)
        self.client.force_login(self.branch_hr)
        with self.assertLogs("attendance.views", level="ERROR"):
            with patch("attendance.views.sync_shift_general_schedule_changes", side_effect=sync_then_fail):
                response = self.client.post(
                    reverse("attendance:shift-update", args=[shift.pk]),
                    self._shift_data(self.branch, "ROLLBACK-EDIT", name="Uncommitted", work_date=new_work_date),
                )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No changes were saved")
        self.assertContains(response, "Uncommitted")
        self.assertNotContains(response, "saved successfully")
        self.assertFalse(any(message.level == SUCCESS for message in get_messages(response.wsgi_request)))
        shift.refresh_from_db()
        existing.refresh_from_db()
        self.assertEqual(shift.name, "Original")
        self.assertEqual(shift.recurrence_start_date, self.work_date)
        self.assertEqual(existing.status, EmployeeSchedule.Status.SCHEDULED)
        self.assertEqual(
            list(EmployeeSchedule.objects.filter(shift=shift).values_list("work_date", flat=True)),
            [self.work_date],
        )
        self.assertEqual(AuditLog.objects.filter(entity_type="Shift").count(), audit_count)

    def make_timing_shift(self):
        return Shift.objects.create(
            office=self.headquarters, shift_code="TIMING", name="Timing", start_time=time(8, 30),
            end_time=time(17, 30), break_start_time=time(12), break_end_time=time(14),
        )

    def make_timing_schedule(self, shift, day, **overrides):
        data = {"shift": shift, "work_date": day, "employee_assignment": self.hq_assignment, **overrides}
        schedule = EmployeeSchedule(**data)
        schedule.take_snapshot()
        schedule.save()
        return schedule

    def timing_edit_data(self, shift):
        return {
            **self._shift_data(shift.office, shift.shift_code),
            "start_time": "08:30", "end_time": "17:30", "break_end_time": "13:00",
            "recurring_schedule_enabled": "", "effective_work_date": str(self.work_date),
        }

    def test_confirmed_effective_edit_updates_only_future_unprotected_schedules(self):
        shift = self.make_timing_shift()
        eligible = self.make_timing_schedule(shift, self.work_date)
        before = self.make_timing_schedule(shift, self.work_date - timedelta(days=1))
        overridden = self.make_timing_schedule(shift, self.work_date + timedelta(days=1))
        overridden.scheduled_break_end_at -= timedelta(minutes=15)
        overridden.save(update_fields=["scheduled_break_end_at"])
        protected = self.make_timing_schedule(shift, self.work_date + timedelta(days=2))
        AttendanceRecord.objects.create(schedule=protected)
        past = self.make_timing_schedule(shift, self.today - timedelta(days=1))
        url = reverse("attendance:shift-update", args=[shift.pk])
        data = self.timing_edit_data(shift)
        preview = self.client.post(url, {**data, "action": "preview"})
        self.assertContains(preview, "Work date precedes the effective date")
        self.assertContains(preview, "Individual timing override")
        self.assertContains(preview, "has already started")
        self.assertContains(preview, "processed decision exists")
        self.assertContains(preview, "Expected 480 min")
        eligible.refresh_from_db()
        self.assertEqual(eligible.scheduled_work_minutes, 420)
        response = self.client.post(url, {**data, "schedule_preview_token": preview.context["schedule_preview_token"]})
        self.assertRedirects(response, reverse("attendance:shift-detail", args=[shift.pk]))
        for schedule, minutes in ((eligible, 480), (before, 420), (overridden, 435), (protected, 420), (past, 420)):
            schedule.refresh_from_db()
            self.assertEqual(schedule.scheduled_work_minutes, minutes)
        shift.refresh_from_db()
        new = self.make_timing_schedule(shift, self.work_date + timedelta(days=3))
        self.assertEqual(new.scheduled_work_minutes, 480)
        self.assertTrue(AuditLog.objects.filter(entity_type="EmployeeSchedule", object_id=str(eligible.pk)).exists())

    def test_confirmation_rechecks_evidence_and_direct_master_writes_fail(self):
        shift = self.make_timing_shift()
        schedule = self.make_timing_schedule(shift, self.work_date)
        shift.break_end_time = time(13)
        with self.assertRaises(ValidationError):
            shift.save()
        with self.assertRaises(ValidationError):
            Shift.objects.filter(pk=shift.pk).update(break_end_time=time(13))
        data = self.timing_edit_data(shift)
        url = reverse("attendance:shift-update", args=[shift.pk])
        preview = self.client.post(url, {**data, "action": "preview"})
        AttendanceRecord.objects.create(schedule=schedule)
        confirmation = self.client.post(url, {**data, "schedule_preview_token": preview.context["schedule_preview_token"]})
        self.assertContains(confirmation, "processed decision exists")
        schedule.refresh_from_db()
        shift.refresh_from_db()
        self.assertEqual(schedule.scheduled_work_minutes, 420)
        self.assertEqual(shift.break_end_time, time(14))

    def test_overnight_plan_checks_proposed_start_and_report_exports(self):
        shift = self.make_timing_shift()
        schedule = self.make_timing_schedule(shift, self.work_date)
        url = reverse("attendance:shift-update", args=[shift.pk])
        data = {**self.timing_edit_data(shift), "start_time": "22:30", "end_time": "07:15",
                "break_start_time": "01:00", "break_end_time": "01:50"}
        preview = self.client.post(url, {**data, "action": "preview"})
        self.assertContains(preview, "Expected 475 min")
        self.assertEqual(self.client.post(url, {**data, "schedule_preview_token": preview.context["schedule_preview_token"]}).status_code, 302)
        schedule.refresh_from_db()
        self.assertEqual(schedule.scheduled_work_minutes, 475)
        self.assertEqual(timezone.localdate(schedule.scheduled_break_start_at), self.work_date + timedelta(days=1))
        AttendanceRecord.objects.create(schedule=schedule)
        report_url = reverse("attendance:report-daily")
        filters = {"start_date": self.work_date, "end_date": self.work_date}

        def assert_expected(expected, label):
            report = self.client.get(report_url, filters)
            column = report.context["headers"].index("Expected Hours")
            self.assertEqual(report.context["rows"][0][column], label)
            self.assertContains(self.client.get(report_url, {**filters, "export": "csv"}), label)
            workbook = load_workbook(BytesIO(self.client.get(report_url, {**filters, "export": "xlsx"}).content), read_only=True)
            try:
                data_row = next(row for row in workbook.active.values if row and self.hq_assignment.employee.employee_id in row)
                self.assertEqual(data_row[column], timedelta(minutes=expected) if expected is not None else label)
            finally:
                workbook.close()

        assert_expected(475, "7:55")
        EmployeeSchedule.objects.filter(pk=schedule.pk).update(scheduled_break_start_at=None)
        assert_expected(None, "Unavailable")
        EmployeeSchedule.objects.filter(pk=schedule.pk).update(scheduled_break_start_at=schedule.scheduled_end_at)
        assert_expected(None, "Unavailable")

    def test_preview_excludes_overlaps_and_already_passed_proposed_start(self):
        shift = self.make_timing_shift()
        existing = self.make_timing_schedule(shift, self.work_date)
        other = Shift.objects.create(
            office=self.headquarters, shift_code="LATER", name="Later", start_time=time(18),
            end_time=time(22), break_start_time=time(19), break_end_time=time(19, 30),
        )
        self.make_timing_schedule(other, self.work_date)
        url = reverse("attendance:shift-update", args=[shift.pk])
        data = self.timing_edit_data(shift)
        overlap = self.client.post(url, {**data, "end_time": "19:00", "action": "preview"})
        self.assertContains(overlap, "Proposed interval overlaps another saved schedule.")
        with patch("attendance.views.timezone.now", return_value=existing.scheduled_start_at - timedelta(minutes=10)):
            early = self.client.post(url, {**data, "start_time": "08:00", "action": "preview"})
        self.assertContains(early, "Proposed start has already passed.")

    def test_admin_shift_writes_redirect_to_the_reviewed_workflow(self):
        shift = self.make_timing_shift()
        self.make_timing_schedule(shift, self.work_date)
        admin_url = reverse("admin:attendance_shift_change", args=[shift.pk])
        edit_url = reverse("attendance:shift-update", args=[shift.pk])
        self.assertRedirects(self.client.get(admin_url), edit_url, fetch_redirect_response=False)
        self.assertRedirects(self.client.post(admin_url, self.timing_edit_data(shift)), edit_url, fetch_redirect_response=False)
        shift.refresh_from_db()
        self.assertEqual(shift.break_end_time, time(14))

    def test_deactivation_rolls_back_and_protects_started_schedule(self):
        shift = self.make_timing_shift()
        future = self.make_timing_schedule(shift, self.work_date, schedule_source=EmployeeSchedule.ScheduleSource.GENERATED)
        started = self.make_timing_schedule(shift, self.today, schedule_source=EmployeeSchedule.ScheduleSource.GENERATED)
        url = reverse("attendance:shift-deactivate", args=[shift.pk])
        with patch("attendance.views.timezone.now", return_value=started.scheduled_start_at + timedelta(minutes=1)):
            preview = self.client.get(url)
            self.assertContains(preview, "Schedule has already started")
            token = preview.context["schedule_preview_token"]

            def sync_then_fail(updated_shift, actor_user=None):
                sync_shift_general_schedule_changes(updated_shift, actor_user=actor_user)
                raise RuntimeError("forced deactivation sync failure")

            with self.assertLogs("attendance.views", level="ERROR"), patch(
                "attendance.views.sync_shift_general_schedule_changes", side_effect=sync_then_fail,
            ):
                self.client.post(url, {"schedule_preview_token": token})
            shift.refresh_from_db()
            future.refresh_from_db()
            self.assertTrue(shift.is_active)
            self.assertEqual(future.status, EmployeeSchedule.Status.SCHEDULED)
            self.assertFalse(AuditLog.objects.filter(entity_type="Shift", object_id=str(shift.pk)).exists())
            self.assertEqual(self.client.post(url, {"schedule_preview_token": token}).status_code, 302)
        future.refresh_from_db()
        started.refresh_from_db()
        self.assertEqual(future.status, EmployeeSchedule.Status.CANCELLED)
        self.assertEqual(started.status, EmployeeSchedule.Status.SCHEDULED)
        self.assertTrue(EmployeeSchedule.objects.filter(schedule_attendance_eligibility(), pk=started.pk).exists())
