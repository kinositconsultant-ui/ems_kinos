from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta
from io import BytesIO, StringIO
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from openpyxl import load_workbook

from attendance.models import AttendanceEvent, AttendancePolicy, AttendanceRecord, FaceVerificationLog, Shift
from attendance.services.scheduling import AmbiguousAttendancePolicy, policy_for
from attendance.services.workflow import (
    CHECK_IN, CHECK_OUT, EventRejected, attendance_policy_for_schedule, decide_next_event,
    attendance_closing_at, mark_incomplete_sessions, schedule_candidates,
)
from attendance.test_work_schedules import ScheduleFixture, WORK_DATE, at
from employee_requests.models import EmployeeRequest
from employees.models import UserEmployeeLink


class AttendanceClosingTests(ScheduleFixture, TestCase):
    def setUp(self):
        self.make_base()
        self.policy = AttendancePolicy.objects.create(
            office=self.office, policy_name="Office closing", effective_from=WORK_DATE,
            closing_mode=AttendancePolicy.ClosingMode.END_OF_DAY,
        )
        self.schedule = self.make_schedule()

    def test_midnight_and_overnight_use_local_end_date(self):
        night = self.make_schedule(self.night)
        tomorrow = WORK_DATE + timedelta(days=1)
        for schedule, day in ((self.schedule, tomorrow), (night, tomorrow + timedelta(days=1))):
            midnight = at(day, 0)
            last_second = midnight - timedelta(seconds=1)
            self.assertEqual(decide_next_event(schedule, None, last_second, self.policy), CHECK_IN)
            self.assertEqual(mark_incomplete_sessions(now=last_second), 0)
            self.assertEqual(mark_incomplete_sessions(now=midnight - timedelta(microseconds=1)), 0)
            with self.assertRaises(EventRejected):
                decide_next_event(schedule, None, midnight, self.policy)
            self.assertEqual(mark_incomplete_sessions(now=midnight, dry_run=True), 1)
            self.assertFalse(AttendanceRecord.objects.filter(schedule=schedule).exists())
            self.assertEqual(mark_incomplete_sessions(now=midnight), 1)
            self.assertEqual(mark_incomplete_sessions(now=midnight), 0)
            self.assertEqual(schedule.attendance_record.status, AttendanceRecord.Status.ABSENT)
            self.assertEqual(schedule.work_date, WORK_DATE)

    def test_timezone_and_different_end_times(self):
        self.office.timezone = "America/New_York"
        self.office.save(update_fields=["timezone"])
        office_tz = ZoneInfo(self.office.timezone)
        for hour in (14, 17, 22):
            end = at(WORK_DATE, hour).replace(tzinfo=office_tz)
            closes = attendance_closing_at(end, self.office, self.policy).astimezone(office_tz)
            self.assertEqual((closes.date(), closes.time()), (WORK_DATE + timedelta(days=1), time.min))
        self.policy.closing_after_end_minutes = 60
        spring_forward = datetime(2026, 3, 8, 1, 30, tzinfo=office_tz)
        closes = attendance_closing_at(spring_forward, self.office, self.policy).astimezone(office_tz)
        self.assertEqual(closes.time(), time(3, 30))

    def test_checkout_uses_the_same_exclusive_boundary(self):
        start = self.schedule.scheduled_start_at
        record = AttendanceRecord.objects.create(schedule=self.schedule, first_check_in_at=start)
        AttendanceEvent.objects.create(attendance_record=record, event_type=CHECK_IN, source="system", occurred_at=start)
        for minutes, deadline in (
            (None, at(WORK_DATE + timedelta(days=1), 0)),
            (37, self.schedule.scheduled_end_at + timedelta(minutes=37)),
        ):
            with self.subTest(minutes=minutes):
                self.policy.closing_after_end_minutes = minutes
                self.assertEqual(
                    decide_next_event(self.schedule, record, deadline - timedelta(microseconds=1), self.policy, requested_action=CHECK_OUT),
                    CHECK_OUT,
                )
                with self.assertRaises(EventRejected):
                    decide_next_event(self.schedule, record, deadline, self.policy, requested_action=CHECK_OUT)

    def test_policy_scope_work_date_and_linked_policy(self):
        global_policy = AttendancePolicy.objects.create(policy_name="Default", effective_from=WORK_DATE, closing_after_end_minutes=120)
        self.policy.effective_until = WORK_DATE
        self.policy.save(update_fields=["effective_until"])
        later = self.make_schedule(work_date=WORK_DATE + timedelta(days=1))
        self.assertEqual(attendance_policy_for_schedule(self.schedule), self.policy)
        self.assertEqual(attendance_policy_for_schedule(later), global_policy)
        record = AttendanceRecord.objects.create(schedule=self.schedule, attendance_policy=global_policy)
        self.assertEqual(attendance_policy_for_schedule(self.schedule, record), global_policy)
        self.assertEqual(mark_incomplete_sessions(now=at(WORK_DATE, 19, 30) - timedelta(microseconds=1)), 0)
        self.assertEqual(mark_incomplete_sessions(now=at(WORK_DATE, 19, 30)), 1)

    def test_preview_uses_policy_and_preserves_scope(self):
        user = get_user_model().objects.create_superuser(username="closing-preview")
        self.client.force_login(user)
        url = reverse("attendance:schedule-preview")
        fields = dict(office=self.office.pk, employee_assignment=self.assignment.pk,
                      shift=self.morning.pk, work_date=WORK_DATE)
        preview = self.client.get(url, fields).json()["preview"]
        self.assertIn(f"{WORK_DATE + timedelta(days=1)} 00:00:00", preview["attendance_closes_at"])
        self.assertContains(self.client.get(reverse("attendance:policy-list")), "Midnight after the scheduled end date")
        self.assertFalse(self.client.get(url, {**fields, "office": self.other_office.pk}).json()["ok"])
        device = SimpleNamespace(office=self.other_office)
        self.assertEqual(schedule_candidates(self.employee, device, at(WORK_DATE, 9)), ([], []))

    def test_policy_create_edit_and_legacy_conversion_in_ui(self):
        user = get_user_model().objects.create_superuser(username="closing-policy-admin")
        self.client.force_login(user)
        data = {
            "policy_name": "Morning closing", "effective_from": WORK_DATE, "office": self.office.pk,
            "shift": self.morning.pk, "closing_after_end_minutes": 35, "require_liveness": "on", "is_active": "on",
            "max_failed_attempts": 5, "failed_attempt_lockout_minutes": 15,
        }
        create = reverse("attendance:policy-create")
        form = self.client.get(create)
        self.assertContains(form, "Minutes after scheduled end")
        self.assertNotContains(form, 'name="closing_mode"')
        self.assertNotContains(form, 'name="absent_after_minutes"')
        self.assertContains(form, f'value="{self.morning.pk}" data-office="{self.office.pk}"')
        self.assertEqual(self.client.post(create, data).status_code, 302)
        policy = AttendancePolicy.objects.get(policy_name="Morning closing")
        self.assertEqual(policy.shift, self.morning)
        self.assertEqual(policy.closing_after_end_minutes, 35)
        self.assertContains(self.client.post(create, data), "same scope")
        self.assertContains(self.client.post(create, {**data, "office": self.other_office.pk}), "selected office")
        record = AttendanceRecord.objects.create(schedule=self.schedule, attendance_policy=policy)
        update = reverse("attendance:policy-update", args=[policy.pk])
        self.assertEqual(self.client.post(update, {**data, "closing_after_end_minutes": 50}).status_code, 302)
        policy = attendance_policy_for_schedule(self.schedule, AttendanceRecord.objects.get(pk=record.pk))
        self.assertEqual(policy.closing_after_end_minutes, 50)
        self.assertEqual(attendance_policy_for_schedule(self.schedule), policy)
        legacy_update = reverse("attendance:policy-update", args=[self.policy.pk])
        self.assertContains(self.client.get(legacy_update), "currently closes at local midnight")
        missing_minutes = self.client.post(legacy_update, {**data, "shift": "", "closing_after_end_minutes": ""})
        self.assertEqual(missing_minutes.context["form"].errors.as_data()["closing_after_end_minutes"][0].code, "required")
        self.policy.refresh_from_db()
        self.assertIsNone(self.policy.closing_after_end_minutes)
        self.assertEqual(self.client.post(legacy_update, {**data, "shift": "", "closing_after_end_minutes": 0}).status_code, 302)
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.closing_after_end_minutes, 0)
        self.assertEqual(attendance_closing_at(self.schedule.scheduled_end_at, self.office, self.policy),
                         self.schedule.scheduled_end_at)

    def test_branch_policy_form_rejects_foreign_shifts_and_institution_scope(self):
        hr = get_user_model().objects.create_user(username="policy-branch-hr")
        UserEmployeeLink.objects.create(user=hr, employee=self.employee)
        hr.groups.add(Group.objects.create(name="Staff HR"))
        hr.user_permissions.add(Permission.objects.get(codename="add_attendancepolicy"))
        self.client.force_login(hr)
        foreign_shift = Shift.objects.create(
            office=self.other_office, shift_code="FOREIGN", name="Foreign shift", start_time=time(8), end_time=time(17),
        )
        url = reverse("attendance:policy-create")
        data = {
            "policy_name": "Branch closing", "effective_from": WORK_DATE, "office": self.office.pk,
            "shift": foreign_shift.pk, "closing_after_end_minutes": 45, "require_liveness": "on", "is_active": "on",
            "max_failed_attempts": 5, "failed_attempt_lockout_minutes": 15,
        }
        self.assertNotContains(self.client.get(url), "Foreign shift")
        self.assertIn("shift", self.client.post(url, data).context["form"].errors)
        self.assertIn("office", self.client.post(url, {**data, "office": "", "shift": self.morning.pk}).context["form"].errors)
        self.assertEqual(self.client.post(url, {**data, "shift": self.morning.pk}).status_code, 302)

    def test_shift_precedence_and_exact_boundaries(self):
        night = self.make_schedule(self.night)
        other_shift = Shift.objects.create(
            office=self.other_office, shift_code="OTHER", name="Other", start_time=time(8), end_time=time(17),
        )

        def make_policy(name, minutes, **scope):
            return AttendancePolicy.objects.create(
                policy_name=name, closing_after_end_minutes=minutes, effective_from=WORK_DATE, **scope,
            )

        morning = make_policy("Morning", 30, office=self.office, shift=self.morning)
        night_policy = make_policy("Night", 75, office=self.office, shift=self.night)
        other = make_policy("Other office", 0, office=self.other_office)
        institution_night = make_policy("Institution night", 45, shift=self.night)
        institution = make_policy("Institution", 90)
        self.assertEqual(policy_for(self.other_office, WORK_DATE, shift=other_shift), other)
        for schedule, policy, minutes in ((self.schedule, morning, 30), (night, night_policy, 75)):
            self.assertEqual(attendance_policy_for_schedule(schedule), policy)
            deadline = schedule.scheduled_end_at + timedelta(minutes=minutes)
            self.assertEqual(attendance_closing_at(schedule.scheduled_end_at, self.office, policy), deadline)
            self.assertEqual(decide_next_event(schedule, None, deadline - timedelta(microseconds=1), policy), CHECK_IN)
            with self.assertRaises(EventRejected):
                decide_next_event(schedule, None, deadline, policy)
            self.assertEqual(mark_incomplete_sessions(now=deadline - timedelta(microseconds=1)), 0)
            self.assertEqual(mark_incomplete_sessions(now=deadline), 1)
            self.assertEqual(mark_incomplete_sessions(now=deadline), 0)
        night_policy.is_active = False
        night_policy.save(update_fields=["is_active"])
        self.assertEqual(policy_for(self.office, WORK_DATE, shift=self.night), self.policy)
        self.policy.is_active = False
        self.policy.save(update_fields=["is_active"])
        self.assertEqual(policy_for(self.office, WORK_DATE, shift=self.night), institution_night)
        other.is_active = False
        other.save(update_fields=["is_active"])
        self.assertEqual(policy_for(self.other_office, WORK_DATE, shift=other_shift), institution)

    def test_ambiguous_stored_configuration_refuses_to_choose(self):
        clash = AttendancePolicy(
            office=self.office, policy_name="Duplicate", effective_from=WORK_DATE, closing_after_end_minutes=25,
        )
        with self.assertRaises(ValidationError):
            clash.save()
        clash.pk = None
        AttendancePolicy.objects.bulk_create([clash])
        with self.assertRaises(AmbiguousAttendancePolicy):
            attendance_policy_for_schedule(self.schedule)
        with self.assertLogs("attendance.services.workflow", "WARNING"):
            self.assertEqual(mark_incomplete_sessions(now=at(WORK_DATE + timedelta(days=1), 1)), 0)
        self.assertFalse(AttendanceRecord.objects.exists())

    def test_multi_day_window_and_finalized_absence_after_edit(self):
        self.policy.closing_after_end_minutes = 3 * 24 * 60
        self.policy.save()
        device = SimpleNamespace(office=self.office)
        deadline = self.schedule.scheduled_end_at + timedelta(days=3)
        self.assertEqual(schedule_candidates(self.employee, device, deadline - timedelta(seconds=1))[0],
                         [(self.schedule, None)])
        self.assertEqual(mark_incomplete_sessions(now=deadline), 1)
        self.policy.closing_after_end_minutes += 60
        self.policy.save()
        record = AttendanceRecord.objects.get(schedule=self.schedule)
        with self.assertRaises(EventRejected):
            decide_next_event(self.schedule, record, deadline, self.policy)
        self.assertEqual(mark_incomplete_sessions(now=deadline + timedelta(hours=1)), 0)

    def test_evidence_and_failed_face(self):
        reviewer = get_user_model().objects.create_user(username="closing-reviewer")
        for offset, evidence in enumerate(("review", "checkout", "punch", "correction", "request", "failed_face")):
            day = WORK_DATE + timedelta(days=offset + 1)
            schedule = self.make_schedule(work_date=day)
            start, end = schedule.scheduled_start_at, schedule.scheduled_end_at
            if evidence == "failed_face":
                FaceVerificationLog.objects.create(schedule=schedule, attempted_employee=self.employee,
                    occurred_at=start, event_type="check_in", match_result="not_matched")
                continue
            record = AttendanceRecord.objects.create(schedule=schedule, status="pending_review")
            if evidence == "review":
                record.first_check_in_at = start
                record.review_status, record.reviewed_by, record.reviewed_at = "approved", reviewer, end
                record.save()
            elif evidence == "checkout":
                record.last_check_out_at = end
                record.save()
            elif evidence == "request":
                EmployeeRequest.objects.create(request_number="CLOSING-CORRECTION", request_type="attendance_correction",
                    employee_assignment=self.assignment, attendance_record=record, start_date=day, end_date=day,
                    submitted_by=reviewer, status="approved", schedule_processed_at=end)
            if evidence in {"review", "punch", "correction"}:
                kind, source = ("correction", "approved_correction") if evidence == "correction" else ("check_in", "system")
                AttendanceEvent.objects.create(attendance_record=record, event_type=kind, source=source, occurred_at=start)

        now = at(WORK_DATE + timedelta(days=7), 0)
        self.assertEqual(mark_incomplete_sessions(now=now, dry_run=True), 4)
        self.assertEqual(mark_incomplete_sessions(now=now), 4)
        self.assertEqual(mark_incomplete_sessions(now=now), 0)
        records = AttendanceRecord.objects.order_by("schedule__work_date")
        self.assertEqual(list(records.values_list("status", flat=True)), [
            "absent", "pending_review", "incomplete", "incomplete", "pending_review", "pending_review", "absent",
        ])
        self.assertEqual(records.get(reviewed_by=reviewer).review_status, "approved")
        self.assertEqual(AttendanceEvent.objects.count(), 3)
        self.assertEqual(FaceVerificationLog.objects.count(), 1)
        self.assertFalse(records.filter(total_work_minutes__gt=0).exists())

    def test_missing_policy_is_logged_and_conflicting_checkout_is_flagged(self):
        checkout = AttendanceRecord.objects.create(
            schedule=self.schedule, last_check_out_at=self.schedule.scheduled_end_at,
        )
        missing = self.make_schedule(work_date=WORK_DATE - timedelta(days=1))
        with self.assertLogs("attendance.services.workflow", "WARNING") as diagnostics:
            self.assertEqual(mark_incomplete_sessions(now=at(WORK_DATE + timedelta(days=1), 1)), 1)
        output = "\n".join(diagnostics.output)
        self.assertIn(f"schedule {missing.pk}", output)
        self.assertIn("configure an applicable attendance closing policy", output)
        self.assertFalse(AttendanceRecord.objects.filter(schedule=missing).exists())
        checkout.refresh_from_db()
        self.assertEqual(checkout.status, AttendanceRecord.Status.INCOMPLETE)
        self.assertIn("without a recorded Check In", checkout.remarks)
        self.assertEqual(checkout.last_check_out_at, self.schedule.scheduled_end_at)

    def test_finalized_dashboard_drilldowns_and_report_exports_agree(self):
        admin = get_user_model().objects.create_superuser(username="closing-dashboard-admin")
        employee = get_user_model().objects.create_user(username="closing-dashboard-employee")
        employee.groups.add(Group.objects.create(name="Employess"))
        UserEmployeeLink.objects.create(user=employee, employee=self.employee)
        work_date = WORK_DATE + timedelta(days=1)
        overnight = self.make_schedule(shift=self.night, work_date=work_date)
        incomplete = AttendanceRecord.objects.create(
            schedule=overnight, first_check_in_at=overnight.scheduled_start_at,
        )
        AttendanceEvent.objects.create(
            attendance_record=incomplete, event_type=CHECK_IN, source="system",
            occurred_at=overnight.scheduled_start_at,
        )
        self.client.force_login(admin)
        params = {"period": "monthly", "month": WORK_DATE.month, "year": WORK_DATE.year}
        before = self.client.get(reverse("dashboard"), params)
        self.assertEqual(before.status_code, 200)
        self.assertFalse(AttendanceRecord.objects.filter(schedule=self.schedule).exists())
        self.assertEqual(mark_incomplete_sessions(now=at(work_date + timedelta(days=2), 1)), 2)
        dashboard = self.client.get(reverse("dashboard"), params)
        cards = {card["title"]: card for card in dashboard.context["kpi_cards"]}
        for label in ("Absent", "Incomplete", "Present"):
            card = cards[label]
            self.assertEqual(card["value"], 1)
            report = self.client.get(card["url"])
            self.assertEqual(report.status_code, 200)
            self.assertEqual(report.context["result_count"], 1)
            self.assertEqual(report.context["rows"][0][0], WORK_DATE if label == "Absent" else work_date)
            export = self.client.get(reverse("attendance:report-daily") + report.context["csv_export_url"])
            self.assertContains(export, self.employee.employee_id)
            spreadsheet = self.client.get(reverse("attendance:report-daily") + report.context["xlsx_export_url"])
            with BytesIO(spreadsheet.content) as buffer:
                workbook = load_workbook(buffer, read_only=True)
                try:
                    rows = list(workbook.active.values)
                finally:
                    workbook.close()
            self.assertEqual(sum(self.employee.employee_id in row for row in rows), 1)
            if label == "Present":
                form = report.context["report_form"]
                self.assertEqual(form["status"].value(), "checked_in")
                self.assertContains(export, "Status: Checked in")
                resubmitted = self.client.get(reverse("attendance:report-daily"), {
                    "start_date": WORK_DATE, "end_date": work_date, "status": "checked_in",
                })
                self.assertEqual(resubmitted.context["result_count"], 1)
        self.client.force_login(employee)
        with patch("core.views.timezone.localdate", return_value=work_date):
            personal = self.client.get(reverse("dashboard"))
        self.assertContains(personal, "1 absent")
        self.assertContains(personal, "1 incomplete")
        self.assertEqual(personal.context["month_checked_in"], 1)

    def test_command_recovers_missed_work_date(self):
        later = self.make_schedule(work_date=WORK_DATE + timedelta(days=1))
        now = at(WORK_DATE + timedelta(days=3), 0)
        output = StringIO()
        with patch("attendance.management.commands.mark_incomplete_attendance.timezone.now", return_value=now):
            call_command("mark_incomplete_attendance", "--date", str(WORK_DATE), "--dry-run", stdout=output)
            self.assertFalse(AttendanceRecord.objects.exists())
            call_command("mark_incomplete_attendance", "--date", str(WORK_DATE), stdout=output)
            self.assertFalse(AttendanceRecord.objects.filter(schedule=later).exists())
            call_command("mark_incomplete_attendance", "--start-date", str(WORK_DATE), stdout=output)
        self.assertEqual(AttendanceRecord.objects.filter(status="absent").count(), 2)
        self.assertIn("attendance finalization started", output.getvalue())
        self.assertIn("1 session would be flagged", output.getvalue())

    def test_inactive_shift_is_ineligible_for_no_show(self):
        shift = self.schedule.shift
        shift.is_active = False
        shift.save(update_fields=["is_active"], _schedule_sync=True)
        self.assertEqual(mark_incomplete_sessions(now=at(WORK_DATE + timedelta(days=1), 1)), 0)
        self.assertFalse(AttendanceRecord.objects.filter(schedule=self.schedule).exists())


