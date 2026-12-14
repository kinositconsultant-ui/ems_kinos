from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.test import TestCase
from datetime import timedelta

from employees.models import UserEmployeeLink


class DashboardViewTests(TestCase):
    def test_sidebar_submenus_render_in_expanded_treeview(self):
        user = get_user_model().objects.create_superuser(
            username="admin",
            email="admin@example.com",
            password="test-password",
        )
        self.client.force_login(user)

        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "sidebar-mini")
        self.assertContains(response, 'data-lte-toggle="treeview"')
        self.assertContains(response, 'class="nav nav-treeview"')
        sidebar_start = '<div class="sidebar-wrapper">'
        self.assertContains(response, sidebar_start, count=1)
        page = response.content.decode(response.charset)
        sidebar = page.partition(sidebar_start)[2].partition("</aside>")[0]
        self.assertIn("Institution Profile", sidebar)
        self.assertIn("Users &amp; Access", sidebar)
        self.assertIn("Groups &amp; Permissions", sidebar)
        self.assertContains(response, "core/js/sidebar-treeview.js")

    def test_dashboard_renders_with_adminlte_layout(self):
        user = get_user_model().objects.create_superuser(
            username="dashboard-admin",
            email="dashboard-admin@example.com",
            password="test-password",
        )
        self.client.force_login(user)
        response = self.client.get('/')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Employee Attendance Dashboard")
        self.assertContains(response, '<main class="nd-page" aria-label="Operational dashboard">')
        self.assertContains(response, 'adminlte/dist/css/adminlte.min.css')
        self.assertContains(response, 'aria-label="Reporting period"')
        self.assertContains(response, 'No attendance records match the selected period and authorized scope.')
        self.assertContains(response, "Attendance trend")
        cards = {card["title"]: card for card in response.context["kpi_cards"]}
        for label in ("Present", "Late", "Early Departure", "Incomplete", "Absent"):
            with self.subTest(label=label):
                self.assertEqual(cards[label]["value"], 0)
                self.assertContains(response, label)

    def test_dashboard_present_today_with_no_records(self):
        """Test that dashboard works with empty database - no FieldError."""

        user = get_user_model().objects.create_superuser(
            username="testuser",
            email="test@example.com",
            password="test-password",
        )
        self.client.force_login(user)

        response = self.client.get('/')

        self.assertEqual(response.status_code, 200)
        # present_today should be 0 when there are no attendance records

    def test_dashboard_with_attendance_records(self):
        from attendance.models import AttendanceRecord
        from attendance.test_work_schedules import ScheduleFixture, WORK_DATE, at

        fixtures = ScheduleFixture()
        fixtures.make_base()
        user = get_user_model().objects.create_superuser(username="dashboard-metrics")
        self.client.force_login(user)

        cases = (
            (AttendanceRecord.Status.PRESENT, at(WORK_DATE, 8, 30), at(WORK_DATE, 17), 0),
            (AttendanceRecord.Status.INCOMPLETE, at(WORK_DATE, 8, 45), None, 5),
            (AttendanceRecord.Status.ABSENT, None, None, 0),
        )
        for offset, (status, check_in, check_out, late) in enumerate(cases):
            AttendanceRecord.objects.create(
                schedule=fixtures.make_schedule(work_date=WORK_DATE + timedelta(days=offset)),
                status=status, first_check_in_at=check_in, last_check_out_at=check_out, late_minutes=late,
            )

        response = self.client.get("/", {"period": "monthly", "year": WORK_DATE.year, "month": WORK_DATE.month})
        self.assertEqual(response.status_code, 200)
        cards = {card["title"]: card for card in response.context["kpi_cards"]}
        for label, count in (("Present", 2), ("Late", 1), ("Early Departure", 1), ("Incomplete", 1), ("Absent", 1)):
            with self.subTest(label=label):
                self.assertEqual(cards[label]["value"], count)
                report = self.client.get(cards[label]["url"])
                self.assertEqual(report.context["result_count"], count)
        self.assertEqual(AttendanceRecord.objects.count(), 3)


class EmployeeDashboardTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import Group
        from organization.models import Office, Position
        from employees.models import Employee, EmployeeAssignment

        self.employee_group = Group.objects.create(name="Employess")
        self.hr_group = Group.objects.create(name="HR Office")

        self.office = Office.objects.create(office_code="DASH", office_name="Dashboard Office")
        self.position = Position.objects.create(
            office=self.office, position_code="DASH-POS", position_title="Dashboard Officer"
        )

        self.employee_user = get_user_model().objects.create_user(
            username="dash-employee", password="test-password"
        )
        self.employee_user.groups.add(self.employee_group)
        self.employee = Employee.objects.create(
            employee_id="DASH-001", full_name="Dashboard Employee", hire_date="2024-01-01"
        )
        UserEmployeeLink.objects.create(user=self.employee_user, employee=self.employee)
        self.assignment = EmployeeAssignment.objects.create(
            employee=self.employee, position=self.position, start_date="2024-01-01", is_primary=True
        )

        self.other_user = get_user_model().objects.create_user(
            username="dash-other", password="test-password"
        )
        self.other_user.groups.add(self.employee_group)
        self.other_employee = Employee.objects.create(
            employee_id="DASH-002", full_name="Other Dashboard Employee", hire_date="2024-01-01"
        )
        UserEmployeeLink.objects.create(user=self.other_user, employee=self.other_employee)
        EmployeeAssignment.objects.create(
            employee=self.other_employee, position=self.position, start_date="2024-01-01", is_primary=True
        )

    def test_employee_sees_only_own_dashboard(self):
        self.client.force_login(self.employee_user)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("My Profile", content)
        self.assertIn("DASH-001", content)
        self.assertIn("Dashboard Employee", content)
        self.assertNotIn("DASH-002", content)
        self.assertNotIn("Other Dashboard Employee", content)

    def test_employee_url_param_tampering_is_ignored(self):
        self.client.force_login(self.employee_user)
        response = self.client.get("/", {"employee_id": self.other_employee.pk, "user_id": self.other_user.pk})
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("DASH-001", content)
        self.assertNotIn("DASH-002", content)

    def test_missing_employee_profile_is_safe(self):
        user = get_user_model().objects.create_user(username="dash-noprofile", password="test-password")
        user.groups.add(self.employee_group)
        self.client.force_login(user)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("not linked to an employee profile", content)
        self.assertNotIn("Employee Attendance Dashboard", content)

    def test_employee_dashboard_my_requests_button_renders(self):
        """TEST 2: My Requests button is rendered when user has view permission."""
        from django.urls import reverse
        from django.contrib.auth.models import Permission
        view_perm = Permission.objects.get(
            content_type__app_label="employee_requests",
            codename="view_employeerequest",
        )
        self.employee_user.user_permissions.add(view_perm)
        self.client.force_login(self.employee_user)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("My Requests", content)
        resolved = reverse("employee_requests:request-mine")
        self.assertIn(resolved, content)

    def test_employee_opens_my_requests_sees_only_own(self):
        """TEST 3: Employee opens My Requests - only own requests are displayed."""
        from django.urls import reverse
        from django.contrib.auth.models import Permission
        from employee_requests.models import EmployeeRequest
        view_perm = Permission.objects.get(
            content_type__app_label="employee_requests",
            codename="view_employeerequest",
        )
        self.employee_user.user_permissions.add(view_perm)
        EmployeeRequest.objects.create(
            request_number="REQ-OWN-001",
            employee_assignment=self.assignment,
            request_type=EmployeeRequest.RequestType.LEAVE,
            duration_type=EmployeeRequest.DurationType.FULL_DAY,
            start_date="2025-01-01",
            end_date="2025-01-02",
            reason="Own leave request",
            submitted_by=self.employee_user,
            status=EmployeeRequest.Status.PENDING,
        )
        EmployeeRequest.objects.create(
            request_number="REQ-OTHER-001",
            employee_assignment=self.other_employee.assignments.first(),
            request_type=EmployeeRequest.RequestType.LEAVE,
            duration_type=EmployeeRequest.DurationType.FULL_DAY,
            start_date="2025-01-01",
            end_date="2025-01-02",
            reason="Other employee leave request",
            submitted_by=self.other_user,
            status=EmployeeRequest.Status.PENDING,
        )
        self.client.force_login(self.employee_user)
        response = self.client.get(reverse("employee_requests:request-mine"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("REQ-OWN-001", content)
        self.assertNotIn("REQ-OTHER-001", content)

    def test_employee_cannot_access_another_employee_request_via_url_param(self):
        """TEST 4: Employee attempts URL param tampering - no unauthorized data exposed."""
        from django.urls import reverse
        from django.contrib.auth.models import Permission
        from employee_requests.models import EmployeeRequest
        view_perm = Permission.objects.get(
            content_type__app_label="employee_requests",
            codename="view_employeerequest",
        )
        self.employee_user.user_permissions.add(view_perm)
        EmployeeRequest.objects.create(
            request_number="REQ-TAMPER-001",
            employee_assignment=self.other_employee.assignments.first(),
            request_type=EmployeeRequest.RequestType.LEAVE,
            duration_type=EmployeeRequest.DurationType.FULL_DAY,
            start_date="2025-01-01",
            end_date="2025-01-02",
            reason="Tamper target request",
            submitted_by=self.other_user,
            status=EmployeeRequest.Status.PENDING,
        )
        self.client.force_login(self.employee_user)
        other_request = EmployeeRequest.objects.get(request_number="REQ-TAMPER-001")
        response = self.client.get(
            reverse("employee_requests:request-detail", kwargs={"pk": other_request.pk})
        )
        self.assertEqual(response.status_code, 404)

    def test_notification_list_url_resolves(self):
        """TEST 5: Notification list URL resolves correctly."""
        from django.urls import reverse
        url = reverse("employee_requests:notification-list")
        self.assertEqual(url, "/notifications/")

    def test_attendance_history_url_resolves(self):
        """TEST 6: Attendance history URL resolves correctly."""
        from django.urls import reverse
        url = reverse("attendance:history")
        self.assertEqual(url, "/attendance/history/")

    def test_employee_sees_own_id_card(self):
        """TEST 1: Employee A opens the dashboard - own ID Card is displayed."""
        self.client.force_login(self.employee_user)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("Employee ID Card", content)
        self.assertIn(self.employee.employee_id, content)
        self.assertIn(self.employee.full_name, content)

    def test_employee_cannot_see_another_employee_id_card(self):
        """TEST 2: Employee A and B have separate ID Cards - A cannot see B's."""
        self.client.force_login(self.employee_user)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn(self.employee.employee_id, content)
        self.assertNotIn(self.other_employee.employee_id, content)
        self.assertNotIn(self.other_employee.full_name, content)

    def test_employee_url_param_tampering_never_shows_other_id_card(self):
        """TEST 3: Employee manipulates employee_id param - never sees B's ID Card."""
        self.client.force_login(self.employee_user)
        response = self.client.get("/", {"employee_id": self.other_employee.pk, "user_id": self.other_user.pk})
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn(self.employee.employee_id, content)
        self.assertNotIn(self.other_employee.employee_id, content)

    def test_employee_without_profile_gets_safe_state(self):
        """TEST 4: Employee has no linked Employee profile - safe unavailable state."""
        user = get_user_model().objects.create_user(username="dash-id-noprofile", password="test-password")
        user.groups.add(self.employee_group)
        self.client.force_login(user)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("not linked to an employee profile", content)
        self.assertNotIn("Employee ID Card", content)

    def test_employee_with_incomplete_id_card_renders(self):
        """TEST 5: Employee with incomplete ID Card info renders without crashing."""
        from employees.models import Employee
        # Create an employee with no photo, no assignment, no qr_token
        incomplete_employee = get_user_model().objects.create_user(
            username="dash-id-incomplete", password="test-password"
        )
        incomplete_employee.groups.add(self.employee_group)
        emp = Employee.objects.create(
            employee_id="DASH-INC", full_name="Incomplete Employee", hire_date="2024-01-01"
        )
        UserEmployeeLink.objects.create(user=incomplete_employee, employee=emp)
        self.client.force_login(incomplete_employee)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("Employee ID Card", content)
        self.assertIn("DASH-INC", content)

    def test_id_card_print_button_and_css_rendered(self):
        """TEST 6: ID Card print button and print stylesheet are rendered."""
        self.client.force_login(self.employee_user)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("print-id-card", content)
        self.assertIn("employee-id-card-printable", content)
        for asset in (
            "employees/css/employee_id_card_print.css",
            "employees/js/employee_id_card_print.js",
        ):
            with self.subTest(asset=asset):
                self.assertIn(asset, content)
                self.assertIsNotNone(finders.find(asset), f"Missing static asset: {asset}")
        self.assertRegex(
            content,
            r'<section class="card emp-card mb-3">\s*'
            r'<div class="card-header emp-card-header[^"]*no-print"',
        )

    def test_hr_and_superuser_keep_existing_dashboards(self):
        from django.contrib.auth.models import Group
        hr_group = Group.objects.get(name="HR Office")
        from employees.models import Employee, EmployeeAssignment
        hr_user = get_user_model().objects.create_user(username="dash-hr", password="test-password")
        hr_user.groups.add(hr_group, self.employee_group)
        hr_employee = Employee.objects.create(
            employee_id="DASH-HR", full_name="HR Dashboard Employee", hire_date="2024-01-01"
        )
        UserEmployeeLink.objects.create(user=hr_user, employee=hr_employee)
        EmployeeAssignment.objects.create(
            employee=hr_employee, position=self.position, start_date="2024-01-01", is_primary=True
        )
        self.client.force_login(hr_user)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Employee Attendance Dashboard", response.content.decode())

        superuser = get_user_model().objects.create_superuser(username="dash-super", password="test-password")
        superuser.groups.add(self.employee_group)
        self.client.force_login(superuser)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Employee Attendance Dashboard", response.content.decode())
