from tempfile import TemporaryDirectory
from datetime import timedelta
from io import BytesIO

from django.contrib.auth.models import Group, Permission
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from attendance.models import AttendanceEvent, AttendanceRecord, EmployeeSchedule, FaceVerificationLog
from employees import test_access_scope_group1_extra as fixtures
from employees.models import EmployeeAssignment, EmployeeCertification


class OrganizationalIsolationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        fixtures.AccessScopeGroup1ExtraTests.setUpTestData.__func__(cls)
        cls.emp_a.full_name = "Alpha One Test Employee"
        cls.emp_a.save(update_fields=["full_name"])
        cls.emp_a2.full_name = "Alpha Two Test Employee"
        cls.emp_a2.save(update_fields=["full_name"])
        cls.emp_b.full_name = "Beta One Test Employee"
        cls.emp_b.save(update_fields=["full_name"])
        cls.hr = fixtures._user("scope-hr", cls.emp_a)
        cls.hr.groups.add(Group.objects.get(name="Staff HR"))
        cls.branch_b_users = []
        for role in ("Staff HR", "Director", "Xefe_Departamentu"):
            user = fixtures._user(f"scope-b-{role}", cls.emp_b)
            user.groups.add(Group.objects.get(name=role))
            cls.branch_b_users.append(user)
        Group.objects.get(name="Director").permissions.add(*Permission.objects.filter(
            codename__in=("view_attendancerecord", "view_department", "view_position")
        ))
        for user in (cls.hr, cls.director, cls.xefe, cls.employee, cls.director_no_asg, *cls.branch_b_users):
            user.user_permissions.add(*Permission.objects.filter(codename__in=(
                "view_attendancerecord", "view_attendanceevent", "view_department", "view_position",
                "view_faceverificationlog", "view_employeeassignment", "change_department",
                "view_employeeschedule", "view_employee", "view_employeecertification",
                "change_employeeschedule", "view_attendance_exceptions",
            )))
        cls.records = [AttendanceRecord.objects.create(schedule=schedule) for schedule in (
            cls.schedule_a, cls.schedule_a2, cls.schedule_b,
        )]
        cls.events = [AttendanceEvent.objects.create(
            attendance_record=record, event_type=AttendanceEvent.EventType.CHECK_IN,
            source=AttendanceEvent.Source.SYSTEM, occurred_at=timezone.now(),
        ) for record in cls.records]
        cls.logs = [FaceVerificationLog.objects.create(
            attempted_employee=record.schedule.employee_assignment.employee,
            attempt_office=record.schedule.shift.office,
            attempt_department=record.schedule.employee_assignment.position.department,
            schedule=record.schedule, occurred_at=timezone.now(),
            event_type=FaceVerificationLog.EventType.CHECK_IN,
            match_result=FaceVerificationLog.MatchResult.MATCHED,
        ) for record in cls.records]

    def role_cases(self):
        return [(self.hr, (0, 1)), (self.director, (0, 1)), (self.xefe, (0,)),
                (self.employee, (0,)), *((user, (2,)) for user in self.branch_b_users)]

    def test_configured_scope_for_administrators_executives_and_hr_office(self):
        from attendance.views import _scope_attendance_record_queryset
        from organization.forms import DepartmentForm, PositionForm
        from organization.models import InstitutionProfile

        InstitutionProfile.objects.get_or_create(
            pk=1, defaults={"name": "Synthetic", "institution_code": "TEST"},
        )
        users = [(self.superuser, 3), (self.it_admin, 3)]
        for role in ("Ministro", "Vice", "HR Office"):
            user = fixtures._user("scope-" + role, self.emp_a)
            user.groups.add(Group.objects.get_or_create(name=role)[0])
            users.append((user, 2 if role == "HR Office" else 3))
        for enabled in (False, True):
            with self.settings(EXECUTIVE_SINGLE_INSTITUTION_SCOPE=enabled):
                for user, count in users:
                    with self.subTest(user=user.username, enabled=enabled):
                        if not enabled and user.username in ("scope-Ministro", "scope-Vice"):
                            count = 0
                        records = _scope_attendance_record_queryset(user, AttendanceRecord.objects.all())
                        self.assertSetEqual(set(records), set(self.records[:count]))
                        departments = [self.dept_a1, self.dept_a2, self.dept_b1][:count]
                        for form, field in ((PositionForm, "department"), (DepartmentForm, "parent_department")):
                            self.assertSetEqual(set(form(user=user).fields[field].queryset), set(departments))

    def test_attendance_lists_details_and_filter_choices(self):
        for user, allowed in self.role_cases():
            self.client.force_login(user)
            for route, objects, detail in (
                ("today", self.records, "record-detail"),
                ("history", self.records, "record-detail"),
                ("event-list", self.events, "event-detail"),
                ("verification-list", self.logs, "verification-detail"),
            ):
                with self.subTest(user=user.username, route=route):
                    response = self.client.get(reverse(f"attendance:{route}"))
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual({item.pk for item in response.context["items"]},
                                     {objects[index].pk for index in allowed})
                    self.assertEqual(response.context["paginator"].count, len(allowed))
                    for control in response.context["filter_controls"]:
                        if control["name"] == "employee_id":
                            employees = [self.emp_a, self.emp_a2, self.emp_b]
                            self.assertEqual(set(dict(control["choices"])),
                                             {employees[index].pk for index in allowed})
                    for index, item in enumerate(objects):
                        response = self.client.get(reverse(f"attendance:{detail}", args=[item.pk]))
                        self.assertEqual(response.status_code, 200 if index in allowed else 404)

    def test_organization_choices_and_forged_parent(self):
        for user, allowed in self.role_cases():
            if user == self.employee:
                continue
            self.client.force_login(user)
            for route, field in (("department-list", "parent_department_id"), ("position-list", "department_id")):
                with self.subTest(user=user.username, route=route):
                    response = self.client.get(reverse(f"organization:{route}"))
                    self.assertEqual(response.status_code, 200)
                    departments = [self.dept_a1, self.dept_a2, self.dept_b1]
                    for control in response.context["filters"]:
                        if control["name"] == field:
                            self.assertEqual(set(dict(control["choices"])),
                                             {departments[index].pk for index in allowed})
                    self.assertEqual(response.context["paginator"].count, len(allowed))
        self.client.force_login(self.hr)
        url = reverse("organization:department-update", args=[self.dept_a2.pk])
        data = {"office": self.office_a.pk, "department_code": self.dept_a2.department_code,
                "department_name": self.dept_a2.department_name, "is_active": "on"}
        response = self.client.post(url, {**data, "parent_department": self.dept_b1.pk})
        self.assertIn("parent_department", response.context["form"].errors)
        self.dept_a2.refresh_from_db()
        self.assertIsNone(self.dept_a2.parent_department_id)
        self.assertEqual(self.client.post(url, {**data, "parent_department": self.dept_a1.pk}).status_code, 302)
        self.dept_a2.refresh_from_db()
        self.assertEqual(self.dept_a2.parent_department_id, self.dept_a1.pk)
        self.assertEqual(self.client.post(reverse(
            "organization:department-update", args=[self.dept_b1.pk]
        ), data).status_code, 404)

    def test_permission_gate_and_missing_scope(self):
        record_reader = fixtures._user("scope-no-event", self.emp_a)
        record_reader.groups.add(Group.objects.get(name="Director"))
        self.client.force_login(record_reader)
        self.assertNotContains(self.client.get(reverse("attendance:history")), "Attendance Events")
        self.assertEqual(self.client.get(reverse("attendance:event-list")).status_code, 403)
        self.assertEqual(self.client.get(reverse("attendance:event-detail", args=[self.events[0].pk])).status_code, 403)
        event_reader = fixtures._user("scope-event-only", self.emp_a)
        event_reader.groups.add(Group.objects.get(name="Xefe_Departamentu"))
        event_reader.user_permissions.add(Permission.objects.get(codename="view_attendanceevent"))
        self.client.force_login(event_reader)
        self.assertContains(self.client.get(reverse("attendance:event-list")), "Attendance Events")
        self.assertEqual(self.client.get(reverse("attendance:history")).status_code, 403)
        self.client.force_login(self.director_no_asg)
        for route in ("today", "history", "event-list", "verification-list"):
            response = self.client.get(reverse(f"attendance:{route}"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(list(response.context["items"]), [])

    def test_expired_and_ambiguous_authoritative_assignments_fail_closed(self):
        self.client.force_login(self.director)
        today = timezone.localdate()
        overlap = EmployeeAssignment.objects.create(
            employee=self.emp_a, position=self.pos_b1,
            start_date=today - timedelta(days=1), end_date=today + timedelta(days=1),
        )
        history = reverse("attendance:history")
        self.assertEqual(list(self.client.get(history).context["items"]), [])
        overlap.delete()
        EmployeeAssignment.objects.filter(pk=self.asg_a.pk).update(end_date=today - timedelta(days=1))
        self.assertEqual(list(self.client.get(history).context["items"]), [])

    def test_unrelated_group_cannot_delegate_structural_employee_access(self):
        unrelated = Group.objects.create(name="Additional features")
        unrelated.permissions.add(*Permission.objects.filter(codename__in=(
            "change_employee", "change_employeeassignment", "change_employeeschedule",
        )))
        self.employee.groups.add(unrelated)
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(reverse("employees:employee-detail", args=[self.emp_a.pk])).status_code, 200)
        for route, pk in (
            ("employees:employee-update", self.emp_a.pk),
            ("employees:assignment-update", self.asg_a.pk),
            ("attendance:schedule-update", self.schedule_a.pk),
        ):
            self.assertEqual(self.client.post(reverse(route, args=[pk]), {}).status_code, 403)

    def test_forged_filters_export_and_staff_admin(self):
        self.director.is_staff = True
        self.director.save(update_fields=["is_staff"])
        self.director.groups.add(Group.objects.create(name="Generic additional group"))
        self.client.force_login(self.director)
        history = reverse("attendance:history")
        for query in ({"employee_id": self.emp_b.pk}, {"office_id": self.office_b.pk},
                      {"department_id": "bad"}, {"q": self.emp_b.full_name}):
            response = self.client.get(history, query)
            self.assertEqual(list(response.context["items"]), [])
            self.assertNotIn(self.emp_b.pk, dict(next(
                item["choices"] for item in response.context["filter_controls"] if item["name"] == "employee_id"
            )))
        csv = self.client.get(reverse("attendance:report-daily"), {"export": "csv"})
        self.assertContains(csv, self.emp_a.full_name)
        self.assertNotContains(csv, self.emp_b.full_name)
        workbook_response = self.client.get(reverse("attendance:report-daily"), {"export": "xlsx"})
        self.assertEqual(workbook_response.status_code, 200)
        workbook = load_workbook(BytesIO(workbook_response.content), read_only=True)
        try:
            cells = {value for row in workbook.active.values for value in row}
            self.assertIn(self.emp_a.full_name, cells)
            self.assertNotIn(self.emp_b.full_name, cells)
        finally:
            workbook.close()
        forged = self.client.get(reverse("attendance:report-daily"), {"export": "csv", "employee": self.emp_b.pk})
        self.assertEqual(forged.status_code, 400)
        self.assertEqual(self.client.get(reverse("admin:autocomplete"), {
            "app_label": "organization", "model_name": "position", "field_name": "department",
            "term": self.dept_b1.department_name,
        }).status_code, 302)

    def test_report_exports_respect_all_role_scopes(self):
        employees = [self.emp_a, self.emp_a2, self.emp_b]
        for user, allowed in self.role_cases():
            self.client.force_login(user)
            with self.subTest(user=user.username):
                response = self.client.get(reverse("attendance:report-daily"), {"export": "csv"})
                self.assertEqual(response.status_code, 200)
                for index, employee in enumerate(employees):
                    if index in allowed:
                        self.assertContains(response, employee.full_name)
                    else:
                        self.assertNotContains(response, employee.full_name)

    def test_dashboard_employee_and_schedule_scopes(self):
        employees = [self.emp_a, self.emp_a2, self.emp_b]
        schedules = [self.schedule_a, self.schedule_a2, self.schedule_b]
        for user, allowed in self.role_cases():
            if user == self.employee:
                continue
            with self.subTest(user=user.username):
                self.client.force_login(user)
                dashboard = self.client.get(reverse("dashboard"))
                self.assertEqual({row["employee_id"] for row in dashboard.context["recent_records"]},
                                 {employees[index].employee_id for index in allowed})
                employee_list = self.client.get(reverse("employees:employee-list"))
                visible_employees = {item.pk for item in employee_list.context["employees"]}
                schedule_list = self.client.get(reverse("attendance:schedule-list"))
                visible_schedules = {item.pk for item in schedule_list.context["items"]}
                assignment_list = self.client.get(reverse("employees:assignment-list"))
                visible_positions = {item.position_id for item in assignment_list.context["assignments"]}
                for index, employee in enumerate(employees):
                    self.assertEqual(employee.pk in visible_employees, index in allowed)
                    self.assertEqual(schedules[index].pk in visible_schedules, index in allowed)
                    self.assertEqual(schedules[index].employee_assignment.position_id in visible_positions,
                                     index in allowed)
                    edit = self.client.get(reverse("attendance:schedule-update", args=[schedules[index].pk]))
                    self.assertEqual(edit.status_code, 200 if index in allowed else 404)
                    if index not in allowed:
                        response = self.client.post(
                            reverse("attendance:schedule-update", args=[schedules[index].pk]), {}
                        )
                        self.assertEqual(response.status_code, 404)

    def test_certification_download_authorizes_employee_scope(self):
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media))
        certification = EmployeeCertification.objects.create(
            employee=self.emp_a2, certificate_name="Synthetic certificate"
        )
        certification.document_file.save("sample.pdf", ContentFile(b"Synthetic certificate"), save=True)
        url = reverse("employees:certification-download", args=[certification.pk])
        for user, status in ((self.hr, 200), (self.director, 200), (self.xefe, 404),
                             (self.branch_b_users[0], 404)):
            self.client.force_login(user)
            response = self.client.get(url)
            self.assertEqual(response.status_code, status)
            if response.streaming:
                self.assertEqual(b"".join(response.streaming_content), b"Synthetic certificate")

    def test_transfer_keeps_attendance_and_verification_with_event_branch(self):
        old_assignment = self.emp_transfer.assignments.get(position=self.pos_b1)
        old_date = old_assignment.end_date - timedelta(days=1)
        schedule = EmployeeSchedule.objects.create(
            employee_assignment=old_assignment, shift=self.shift_b, work_date=old_date,
            scheduled_start_at=timezone.now(), scheduled_end_at=timezone.now() + timedelta(hours=9),
        )
        record = AttendanceRecord.objects.create(schedule=schedule)
        log = FaceVerificationLog.objects.create(
            attempted_employee=self.emp_transfer, attempt_office=self.office_b,
            attempt_department=self.dept_b1, occurred_at=timezone.now(),
            event_type=FaceVerificationLog.EventType.CHECK_IN,
            match_result=FaceVerificationLog.MatchResult.MATCHED,
        )
        for user, expected_status in ((self.director, 404), (self.branch_b_users[1], 200)):
            self.client.force_login(user)
            for route, row in (("record-detail", record), ("verification-detail", log)):
                self.assertEqual(self.client.get(reverse(f"attendance:{route}", args=[row.pk])).status_code,
                                 expected_status)