class ConcurrentAttendanceFinalizationTests(ScheduleFixture, TransactionTestCase):
    def test_overlapping_runs_finalize_a_schedule_once(self):
        self.make_base()
        schedule = self.make_schedule()
        AttendancePolicy.objects.create(
            office=self.office, policy_name="Closing", effective_from=WORK_DATE,
            closing_after_end_minutes=0,
        )
        starting = Barrier(2)

        def finalize():
            try:
                starting.wait(timeout=5)
                return mark_incomplete_sessions(now=schedule.scheduled_end_at, start_date=WORK_DATE)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(finalize) for _ in range(2)]
            self.assertEqual(sorted(task.result(timeout=10) for task in tasks), [0, 1])
        self.assertEqual(AttendanceRecord.objects.get(schedule=schedule).status, AttendanceRecord.Status.ABSENT)


class AttendanceThresholdMigrationTests(ScheduleFixture, TransactionTestCase):
    def test_upgrade_preserves_closing_configuration_and_linked_attendance(self):
        self.make_base()
        schedule = self.make_schedule()
        legacy = ("attendance", "0013_attendance_policy_closing_mode")
        configurable = ("attendance", "0014_shift_policy_closing")
        removed = ("attendance", "0015_remove_attendancepolicy_absent_after_minutes")
        trip_attribution = ("attendance", "0016_business_trip_attendance_attribution")

        def migrate_to(target):
            executor = MigrationExecutor(connection)
            executor.migrate([target])
            return executor.loader.project_state([target]).apps

        try:
            old_apps = migrate_to(legacy)
            old_policies = old_apps.get_model("attendance", "AttendancePolicy").objects
            grace = old_policies.create(
                office_id=self.office.pk, policy_name="Legacy grace", effective_from=WORK_DATE,
                absent_after_minutes=997, closing_mode="legacy_grace",
                max_failed_attempts=9, failed_attempt_lockout_minutes=26,
            )
            midnight = old_policies.create(
                policy_name="Legacy midnight", effective_from=WORK_DATE, absent_after_minutes=13,
                closing_mode="end_of_day",
            )
            old_records = old_apps.get_model("attendance", "AttendanceRecord").objects
            record = old_records.create(
                schedule_id=schedule.pk, attendance_policy_id=grace.pk, status="late",
                first_check_in_at=schedule.scheduled_start_at,
            )

            intermediate_apps = migrate_to(configurable)
            policies = intermediate_apps.get_model("attendance", "AttendancePolicy").objects
            self.assertEqual(policies.get(pk=grace.pk).closing_after_end_minutes, 120)
            self.assertIsNone(policies.get(pk=midnight.pk).closing_after_end_minutes)
            policies.filter(pk=grace.pk).update(shift_id=self.morning.pk, closing_after_end_minutes=47)
            expected_policies = {
                row["id"]: {field: value for field, value in row.items() if field != "absent_after_minutes"}
                for row in policies.values()
            }
            records = intermediate_apps.get_model("attendance", "AttendanceRecord").objects
            expected_record = records.filter(pk=record.pk).values().get()

            final_apps = migrate_to(removed)
            final_policies = final_apps.get_model("attendance", "AttendancePolicy").objects
            self.assertEqual({row["id"]: row for row in final_policies.values()}, expected_policies)
            final_records = final_apps.get_model("attendance", "AttendanceRecord").objects
            self.assertEqual(final_records.filter(pk=record.pk).values().get(), expected_record)
            with connection.cursor() as cursor:
                columns = connection.introspection.get_table_description(cursor, "attendance_attendancepolicy")
            self.assertNotIn("absent_after_minutes", {column.name for column in columns})

            upgraded_apps = migrate_to(trip_attribution)
            upgraded_record = upgraded_apps.get_model("attendance", "AttendanceRecord").objects.values().get(pk=record.pk)
            self.assertEqual(upgraded_record, {**expected_record, "business_trip_request_id": None})

            self.assertEqual(attendance_policy_for_schedule(schedule).pk, grace.pk)
            linked = attendance_policy_for_schedule(schedule, AttendanceRecord.objects.get(pk=record.pk))
            self.assertEqual(linked.pk, grace.pk)
            self.assertEqual(
                attendance_closing_at(schedule.scheduled_end_at, self.office, linked),
                schedule.scheduled_end_at + timedelta(minutes=47),
            )
            self.assertEqual(
                attendance_closing_at(schedule.scheduled_end_at, self.office, AttendancePolicy.objects.get(pk=midnight.pk)),
                at(WORK_DATE + timedelta(days=1), 0),
            )
        finally:
            migrate_to(("attendance", "0018_employeeschedule_cancellation_reason_and_more"))


