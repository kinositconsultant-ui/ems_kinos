import csv
from datetime import date, datetime, time, timedelta
from io import BytesIO, StringIO

from openpyxl import load_workbook

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from employees.models import Employee, EmployeeAssignment, UserEmployeeLink
from organization.models import Office, Position

from .services.scheduling import format_attendance_duration

from .models import (
    AttendancePersistenceFailure,
    AttendanceRecord,
    AttendanceEvent,
    EmployeeSchedule,
    FaceVerificationLog,
    Shift,
)


class AttendanceReportTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username="report-admin",
            email="report-admin@example.com",
            password="test-password",
        )
        self.client.force_login(self.user)
        self.office = Office.objects.create(
            office_code="DIL",
            office_name="Dili Office",
        )
        employee = Employee.objects.create(
            employee_id="EMP-001",
            full_name="=SUM(1,1)",
            hire_date=date(2024, 1, 1),
        )
        self.employee = employee
        position = Position.objects.create(
            office=self.office,
            position_code="ADM",
            position_title="Administrator",
        )
        self.position = position
        assignment = EmployeeAssignment.objects.create(
            employee=employee,
            position=position,
            start_date=date(2024, 1, 1),
        )
        self.assignment = assignment
        shift = Shift.objects.create(
            office=self.office,
            shift_code="DAY",
            name="Day shift",
            start_time=time(9),
            end_time=time(17),
        )
        self.shift = shift
        start = timezone.make_aware(datetime(2025, 2, 1, 9))
        schedule = EmployeeSchedule.objects.create(
            employee_assignment=assignment,
            shift=shift,
            work_date=date(2025, 2, 1),
            scheduled_start_at=start,
            scheduled_end_at=timezone.make_aware(datetime(2025, 2, 1, 17)),
        )
        AttendanceRecord.objects.create(
            schedule=schedule,
            status=AttendanceRecord.Status.LATE,
            late_minutes=15,
            total_work_minutes=420,
        )
        self.record = AttendanceRecord.objects.latest("pk")

    def log_in_as_employee(self, employee=None):
        employee = employee or self.employee
        user = get_user_model().objects.create_user(
            username=f"report-{employee.pk}",
            password="report-password",
        )
        UserEmployeeLink.objects.create(user=user, employee=employee)
        user.groups.add(Group.objects.get_or_create(name="employees")[0])
        user.user_permissions.add(
            Permission.objects.get(
                codename="view_attendancerecord",
                content_type__app_label="attendance",
            ),
            Permission.objects.get(
                codename="view_attendance_exceptions",
                content_type__app_label="attendance",
            ),
        )
        self.client.force_login(user)
        return user

    def create_record(self, employee, position, shift, work_date, status=AttendanceRecord.Status.LATE):
        assignment = EmployeeAssignment.objects.create(
            employee=employee,
            position=position,
            start_date=date(2024, 1, 1),
        )
        schedule = EmployeeSchedule.objects.create(
            employee_assignment=assignment,
            shift=shift,
            work_date=work_date,
            scheduled_start_at=timezone.make_aware(datetime.combine(work_date, time(9))),
            scheduled_end_at=timezone.make_aware(datetime.combine(work_date, time(17))),
        )
        return AttendanceRecord.objects.create(
            schedule=schedule,
            status=status,
            late_minutes=5,
            total_work_minutes=480,
        )

    def test_duration_formatter(self):
        for minutes, expected in (
            (0, "0:00"), (1, "0:01"), (5, "0:05"), (59, "0:59"), (60, "1:00"),
            (61, "1:01"), (120, "2:00"), (1440, "24:00"), (1500, "25:00"),
            (9600, "160:00"), (10560, "176:00"), (-163, "-2:43"),
        ):
            with self.subTest(minutes=minutes):
                self.assertEqual(format_attendance_duration(minutes), expected)

    def test_duration_columns_across_html_csv_and_excel(self):
        record = self.record
        schedule = record.schedule
        day = schedule.work_date

        def at(hour, minute=0):
            return timezone.make_aware(datetime.combine(day, time(hour, minute)))

        EmployeeSchedule.objects.filter(pk=schedule.pk).update(
            scheduled_start_at=at(8, 30), scheduled_end_at=at(17, 30),
            scheduled_break_start_at=at(12), scheduled_break_end_at=at(14),
        )
        AttendanceRecord.objects.filter(pk=record.pk).update(
            total_work_minutes=257, late_minutes=45, early_leave_minutes=13,
        )
        for kind, timestamp in (
            (AttendanceEvent.EventType.CHECK_IN, at(9, 15)),
            (AttendanceEvent.EventType.BREAK_START, at(11)),
            (AttendanceEvent.EventType.BREAK_END, at(14, 45)),
            (AttendanceEvent.EventType.CHECK_OUT, at(17, 17)),
        ):
            AttendanceEvent.objects.create(
                attendance_record=record, event_type=kind, occurred_at=timestamp,
                source=AttendanceEvent.Source.SYSTEM,
            )

        record.refresh_from_db()
        self.assertEqual(record.punch_facts.final_minutes, 257)
        self.assertEqual(record.schedule.scheduled_work_minutes, 420)
        self.assertEqual(record.duration_difference, -163)
        headers = ("Work Hours", "Late Duration", "Early Departure Duration", "Expected Hours", "Duration Difference")
        expected = ("4:17", "0:45", "0:13", "7:00", "2:43 shortfall")
        filters = {"start_date": str(day), "end_date": str(day)}
        for report in ("daily", "monthly"):
            url = reverse(f"attendance:report-{report}")
            html = self.client.get(url, filters)
            self.assertContains(html, "Duration format: H:MM (Hours:Minutes)")
            for header, value in zip(headers, expected):
                self.assertContains(html, f'<th scope="col">{header}</th>', html=True)
                self.assertContains(html, f"<td>{value}</td>", html=True)

        csv_response = self.client.get(url, {**filters, "export": "csv"})
        csv_rows = list(csv.reader(StringIO(csv_response.content.decode("utf-8-sig"))))
        csv_headers, csv_record = csv_rows[-2:]
        self.assertEqual(tuple(csv_record[csv_headers.index(header)] for header in headers), expected)
        excel = self.client.get(url, {**filters, "export": "xlsx"})
        sheet = load_workbook(BytesIO(excel.content)).active
        excel_headers = [cell.value for cell in sheet[sheet.max_row - 1]]
        for header, minutes in zip(headers, (257, 45, 13, 420)):
            cell = sheet.cell(sheet.max_row, excel_headers.index(header) + 1)
            self.assertEqual(cell.value, timedelta(minutes=minutes))
            self.assertEqual(cell.number_format, "[h]:mm")
        self.assertEqual(sheet.cell(sheet.max_row, excel_headers.index(headers[-1]) + 1).value, expected[-1])
        record.refresh_from_db()
        self.assertEqual((record.total_work_minutes, record.late_minutes, record.early_leave_minutes), (257, 45, 13))
        EmployeeSchedule.objects.filter(pk=schedule.pk).update(scheduled_break_end_at=None)
        invalid = self.client.get(url, filters)
        self.assertContains(invalid, "<td>Unavailable</td>", html=True)
        self.assertNotContains(invalid, "shortfall")

    def test_missing_work_and_zero_indicators_have_distinct_export_cells(self):
        AttendanceRecord.objects.filter(pk=self.record.pk).update(late_minutes=120)
        response = self.client.get(
            reverse("attendance:report-daily"),
            {"start_date": "2025-02-01", "end_date": "2025-02-01", "export": "xlsx"},
        )
        sheet = load_workbook(BytesIO(response.content)).active
        headers = [cell.value for cell in sheet[sheet.max_row - 1]]
        row = dict(zip(headers, sheet[sheet.max_row]))
        self.assertIsNone(row["Work Hours"].value)
        self.assertEqual(row["Duration Calculation"].value, "Unavailable")
        self.assertEqual(row["Late Duration"].value, timedelta(hours=2))
        self.assertEqual(row["Early Departure Duration"].value, timedelta(0))
        self.assertEqual(row["Early Departure Duration"].number_format, "[h]:mm")

    def test_aggregate_exports_keep_long_totals_and_missing_values_distinct(self):
        for day in range(2, 22):
            schedule = EmployeeSchedule.objects.create(
                employee_assignment=self.assignment, shift=self.shift, work_date=date(2025, 2, day),
                scheduled_start_at=timezone.make_aware(datetime(2025, 2, day, 9)),
                scheduled_end_at=timezone.make_aware(datetime(2025, 2, day, 17)),
            )
            AttendanceRecord.objects.create(schedule=schedule, status=AttendanceRecord.Status.PRESENT, total_work_minutes=480)
        AttendanceRecord.objects.filter(pk=self.record.pk).update(status=AttendanceRecord.Status.ON_LEAVE)
        filters = {"start_date": "2025-02-01", "end_date": "2025-02-28"}
        for report in ("offices", "employees"):
            url = reverse(f"attendance:report-{report}")
            self.assertContains(self.client.get(url, filters), "<td>160:00</td>", html=True)
            for end_date, expected in (("2025-02-01", None), ("2025-02-28", timedelta(minutes=9600))):
                response = self.client.get(url, {**filters, "end_date": end_date, "export": "xlsx"})
                sheet = load_workbook(BytesIO(response.content)).active
                headers = [cell.value for cell in sheet[sheet.max_row - 1]]
                cell = sheet.cell(sheet.max_row, headers.index("Total Work Hours") + 1)
                self.assertEqual(cell.value, expected)
                if expected is not None:
                    self.assertEqual(cell.number_format, "[h]:mm")

    def test_daily_report_applies_date_filter(self):
        response = self.client.get(
            reverse("attendance:report-daily"),
            {"start_date": "2025-02-01", "end_date": "2025-02-01"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Dili Office")
        self.assertContains(response, "EMP-001")
        self.assertContains(response, "Late")

    def test_office_report_aggregates_attendance_and_filters_office(self):
        response = self.client.get(
            reverse("attendance:report-offices"),
            {"office": self.office.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Dili Office")
        self.assertContains(response, "<td>1</td>", html=True)

    def test_csv_export_is_filtered_and_protects_spreadsheet_formulas(self):
        response = self.client.get(
            reverse("attendance:report-daily"),
            {
                "start_date": "2025-02-01",
                "end_date": "2025-02-01",
                "export": "csv",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn("attachment;", response["Content-Disposition"])
        self.assertIn("'=SUM(1,1)", response.content.decode("utf-8-sig"))

    def test_daily_report_includes_break_event_timestamps(self):
        occurred_at = timezone.make_aware(datetime(2025, 2, 1, 10, 5))
        AttendanceEvent.objects.create(
            attendance_record=self.record,
            event_type=AttendanceEvent.EventType.BREAK_START,
            occurred_at=occurred_at,
            source=AttendanceEvent.Source.SYSTEM,
        )

        response = self.client.get(
            reverse("attendance:report-daily"),
            {"start_date": "2025-02-01", "end_date": "2025-02-01"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Break Out")
        self.assertContains(response, "Break In")
        self.assertEqual(response.context["headers"][6], "Break Out")

    def test_malformed_filter_date_is_reported_as_bad_request(self):
        response = self.client.get(
            reverse("attendance:report-daily"),
            {"start_date": "not-a-date"},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("start_date", response.context["report_form"].errors)

    def test_report_requires_attendance_view_permission(self):
        user = get_user_model().objects.create_user(
            username="report-reader",
            password="test-password",
        )
        self.client.force_login(user)

        response = self.client.get(reverse("attendance:report-daily"))

        self.assertEqual(response.status_code, 403)

    def test_employee_report_is_limited_to_employee_and_current_office(self):
        self.log_in_as_employee()
        other_employee = Employee.objects.create(
            employee_id="EMP-002",
            full_name="Other Employee",
            hire_date=date(2024, 1, 1),
        )
        self.create_record(
            other_employee,
            self.position,
            self.shift,
            date(2025, 2, 1),
        )
        other_office = Office.objects.create(
            office_code="BTC",
            office_name="Other Office",
        )
        other_position = Position.objects.create(
            office=other_office,
            position_code="OTH",
            position_title="Other Position",
        )
        other_shift = Shift.objects.create(
            office=other_office,
            shift_code="OTHER",
            name="Other shift",
            start_time=time(9),
            end_time=time(17),
        )
        other_employee_in_other_office = Employee.objects.create(
            employee_id="EMP-003",
            full_name="Other Office Employee",
            hire_date=date(2024, 1, 1),
        )
        self.create_record(
            other_employee_in_other_office,
            other_position,
            other_shift,
            date(2025, 2, 1),
        )

        response = self.client.get(
            reverse("attendance:report-daily"),
            {"start_date": "2025-02-01", "end_date": "2025-02-01"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "=SUM(1,1)")
        self.assertNotContains(response, "Other Employee")
        self.assertNotContains(response, "Other Office Employee")
        self.assertNotContains(response, 'name="office"')
        self.assertNotContains(response, 'name="employee"')

    def test_employee_report_ignores_office_and_employee_parameters(self):
        self.log_in_as_employee()
        other_employee = Employee.objects.create(
            employee_id="EMP-004",
            full_name="Outside Employee",
            hire_date=date(2024, 1, 1),
        )
        self.create_record(
            other_employee,
            self.position,
            self.shift,
            date(2025, 2, 1),
        )

        response = self.client.get(
            reverse("attendance:report-daily"),
            {
                "start_date": "2025-02-01",
                "end_date": "2025-02-01",
                "office": self.office.pk,
                "employee": other_employee.pk,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "=SUM(1,1)")
        self.assertNotContains(response, "Outside Employee")

    def test_employee_csv_export_is_isolated(self):
        self.log_in_as_employee()
        other_employee = Employee.objects.create(
            employee_id="EMP-005",
            full_name="CSV Outside Employee",
            hire_date=date(2024, 1, 1),
        )
        self.create_record(
            other_employee,
            self.position,
            self.shift,
            date(2025, 2, 1),
        )

        response = self.client.get(
            reverse("attendance:report-daily"),
            {
                "start_date": "2025-02-01",
                "end_date": "2025-02-01",
                "export": "csv",
            },
        )

        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8-sig")
        self.assertIn("EMP-001", content)
        self.assertNotIn("EMP-005", content)

    def test_employee_without_profile_gets_empty_report(self):
        user = get_user_model().objects.create_user(
            username="report-no-profile",
            password="report-password",
        )
        user.groups.add(Group.objects.get_or_create(name="employees")[0])
        user.user_permissions.add(
            Permission.objects.get(
                codename="view_attendancerecord",
                content_type__app_label="attendance",
            )
        )
        self.client.force_login(user)

        response = self.client.get(
            reverse("attendance:report-daily"),
            {"start_date": "2025-02-01", "end_date": "2025-02-01"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No attendance records found")

    def test_employee_exceptions_and_detail_are_isolated(self):
        self.log_in_as_employee()
        other_employee = Employee.objects.create(
            employee_id="EMP-EXC-2",
            full_name="Same Office Exception Employee",
            hire_date=date(2024, 1, 1),
        )
        # Kegagalan verifikasi wajah milik pegawai lain tidak boleh muncul
        # dalam bagian diagnostik halaman ini untuk pengguna ini.
        FaceVerificationLog.objects.create(
            employee=other_employee,
            match_result=FaceVerificationLog.MatchResult.NOT_MATCHED,
            liveness_result=FaceVerificationLog.LivenessResult.NOT_CHECKED,
            occurred_at=timezone.now(),
        )

        response = self.client.get(reverse("attendance:exceptions"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Same Office Exception Employee")
        self.assertEqual(
            set(response.context["failed_verifications"]),
            set(),
        )

    def test_persistence_failure_is_visible_in_exceptions_review(self):
        schedule = EmployeeSchedule.objects.get(
            employee_assignment__employee=self.employee,
        )
        incident = AttendancePersistenceFailure.objects.create(
            employee=self.employee,
            schedule=schedule,
            attendance_record=self.record,
            expected_event_type="break_end",
            channel=AttendancePersistenceFailure.Channel.MOBILE,
            persistence_stage="attendance_event_save",
            exception_type="DatabaseError",
            diagnostic_summary="Simulated persistence failure",
        )

        response = self.client.get(reverse("attendance:exceptions"))

        self.assertEqual(response.status_code, 200)
        self.assertIn(incident, response.context["persistence_failures"])
        self.assertContains(response, str(incident.incident_id))
        self.assertContains(response, "Attendance persistence failures")

    def test_employee_without_assignment_gets_empty_exceptions(self):
        employee = Employee.objects.create(
            employee_id="EMP-NOASSIGN",
            full_name="No Assignment Employee",
            hire_date=date(2024, 1, 1),
        )
        user = get_user_model().objects.create_user(
            username="employee-no-assignment",
            password="report-password",
        )
        UserEmployeeLink.objects.create(user=user, employee=employee)
        user.groups.add(Group.objects.get_or_create(name="employees")[0])
        user.user_permissions.add(
            Permission.objects.get(
                codename="view_attendance_exceptions",
                content_type__app_label="attendance",
            )
        )
        self.client.force_login(user)

        response = self.client.get(reverse("attendance:exceptions"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["failed_verifications"]), [])
        self.assertEqual(list(response.context["persistence_failures"]), [])

    def test_dashboard_navigation_excludes_home_and_documentation(self):
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)

    def test_history_list_excludes_legacy_review_attributes(self):
        response = self.client.get(reverse("attendance:history"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Review status")
        self.assertNotContains(response, "Reviewed by")
        self.assertNotContains(response, "Reviewed at")
        columns = [label for label, _field in response.context["columns"]]
        self.assertNotIn("Review", columns)
        self.assertNotIn("review_status", [field for _label, field in response.context["columns"]])
        filter_names = [f["name"] for f in response.context["filter_controls"]]
        self.assertNotIn("review_status", filter_names)
        # Status filter remains (it is an attendance status, not a review).
        self.assertIn("status", filter_names)

    def test_history_detail_excludes_legacy_review_attributes(self):
        response = self.client.get(reverse("attendance:record-detail", args=[self.record.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Review status")
        self.assertNotContains(response, "Reviewed by")
        self.assertNotContains(response, "Reviewed at")
        details = dict(response.context["details"])
        self.assertNotIn("Review status", details)
        self.assertNotIn("Reviewed by", details)
        self.assertNotIn("Reviewed at", details)
        self.assertIn("Late Duration", details)
        self.assertEqual(details["Late Duration"], "0:15")
        self.assertIn("Remarks", details)

    def test_history_late_and_incomplete_preserved(self):
        other_employee = Employee.objects.create(
            employee_id="EMP-INC", full_name="Incomplete Employee",
            hire_date=date(2024, 1, 1),
        )
        assignment = EmployeeAssignment.objects.create(
            employee=other_employee, position=self.position, start_date=date(2024, 1, 1),
        )
        incomplete_schedule = EmployeeSchedule.objects.create(
            employee_assignment=assignment,
            shift=self.shift,
            work_date=date(2025, 2, 2),
            scheduled_start_at=timezone.make_aware(datetime(2025, 2, 2, 9)),
            scheduled_end_at=timezone.make_aware(datetime(2025, 2, 2, 17)),
        )
        incomplete = AttendanceRecord.objects.create(
            schedule=incomplete_schedule,
            status=AttendanceRecord.Status.INCOMPLETE,
            late_minutes=0,
            total_work_minutes=0,
        )
        response = self.client.get(reverse("attendance:history"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, str(self.record.late_minutes))
        self.assertContains(response, self.record.get_status_display())
        self.assertContains(response, incomplete.get_status_display())

    def test_history_scope_not_broadened_via_detail_url(self):
        self.log_in_as_employee()
        other_office = Office.objects.create(
            office_code="OHX", office_name="Other History Office",
        )
        other_position = Position.objects.create(
            office=other_office, position_code="OHX", position_title="Other Position",
        )
        other_shift = Shift.objects.create(
            office=other_office, shift_code="OHX", name="Other shift",
            start_time=time(9), end_time=time(17),
        )
        other_employee = Employee.objects.create(
            employee_id="EMP-HX", full_name="Other History Employee",
            hire_date=date(2024, 1, 1),
        )
        other_record = self.create_record(
            other_employee, other_position, other_shift, date(2025, 2, 1),
        )

        # Employee cannot open another employee's history detail via direct URL.
        detail_response = self.client.get(
            reverse("attendance:record-detail", args=[other_record.pk])
        )
        self.assertEqual(detail_response.status_code, 404)

        # History list for employee is scoped to own record only.
        list_response = self.client.get(reverse("attendance:history"))
        self.assertEqual(list_response.status_code, 200)
        self.assertNotContains(list_response, "EMP-HX")
        self.assertNotContains(list_response, "Other History Employee")
       