class HolidayPrecedenceTests(ScheduleFixture, TestCase):
    def setUp(self):
        from attendance.models import Holiday

        self.make_base()
        self.schedule = self.make_schedule()
        self.policy = AttendancePolicy.objects.create(
            office=self.office, policy_name="Closing", effective_from=WORK_DATE,
            closing_after_end_minutes=30,
        )
        self.holiday = Holiday.objects.create(name="Monday", start_date=WORK_DATE, end_date=WORK_DATE)

    def test_published_verification(self):
        with self.assertRaisesMessage(EventRejected, "Today is a holiday"):
            decide_next_event(self.schedule, None, at(WORK_DATE, 9), self.policy)

    def test_recordless(self):
        for dry in (True, False):
            self.assertEqual(mark_incomplete_sessions(now=at(WORK_DATE, 20), dry_run=dry), 0)
        self.assertFalse(AttendanceRecord.objects.exists())

    def test_scope_dates_and_lifecycle(self):
        tomorrow = WORK_DATE + timedelta(days=1)
        other = self.make_schedule(work_date=tomorrow)
        self.assertEqual(self.schedule.schedule_status_label, "Holiday")
        self.assertEqual(other.schedule_status_label, "Published")
        self.holiday.end_date = tomorrow
        self.holiday.office = self.other_office
        self.holiday.holiday_type = "office"
        self.holiday.save()
        self.assertEqual(self.schedule.schedule_status_label, "Published")
        self.holiday.office = self.office
        self.holiday.save()
        self.assertEqual(other.schedule_status_label, "Holiday")
        self.assertEqual(self.schedule.schedule_status_label, "Holiday")
        self.holiday.start_date = tomorrow
        self.holiday.save()
        self.assertEqual(self.schedule.schedule_status_label, "Published")
        self.assertEqual(decide_next_event(self.schedule, None, at(WORK_DATE, 9), self.policy), CHECK_IN)
        self.holiday.is_active = False
        self.holiday.save()
        self.assertEqual(other.schedule_status_label, "Published")
        self.holiday.is_active = True
        self.holiday.save()
        self.assertEqual(other.schedule_status_label, "Holiday")
        self.holiday.delete()
        self.assertEqual(other.schedule_status_label, "Published")

    def test_missing_policy_and_partial_evidence(self):
        self.policy.delete()
        with patch("attendance.services.workflow.attendance_policy_for_schedule") as lookup:
            self.assertEqual(mark_incomplete_sessions(now=at(WORK_DATE, 20)), 0)
            lookup.assert_not_called()
        record = AttendanceRecord.objects.create(schedule=self.schedule, first_check_in_at=at(WORK_DATE, 9))
        event = AttendanceEvent.objects.create(
            attendance_record=record, event_type=CHECK_IN, occurred_at=record.first_check_in_at, source="system",
        )
        original = record.status
        self.assertEqual(mark_incomplete_sessions(now=at(WORK_DATE, 20)), 0)
        record.refresh_from_db()
        self.assertEqual(record.status, original)
        self.assertIn("Holiday", record.completeness_label)
        self.assertEqual(record.events.get().pk, event.pk)

    def test_rolling_limits(self):
        from django.core.management.base import CommandError
        from attendance.management.commands.mark_incomplete_attendance import rolling_window

        now = at(WORK_DATE, 0).astimezone(ZoneInfo("UTC"))
        self.assertEqual(rolling_window(now, "Asia/Dili", 3, 0, 0), (WORK_DATE - timedelta(days=2), WORK_DATE))
        self.assertEqual(rolling_window(now, "Asia/Dili", 7, 2, 2881), (WORK_DATE - timedelta(days=6), WORK_DATE))
        with self.assertRaises(CommandError):
            rolling_window(now, "Asia/Dili", 3, 0, 2881)
        with self.assertRaises(CommandError):
            rolling_window(now, "Invalid/Zone", 5, 0, 60)

    def test_launcher_bounds_and_failure_log(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from scripts import run_attendance_finalization as launcher

        with TemporaryDirectory() as root:
            Path(root, "unmigrated.sqlite3").touch()
            args = ["launcher", "--isolated-test-root", root, "--dry-run"]
            with patch("sys.argv", args + ["--start-date", "2026-03-02", "--end-date", "2026-03-03"]), \
                    patch.object(launcher.subprocess, "run", return_value=SimpleNamespace(returncode=7)) as run:
                self.assertEqual(launcher.main(), 7)
                self.assertEqual(run.call_args.args[0][-5:], ["--start-date", "2026-03-02", "--end-date", "2026-03-03", "--dry-run"])
            self.assertIn("Exit code 7", Path(root, "attendance_finalization.log").read_text())
            for invalid in ([], ["--start-date", "2026-03-02"], ["--rolling-days", "0"],
                            ["--start-date", "2026-03-02", "--end-date", "2026-03-01"]):
                with patch("sys.argv", args + invalid), patch("sys.stderr", StringIO()), self.assertRaises(SystemExit):
                    launcher.main()

    def test_generated_before_and_after_holiday(self):
        from attendance.services.scheduling import generate_schedules_for_shift, sync_holiday_schedules

        day = WORK_DATE + timedelta(days=7)
        self.night.recurring_schedule_enabled = True
        self.night.recurrence_start_date = day
        self.night.recurrence_end_date = day
        self.night.save()
        self.holiday.start_date = self.holiday.end_date = day
        self.holiday.save()
        with patch("attendance.services.scheduling.timezone.now", return_value=at(WORK_DATE, 9)):
            self.assertEqual(generate_schedules_for_shift(self.night).skipped_holiday_count, 1)
            self.holiday.is_active = False
            self.holiday.save()
            self.assertEqual(generate_schedules_for_shift(self.night).created_count, 1)
            generated = self.assignment.schedules.get(work_date=day)
            self.holiday.is_active = True
            self.holiday.save()
            self.assertEqual(sync_holiday_schedules(self.holiday).cancelled_count, 1)
            generated.refresh_from_db()
            self.assertEqual(generated.schedule_status_label, "Holiday")
            self.holiday.is_active = False
            self.holiday.save()
            self.assertEqual(sync_holiday_schedules(self.holiday).restored_count, 1)
            generated.refresh_from_db()
            self.assertEqual(generated.schedule_status_label, "Published")

    def test_recordless_reports_and_xlsx(self):
        self.client.force_login(get_user_model().objects.create_superuser(username="holiday-admin"))
        params = {"start_date": WORK_DATE, "end_date": WORK_DATE, "status": "holiday"}
        for name in ("schedule-list", "history", "report-daily", "report-monthly", "report-employees", "report-offices"):
            response = self.client.get(reverse("attendance:" + name), params)
            self.assertContains(response, "Dili Office" if name == "report-offices" else self.employee.employee_id)
        export = self.client.get(reverse("attendance:report-daily"), dict(params, export="xlsx"))
        book = load_workbook(BytesIO(export.content))
        self.assertEqual(list(book.active.values)[-1][11], "Holiday")
        book.close()
        self.assertFalse(AttendanceRecord.objects.exists())

    def test_unrelated_cancellation_retains_provenance(self):
        from attendance.models import EmployeeSchedule
        from attendance.services.scheduling import sync_holiday_schedules

        self.schedule.status = EmployeeSchedule.Status.CANCELLED
        self.schedule.schedule_source = EmployeeSchedule.ScheduleSource.GENERATED
        self.schedule.cancellation_reason = EmployeeSchedule.CancellationReason.APPROVED_LEAVE
        self.schedule.cancelled_by_holiday = self.holiday
        self.schedule.save()
        self.assertEqual(self.schedule.schedule_status_label, "Cancelled")
        self.holiday.is_active = False
        self.holiday.save()
        with patch("attendance.services.scheduling.timezone.now", return_value=at(WORK_DATE, 6)):
            with patch("attendance.services.scheduling.individual_timing_reason") as timing:
                sync_holiday_schedules(self.holiday)
                timing.assert_not_called()
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.cancellation_reason, EmployeeSchedule.CancellationReason.APPROVED_LEAVE)

    def test_completed_evidence_and_holiday_filter(self):
        record = AttendanceRecord.objects.create(
            schedule=self.schedule, first_check_in_at=at(WORK_DATE, 9), last_check_out_at=at(WORK_DATE, 17),
            status=AttendanceRecord.Status.PRESENT,
        )
        self.assertEqual(mark_incomplete_sessions(now=at(WORK_DATE, 20)), 0)
        record.refresh_from_db()
        self.assertEqual(record.last_check_out_at, at(WORK_DATE, 17))
        self.assertEqual(record.status, AttendanceRecord.Status.PRESENT)
        self.client.force_login(get_user_model().objects.create_superuser(username="holiday-reviewer"))
        params = {"start_date": WORK_DATE, "end_date": WORK_DATE, "status": "holiday"}
        response = self.client.get(reverse("attendance:report-daily"), params)
        self.assertEqual(response.context["result_count"], 1)
        self.assertIn("Holiday", response.context["rows"][0][11])
        self.assertIn("Present", response.context["rows"][0][11])

    def test_rolling_command_validates_retained_grace(self):
        from django.core.management.base import CommandError

        self.policy.closing_after_end_minutes = 5760
        self.policy.save()
        with self.assertRaises(CommandError):
            call_command("mark_incomplete_attendance", rolling_days=3, dry_run=True, stdout=StringIO())
        with patch("attendance.management.commands.mark_incomplete_attendance.mark_incomplete_sessions", return_value=0) as run:
            call_command("mark_incomplete_attendance", rolling_days=7, missed_days=1, dry_run=True, stdout=StringIO())
        bounds = run.call_args.kwargs
        self.assertTrue(bounds["dry_run"])
        self.assertEqual(bounds["end_date"] - bounds["start_date"], timedelta(days=6))
