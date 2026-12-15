import csv
from tempfile import TemporaryDirectory
from datetime import datetime, time, timedelta
from io import BytesIO, StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.db.models import ProtectedError
from openpyxl import load_workbook

from attendance.models import AttendanceEvent, AttendancePolicy, AttendanceRecord, EmployeeSchedule, FaceVerificationLog, Holiday, Shift
from attendance.services.workflow import mark_incomplete_sessions
from audittrail.models import AuditLog
from employees.models import Employee, EmployeeAssignment, UserEmployeeLink
from organization.models import Department, Office, Position

from .models import EmployeeRequest, LeaveType, Notification, RequestApproval
from .forms import RequestForm
from .schedule_processing import apply_schedule_processing, build_schedule_processing_preview


class ApprovedRoutingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.day = timezone.localdate()
        cls.branch = Office.objects.create(office_code="R", office_name="Routing", office_type="branch")
        other_branch = Office.objects.create(office_code="S", office_name="Other", office_type="branch")
        cls.members = Group.objects.create(name="Employess")
        cls.staff = Group.objects.create(name="Staff HR")
        cls.directors = Group.objects.create(name="Director")
        cls.xefes = Group.objects.create(name="Xefe_Departamentu")
        base = ("view_employeerequest", "change_employeerequest", "view_requestapproval")
        for group, permissions in (
            (cls.members, base + ("add_employeerequest",)),
            (cls.staff, base),
            (cls.directors, base + ("change_requestapproval",)),
            (cls.xefes, base + ("change_requestapproval",)),
        ):
            group.permissions.add(*Permission.objects.filter(
                content_type__app_label="employee_requests", codename__in=permissions,
            ))

        department = Department.objects.create(office=cls.branch, department_code="R", department_name="Routing")
        other_department = Department.objects.create(office=cls.branch, department_code="T", department_name="Other department")
        foreign_department = Department.objects.create(office=other_branch, department_code="S", department_name="Foreign")
        cls.employee, cls.assignment = cls.make_account("employee", cls.members, department)
        cls.hr, _ = cls.make_account("hr", cls.staff, department)
        cls.xefe, _ = cls.make_account("xefe", cls.xefes, department)
        cls.other_xefe, _ = cls.make_account("other_xefe", cls.xefes, other_department)
        cls.director, _ = cls.make_account("director", cls.directors, other_department)
        cls.foreign_director, _ = cls.make_account("foreign_director", cls.directors, foreign_department)
        cls.foreign_hr, _ = cls.make_account("foreign_hr", cls.staff, foreign_department)
        cls.leave = LeaveType.objects.create(code="WFL", name="Workflow leave", tracks_balance=True)

    @classmethod
    def make_account(cls, username, group, department):
        user = get_user_model().objects.create_user(username=username)
        user.groups.add(group)
        employee = Employee.objects.create(
            employee_id=username, full_name=username, employment_status=Employee.EmploymentStatus.ACTIVE,
        )
        UserEmployeeLink.objects.create(user=user, employee=employee)
        position = Position.objects.create(
            office=department.office, department=department, position_code=username,
            position_title=username, is_management=True,
        )
        assignment = EmployeeAssignment.objects.create(
            employee=employee, position=position, start_date=cls.day - timedelta(days=90),
            is_primary=True, assignment_type=EmployeeAssignment.AssignmentType.PRIMARY, assigned_by=user,
        )
        return user, assignment

    def setUp(self):
        self.shift = Shift.objects.create(office=self.branch, name="Work", start_time=time(8), end_time=time(17))

    def at(self, day, hour, minute=0):
        return timezone.make_aware(datetime.combine(day, time(hour, minute)))

    def make_schedule(self, day):
        return EmployeeSchedule.objects.create(
            employee_assignment=self.assignment, shift=self.shift, work_date=day,
            scheduled_start_at=self.at(day, 8), scheduled_end_at=self.at(day, 17),
            status=EmployeeSchedule.Status.SCHEDULED,
        )

    def url(self, name, *args):
        return reverse("employee_requests:" + name, args=args)

    def submit(self, kind, day, **fields):
        self.client.force_login(self.employee)
        return self.client.post(self.url("request-create"), {
            "employee_assignment": self.assignment.pk, "request_type": kind,
            "start_date": day, "end_date": day, "reason": "Workflow test", **fields,
        })

    def process(self, record, *, actor=None):
        self.client.force_login(actor or self.hr)
        response = self.client.get(self.url("request-process-preview", record.pk))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["preview"].can_apply, response.context["preview"].block_reason)
        self.assertTrue(response.context["can_confirm"])
        data = {"confirm": "1", "fingerprint": response.context["preview"].fingerprint}
        for _ in range(2):
            self.assertRedirects(
                self.client.post(self.url("request-process-result", record.pk), data),
                self.url("request-detail", record.pk), fetch_redirect_response=False,
            )
        record.refresh_from_db()
        self.assertEqual(record.schedule_processed_by, actor or self.hr)

    def test_leave_and_trip_follow_xefe_director_staff_hr_chain(self):
        types = EmployeeRequest.RequestType
        for index, kind in enumerate((types.LEAVE, types.BUSINESS_TRIP)):
            for rejected in (False, True):
                with self.subTest(kind=kind, rejected=rejected):
                    day = self.day - timedelta(days=index * 2 + int(rejected))
                    schedule = self.make_schedule(day)
                    fields = (
                        {"leave_type": self.leave.pk, "duration_type": "full_day"}
                        if kind == types.LEAVE else {"travel_destination": "Baucau"}
                    )
                    response = self.submit(kind, day, **fields)
                    self.assertEqual(response.status_code, 302)
                    record = EmployeeRequest.objects.get(start_date=day)
                    step = record.approval_steps.get()
                    self.assertEqual(step.approver, self.xefe)
                    self.assertTrue(record.notifications.filter(recipient_user=self.xefe).exists())
                    self.client.force_login(self.xefe)
                    self.assertContains(self.client.get(self.url("approval-detail", step.pk)), "Forward to Director")
                    self.assertEqual(self.client.post(self.url("approval-forward", step.pk)).status_code, 302)
                    decision = record.approval_steps.get(step_number=2)
                    self.assertEqual(decision.approver, self.director)
                    self.assertTrue(record.notifications.filter(recipient_user=self.director).exists())
                    self.client.force_login(self.director)
                    self.assertContains(self.client.get(self.url("approval-detail", decision.pk)), "Director decision")
                    outcome = "rejected" if rejected else "approved"
                    self.assertEqual(self.client.post(self.url("approval-decision", decision.pk, outcome)).status_code, 302)
                    record.refresh_from_db()
                    self.assertEqual(record.status, outcome)
                    self.assertFalse(AttendanceRecord.objects.filter(schedule=schedule).exists())
                    self.assertTrue(record.notifications.filter(
                        recipient_user=self.employee, notification_type=f"request_{outcome}",
                    ).exists())
                    if not rejected:
                        self.assertTrue(record.notifications.filter(recipient_user=self.hr).exists())
                        self.process(record)
                    schedule.refresh_from_db()
                    self.assertEqual(schedule.status, "cancelled" if kind == types.LEAVE and not rejected else "scheduled")
                    if kind == types.BUSINESS_TRIP:
                        self.assertIsNone(record.leave_type_id)
                        self.assertEqual(record.travel_destination, "Baucau")
        self.assertEqual(AttendanceRecord.objects.get(leave_request__isnull=False).leave_type, self.leave)
        self.assertFalse(AttendanceEvent.objects.exists())

    def approved_leave(self, first, last=None, **fields):
        defaults = {
            "request_number": f"LEAVE-{EmployeeRequest.objects.count() + 1}",
            "employee_assignment": self.assignment, "branch": self.branch, "submitted_by": self.employee,
            "request_type": EmployeeRequest.RequestType.LEAVE, "leave_type": self.leave,
            "start_date": first, "end_date": last or first, "status": EmployeeRequest.Status.APPROVED,
        }
        return EmployeeRequest.objects.create(**(defaults | fields))

    def pending_legacy_request(self, day, kind, **fields):
        record = self.approved_leave(
            day, request_type=kind, leave_type=None, status=EmployeeRequest.Status.PENDING,
            workflow_stage=EmployeeRequest.STAFF_HR_REVIEW, **fields,
        )
        RequestApproval.objects.create(request=record, approver=self.hr, step_number=1)
        return record

    def test_submission_choices_and_account_eligibility(self):
        create = self.url("request-create")
        listing = self.url("request-all")
        self.client.force_login(self.employee)
        page = self.client.get(create)
        self.assertEqual(list(page.context["form"].fields["request_type"].choices), [
            ("leave", "Leave"), ("business_trip", "Business trip"),
        ])
        self.assertNotContains(page, 'name="request_category"')
        for kind in EmployeeRequest.DIRECT_HR_TYPES:
            with self.subTest(kind=kind):
                response = self.submit(kind, self.day, request_category="attendance", duration_type="full_day")
                self.assertEqual(response.status_code, 200)
                errors = response.context["form"].errors.as_data()["request_type"]
                self.assertIn("invalid_choice", [error.code for error in errors])
        self.assertFalse(EmployeeRequest.objects.exists())
        self.assertFalse(RequestApproval.objects.exists())

        view = Permission.objects.get(codename="view_employeerequest")
        add = Permission.objects.get(codename="add_employeerequest")
        sibling = get_user_model().objects.create_user(username="sibling")
        missing_profile = get_user_model().objects.create_user(username="missing-profile")
        alias = Group.objects.create(name="Employees")
        sibling.groups.add(alias)
        sibling.user_permissions.add(view)
        UserEmployeeLink.objects.create(user=sibling, employee=self.assignment.employee)
        missing_profile.groups.add(self.members)
        for user in (self.xefe, self.director, self.hr, sibling, missing_profile):
            if user != sibling:
                user.user_permissions.add(add)
            self.client.force_login(user)
            self.assertNotContains(self.client.get(listing), f'href="{create}"')
            self.assertEqual(self.client.get(create).status_code, 403)
            self.assertEqual(self.client.post(create, {"request_type": "leave"}).status_code, 403)
        sibling.user_permissions.add(add)
        self.client.force_login(sibling)
        self.assertContains(self.client.get(listing), f'href="{create}"')
        self.assertEqual(self.client.get(create).status_code, 200)

        admin = get_user_model().objects.create_superuser(username="request-admin")
        self.client.force_login(admin)
        self.assertEqual(self.client.get(create).status_code, 403)
        self.assertEqual(self.client.post(reverse("admin:employee_requests_employeerequest_add"), {
            "request_type": "attendance_correction",
        }).status_code, 403)

    def test_all_leave_categories_follow_the_shared_workflow(self):
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media))
        admin = get_user_model().objects.create_superuser(username="leave-config-admin")
        for offset, (category, _) in enumerate(LeaveType.Category.choices, 1):
            with self.subTest(category=category):
                code = f"CATEGORY-{offset}"
                name = f"Configured Leave {offset}"
                self.client.force_login(admin)
                response = self.client.post(self.url("leave-type-create"), {
                    "code": code, "name": name, "category": category,
                    "basis": LeaveType.Basis.COMPANY_POLICY, "paid_status": LeaveType.PaidStatus.PAID,
                    "unit": LeaveType.Unit.DAYS, "is_active": "on",
                    "requires_attachment": "on" if offset == 1 else "",
                })
                self.assertEqual(response.status_code, 302)
                leave_type = LeaveType.objects.get(code=code)
                self.assertEqual(leave_type.category, category)
                day = self.day - timedelta(days=offset)
                schedule = self.make_schedule(day)
                data = {"leave_type": leave_type.pk, "duration_type": "full_day"}
                if leave_type.requires_attachment:
                    response = self.submit(EmployeeRequest.RequestType.LEAVE, day, **data)
                    self.assertFormError(response.context["form"], "attachment", "This leave type requires a supporting attachment.")
                    data["attachment"] = SimpleUploadedFile("evidence.pdf", b"%PDF-1.4")
                self.assertEqual(self.submit(EmployeeRequest.RequestType.LEAVE, day, **data).status_code, 302)
                record = EmployeeRequest.objects.get(leave_type=leave_type)
                task = record.approval_steps.get(approver=self.xefe, step_number=1)
                self.client.force_login(self.xefe)
                self.assertEqual(self.client.post(self.url("approval-forward", task.pk)).status_code, 302)
                task = record.approval_steps.get(approver=self.director, step_number=2)
                self.client.force_login(self.director)
                self.assertEqual(self.client.post(self.url("approval-decision", task.pk, "approved")).status_code, 302)
                self.assertFalse(AttendanceRecord.objects.filter(schedule=schedule).exists())
                self.process(record)
                schedule.refresh_from_db()
                attendance = AttendanceRecord.objects.get(schedule=schedule)
                self.assertEqual((schedule.schedule_status_label, attendance.completeness_label), (name, name))
                self.assertEqual(attendance.leave_type_code, code)

    def test_schedule_status_names_require_processed_leave_attribution(self):
        annual_type = LeaveType.objects.create(code="ANL-LEAVE", name="Annual Leave")
        new_type = LeaveType.objects.create(code="STUDY", name="Study Leave")
        annual = self.make_schedule(self.day - timedelta(days=4))
        study = self.make_schedule(self.day - timedelta(days=3))
        ordinary = self.make_schedule(self.day - timedelta(days=2))
        ordinary.status = EmployeeSchedule.Status.CANCELLED
        ordinary.save(update_fields=["status"])
        published = self.make_schedule(self.day - timedelta(days=1))
        self.process(self.approved_leave(annual.work_date, leave_type=annual_type))
        self.process(self.approved_leave(study.work_date, leave_type=new_type))
        annual_type.name = "Renamed after processing"
        annual_type.save(update_fields=["name"])
        self.approved_leave(ordinary.work_date, status=EmployeeRequest.Status.PENDING)
        self.approved_leave(published.work_date)
        self.approved_trip(ordinary.work_date, schedule_processed_at=timezone.now())

        permission = Permission.objects.get(content_type__app_label="attendance", codename="view_employeeschedule")
        for user in (self.hr, self.foreign_hr, self.other_xefe):
            user.user_permissions.add(permission)
        list_url = reverse("attendance:schedule-list")
        self.client.force_login(self.hr)
        page = self.client.get(list_url)
        for schedule, label in ((annual, "Annual Leave"), (study, "Study Leave"),
                                (ordinary, "Cancelled"), (published, "Published")):
            detail_url = reverse("attendance:schedule-detail", args=[schedule.pk])
            with self.subTest(schedule=schedule.pk):
                row = next(row for row in page.context["table_rows"] if row["url"] == detail_url)
                self.assertEqual(row["cells"][-1], label)
                self.assertContains(page, f">{label}<")
                detail = self.client.get(detail_url)
                self.assertEqual(dict(detail.context["plan_rows"])["Schedule status"], label)
                self.assertContains(detail, f">{label}<")
        with self.assertNumQueries(0):
            self.assertEqual({schedule.schedule_status_label for schedule in page.context["items"]},
                             {"Annual Leave", "Study Leave", "Cancelled", "Published"})
        annual.refresh_from_db()
        self.assertEqual(annual.status, EmployeeSchedule.Status.CANCELLED)
        for user in (self.foreign_hr, self.other_xefe):
            self.client.force_login(user)
            self.assertNotContains(self.client.get(list_url), "Annual Leave")
            self.assertEqual(self.client.get(reverse("attendance:schedule-detail", args=[annual.pk])).status_code, 404)

    def test_leave_reports_snapshot_and_finalizer_in_both_orders(self):
        first = self.day.replace(day=1) - timedelta(days=8)
        AttendancePolicy.objects.create(
            office=self.branch, policy_name="Closing", effective_from=first, closing_after_end_minutes=60,
        )
        regular = self.make_schedule(first)
        night = self.make_schedule(first + timedelta(days=2))
        night.scheduled_end_at = self.at(night.work_date + timedelta(days=1), 6)
        night.save(update_fields=["scheduled_end_at"])
        holiday_schedule = self.make_schedule(first + timedelta(days=3))
        holiday_schedule.cancelled_by_holiday = Holiday.objects.create(
            office=self.branch, name="Closed", start_date=holiday_schedule.work_date, end_date=holiday_schedule.work_date,
        )
        holiday_schedule.status = EmployeeSchedule.Status.CANCELLED
        holiday_schedule.save()
        rest_schedule = self.make_schedule(first + timedelta(days=4))
        rest = AttendanceRecord.objects.create(schedule=rest_schedule, status=AttendanceRecord.Status.REST_DAY)
        annual = LeaveType.objects.create(code="ANL-LEAVE", name="Annual Leave")
        request = self.approved_leave(first, rest_schedule.work_date, leave_type=annual)
        _, other_assignment = self.make_account("uninvolved", self.members, self.assignment.position.department)
        other_employee_schedule = EmployeeSchedule.objects.create(
            employee_assignment=other_assignment, shift=self.shift, work_date=night.work_date,
            scheduled_start_at=self.at(night.work_date, 8), scheduled_end_at=self.at(night.work_date, 17),
        )
        self.assertEqual(mark_incomplete_sessions(now=self.at(self.day, 12), start_date=first, end_date=first), 1)
        failed = FaceVerificationLog.objects.create(
            attempted_employee=self.assignment.employee, schedule=regular, occurred_at=self.at(first, 9),
            event_type=FaceVerificationLog.EventType.CHECK_IN, match_result=FaceVerificationLog.MatchResult.NOT_MATCHED,
        )
        self.process(request)
        self.assertFalse(AttendanceRecord.objects.filter(schedule=other_employee_schedule).exists())
        self.assertEqual(mark_incomplete_sessions(now=self.at(self.day, 12)), 1)
        self.assertEqual(AttendanceRecord.objects.get(schedule=other_employee_schedule).status, "absent")
        self.assertEqual(mark_incomplete_sessions(now=self.at(self.day, 12)), 0)
        rest.refresh_from_db()
        self.assertEqual(rest.status, AttendanceRecord.Status.REST_DAY)
        self.assertIsNone(rest.leave_request_id)
        records = AttendanceRecord.objects.filter(leave_request=request)
        self.assertEqual(set(records.values_list("schedule_id", flat=True)), {regular.pk, night.pk})
        self.assertEqual(records.filter(
            status="on_leave", leave_type=annual, leave_type_code="ANL-LEAVE",
            first_check_in_at__isnull=True, last_check_out_at__isnull=True, total_work_minutes=0,
        ).count(), 2)
        self.assertTrue(FaceVerificationLog.objects.filter(pk=failed.pk).exists())
        self.assertFalse(AttendanceEvent.objects.exists())
        audit = AuditLog.objects.get(entity_type="EmployeeRequest", object_id=str(request.pk))
        self.assertEqual(
            {r["schedule_id"]: r["previous_attendance_status"] for r in audit.after_data["results"]},
            {regular.pk: "absent", night.pk: None},
        )
        annual.name = "Renamed"
        annual.is_active = False
        annual.save()
        with self.assertRaises(ProtectedError):
            annual.delete()
        with self.assertRaises(ProtectedError):
            request.delete()

        self.hr.user_permissions.add(Permission.objects.get(codename="view_attendancerecord"))
        self.foreign_hr.user_permissions.add(Permission.objects.get(codename="view_attendancerecord"))
        params = {"start_date": first, "end_date": rest_schedule.work_date, "status": "on_leave"}
        report = reverse("attendance:report-daily")
        self.assertContains(self.client.get(report, params), "Annual Leave", count=2)
        self.assertNotContains(
            self.client.get(report, {"start_date": first, "end_date": rest_schedule.work_date, "present": "true"}),
            "Annual Leave",
        )
        self.assertContains(self.client.get(reverse("attendance:history"), params), "Annual Leave", count=2)
        detail = reverse("attendance:record-detail", args=[records.get(schedule=regular).pk])
        self.assertContains(self.client.get(detail), "ANL-LEAVE")
        csv_response = self.client.get(report, {**params, "export": "csv"})
        self.assertEqual(csv_response.status_code, 200)
        self.assertEqual(sum("Annual Leave" in row for row in csv.reader(StringIO(csv_response.content.decode("utf-8-sig")))), 2)
        xlsx_response = self.client.get(report, {**params, "export": "xlsx"})
        workbook = load_workbook(BytesIO(xlsx_response.content), read_only=True)
        try:
            self.assertEqual(sum("Annual Leave" in row for row in workbook.active.values), 2)
        finally:
            workbook.close()
        aggregate = self.client.get(reverse("attendance:report-offices"), params)
        self.assertIn("On leave", aggregate.context["headers"])
        self.assertEqual(aggregate.context["rows"][0][2:], (2, 0, 0, 0, 2, 0, None, 0, 0))
        self.client.force_login(self.employee)
        with patch("core.views.timezone.localdate", return_value=night.work_date):
            dashboard = self.client.get(reverse("dashboard"))
            self.assertContains(dashboard, "Annual Leave")
            self.assertEqual(dashboard.context["month_on_leave"], 2)
            self.assertEqual(dashboard.context["month_total"], 0)
        self.client.force_login(self.foreign_hr)
        self.assertNotContains(self.client.get(report, params), "Annual Leave")
        self.assertEqual(self.client.get(detail).status_code, 404)

    def approved_trip(self, first, last=None, **fields):
        return self.approved_leave(
            first, last, request_type=EmployeeRequest.RequestType.BUSINESS_TRIP,
            leave_type=None, travel_destination="Baucau", **fields,
        )

    def test_explicit_timing_correction_preserves_processed_leave_and_exempts_optional_trip(self):
        day = self.day - timedelta(days=7)
        schedule = self.make_schedule(day)
        EmployeeSchedule.objects.filter(pk=schedule.pk).update(
            scheduled_start_at=self.at(day, 8, 30),
            scheduled_end_at=self.at(day, 17, 30),
            scheduled_break_start_at=self.at(day, 12),
            scheduled_break_end_at=self.at(day, 14),
        )
        annual = LeaveType.objects.create(code="CORRECT-ANNUAL", name="Annual Leave")
        leave_request = self.approved_leave(day, day, leave_type=annual)
        self.process(leave_request)
        record_before = AttendanceRecord.objects.filter(schedule=schedule).values().get()
        request_before = EmployeeRequest.objects.filter(pk=leave_request.pk).values().get()
        schedule.refresh_from_db()
        self.assertEqual(schedule.scheduled_work_minutes, 420)
        url = reverse("attendance:schedule-timing-correction", args=[schedule.pk])
        self.client.force_login(self.hr)
        self.assertEqual(self.client.get(url).status_code, 403)
        admin = get_user_model().objects.create_superuser(username="verified-timing-correction")
        self.client.force_login(admin)
        data = {"start_time": "08:30", "end_time": "17:30", "break_start_time": "12:00",
                "break_end_time": "13:00", "reason": "Correct confirmed planned break."}
        preview = self.client.post(url, {**data, "action": "save"})
        self.assertContains(preview, "Expected 480 min")
        self.assertContains(preview, "Annual Leave")
        schedule.refresh_from_db()
        self.assertEqual(schedule.scheduled_work_minutes, 420)
        response = self.client.post(url, {**data, "action": "save", "schedule_preview_token": preview.context["schedule_preview_token"]})
        self.assertRedirects(response, reverse("attendance:schedule-detail", args=[schedule.pk]))
        schedule.refresh_from_db()
        self.assertEqual(schedule.scheduled_work_minutes, 480)
        self.assertTrue(schedule.timing_override)
        self.assertEqual(AttendanceRecord.objects.filter(schedule=schedule).values().get(), record_before)
        self.assertEqual(EmployeeRequest.objects.filter(pk=leave_request.pk).values().get(), request_before)
        self.assertTrue(AuditLog.objects.filter(entity_type="EmployeeSchedule", object_id=str(schedule.pk),
                                                reason=data["reason"]).exists())

        trip_day = day + timedelta(days=1)
        trip_schedule = self.make_schedule(trip_day)
        EmployeeSchedule.objects.filter(pk=trip_schedule.pk).update(
            scheduled_break_start_at=self.at(trip_day, 12), scheduled_break_end_at=self.at(trip_day, 13),
        )
        trip = self.approved_trip(trip_day, trip_day)
        self.process(trip)
        trip_record = AttendanceRecord.objects.get(schedule=trip_schedule)
        for event, hour in (("check_in", 9), ("break_start", 12), ("break_end", 13), ("check_out", 16)):
            AttendanceEvent.objects.create(attendance_record=trip_record, event_type=event, source="system",
                                           occurred_at=self.at(trip_day, hour))
        self.assertIsNotNone(trip_record.punch_facts.final_minutes)
        self.assertIsNone(trip_record.duration_difference)
        self.client.force_login(admin)
        report = self.client.get(reverse("attendance:report-daily"), {"start_date": day, "end_date": trip_day})
        expected = report.context["headers"].index("Expected Hours")
        difference = report.context["headers"].index("Duration Difference")
        self.assertTrue(all(row[expected] == "8:00" and row[difference] == "" for row in report.context["rows"]))

    def test_trip_preview_processing_reports_and_finalization(self):
        day = self.day - timedelta(days=7)
        AttendancePolicy.objects.create(
            office=self.branch, policy_name="Trip closing", effective_from=day,
            closing_after_end_minutes=30,
        )
        automatic = self.make_schedule(day)
        overnight = self.make_schedule(day + timedelta(days=1))
        overnight.scheduled_end_at = self.at(day + timedelta(days=2), 6)
        overnight.save(update_fields=["scheduled_end_at"])
        rest = self.make_schedule(day + timedelta(days=2))
        AttendanceRecord.objects.create(schedule=rest, status=AttendanceRecord.Status.REST_DAY)
        missing = day + timedelta(days=3)
        outside = self.make_schedule(day + timedelta(days=4))
        trip = self.approved_trip(day, missing)
        now = self.at(self.day, 12)
        self.assertEqual(mark_incomplete_sessions(now=now, start_date=day, end_date=day), 1)
        self.assertEqual(automatic.attendance_record.status, AttendanceRecord.Status.ABSENT)

        self.client.force_login(self.hr)
        preview = self.client.get(self.url("request-process-preview", trip.pk))
        self.assertContains(preview, ">Record Business Trip</span>", count=2)
        self.assertContains(preview, "Non-working schedule")
        self.assertContains(preview, "Missing schedule")
        self.assertEqual(preview.context["preview"].affected_ids, [automatic.pk, overnight.pk])
        with patch("employee_requests.schedule_processing.log_action", side_effect=RuntimeError("audit failed")):
            with self.assertRaisesRegex(RuntimeError, "audit failed"):
                apply_schedule_processing(trip, actor_user=self.hr, office=self.branch)
        trip.refresh_from_db()
        self.assertIsNone(trip.schedule_processed_at)
        self.assertFalse(AttendanceRecord.objects.filter(business_trip_request=trip).exists())

        self.process(trip)
        self.assertEqual(mark_incomplete_sessions(now=now), 1)
        self.assertEqual(mark_incomplete_sessions(now=now), 0)
        self.assertEqual(outside.attendance_record.status, AttendanceRecord.Status.ABSENT)
        records = trip.processed_business_trip_attendance.all()
        self.assertEqual(records.count(), 2)
        self.assertFalse(records.exclude(status="scheduled", total_work_minutes=0, approved_overtime_minutes=0).exists())
        self.assertFalse(AttendanceEvent.objects.exists())
        self.assertFalse(FaceVerificationLog.objects.exists())
        audit = AuditLog.objects.get(entity_type="EmployeeRequest", object_id=str(trip.pk))
        self.assertEqual(audit.after_data["results"][0]["previous_attendance_status"], "absent")
        with self.assertRaises(ProtectedError):
            trip.delete()
        with self.assertRaises(ProtectedError):
            overnight.delete()

        for user in (self.hr, self.foreign_hr):
            user.user_permissions.add(*Permission.objects.filter(
                content_type__app_label="attendance",
                codename__in=("view_attendancerecord", "view_employeeschedule"),
            ))
        self.client.force_login(self.hr)
        params = {"start_date": day, "end_date": missing, "status": "business_trip"}
        for route in ("history", "report-daily", "report-monthly"):
            response = self.client.get(reverse(f"attendance:{route}"), params)
            self.assertContains(response, "Business Trip")
        report_rows = response.context["rows"]
        report_headers = response.context["headers"]
        for row in report_rows:
            self.assertIsNone(row[report_headers.index("Work Hours")])
            self.assertEqual(row[report_headers.index("Duration Calculation")], "Unavailable")
            self.assertEqual(row[report_headers.index("Duration Difference")], "")
        schedule_list = self.client.get(reverse("attendance:schedule-list"), {"duty": "True"})
        self.assertContains(schedule_list, "Business Trip (Published)", count=2)
        daily = reverse("attendance:report-daily")
        response = self.client.get(daily, {**params, "export": "csv"})
        self.assertEqual(sum("Business Trip" in row for row in csv.reader(StringIO(response.content.decode("utf-8-sig")))), 2)
        response = self.client.get(daily, {**params, "export": "xlsx"})
        workbook = load_workbook(BytesIO(response.content), read_only=True)
        try:
            self.assertEqual(sum("Business Trip" in row for row in workbook.active.values), 2)
        finally:
            workbook.close()
        employee_report = self.client.get(reverse("attendance:report-employees"), params)
        headers = employee_report.context["headers"]
        self.assertEqual(employee_report.context["rows"][0][headers.index("Business Trip")], 2)
        self.client.force_login(self.foreign_hr)
        self.assertEqual(self.client.get(daily, params).context["result_count"], 0)
        self.assertEqual(self.client.get(reverse("attendance:record-detail", args=[records.first().pk])).status_code, 404)
        self.assertEqual(self.client.get(self.url("request-process-preview", trip.pk)).status_code, 404)
        self.assertEqual(self.client.post(self.url("request-process-result", trip.pk), {"confirm": "1"}).status_code, 404)

    def test_trip_conflicts_and_historical_processing(self):
        day = self.day - timedelta(days=5)
        schedule = self.make_schedule(day)
        trip = self.approved_trip(day, duration_type=EmployeeRequest.DurationType.HALF_DAY)
        self.assertIn("full-day", build_schedule_processing_preview(trip).block_reason)
        trip.duration_type = EmployeeRequest.DurationType.FULL_DAY
        trip.save()
        historical = self.approved_trip(day, schedule_processed_at=timezone.now())
        _, state, _ = apply_schedule_processing(historical, actor_user=self.hr, office=self.branch)
        self.assertEqual(state, "already_processed")
        self.assertFalse(AttendanceRecord.objects.exists())
        record = AttendanceRecord.objects.create(
            schedule=schedule, status=AttendanceRecord.Status.ABSENT, remarks="Manually classified",
        )
        self.assertIn("automatic no-show", build_schedule_processing_preview(trip).targets[0].reason)
        record.status = AttendanceRecord.Status.PRESENT
        record.remarks = ""
        record.review_status = AttendanceRecord.ReviewStatus.APPROVED
        record.save()
        self.assertIn("review decision", build_schedule_processing_preview(trip).targets[0].reason)
        record.review_status = AttendanceRecord.ReviewStatus.NOT_REQUIRED
        record.save()
        AttendanceEvent.objects.create(
            attendance_record=record, event_type=AttendanceEvent.EventType.CORRECTION,
            source=AttendanceEvent.Source.APPROVED_CORRECTION, occurred_at=self.at(day, 8),
        )
        self.assertIn("approved correction", build_schedule_processing_preview(trip).targets[0].reason)
        record.events.all().delete()
        record.status = AttendanceRecord.Status.SCHEDULED
        record.save()
        self.process(trip)
        overlap = self.approved_trip(day)
        self.assertIn("already has processed", build_schedule_processing_preview(overlap).targets[0].reason)
        self.assertFalse(build_schedule_processing_preview(self.approved_leave(day)).can_apply)

    def test_leave_conflicts_partial_and_rollback(self):
        first = self.day - timedelta(days=3)
        first_schedule = self.make_schedule(first)
        other_schedule = self.make_schedule(first + timedelta(days=1))
        for status in (EmployeeRequest.Status.PENDING, EmployeeRequest.Status.REJECTED):
            inactive_request = self.approved_leave(first, status=status)
            self.assertFalse(build_schedule_processing_preview(inactive_request).can_apply)
            with self.assertRaisesRegex(ValueError, "Only approved"):
                apply_schedule_processing(inactive_request, actor_user=self.hr, office=self.branch)
        for duration in (EmployeeRequest.DurationType.HALF_DAY, EmployeeRequest.DurationType.HOURLY):
            partial = self.approved_leave(first, duration_type=duration)
            self.assertIn("without a verified target interval", build_schedule_processing_preview(partial).block_reason)
            self.assertFalse(AttendanceRecord.objects.exists())
        request = self.approved_leave(first, other_schedule.work_date)
        reviewed = AttendanceRecord.objects.create(
            schedule=other_schedule, status="absent", review_status="approved", reviewed_by=self.hr,
        )
        for partial in EmployeeRequest.objects.filter(duration_type__in=("half_day", "hourly")):
            with self.assertRaisesRegex(ValueError, "verified target interval"):
                apply_schedule_processing(partial, actor_user=self.hr, office=self.branch)
        self.assertIn("review", build_schedule_processing_preview(request).block_reason)
        reviewed.review_status = "not_required"
        reviewed.reviewed_by = None
        reviewed.status = "scheduled"
        reviewed.first_check_in_at = self.at(other_schedule.work_date, 8)
        reviewed.save()
        self.assertIn("punches", build_schedule_processing_preview(request).block_reason)
        reviewed.refresh_from_db()
        self.assertIsNotNone(reviewed.first_check_in_at)
        reviewed.first_check_in_at = None
        reviewed.save()
        event = AttendanceEvent.objects.create(
            attendance_record=reviewed, event_type=AttendanceEvent.EventType.CORRECTION,
            occurred_at=self.at(other_schedule.work_date, 8), source=AttendanceEvent.Source.APPROVED_CORRECTION,
        )
        self.assertIn("corrections", build_schedule_processing_preview(request).block_reason)
        self.assertTrue(AttendanceEvent.objects.filter(pk=event.pk).exists())
        self.assertFalse(AttendanceRecord.objects.filter(schedule=first_schedule).exists())
        event.delete()
        reviewed.delete()
        with patch("employee_requests.schedule_processing.log_action", side_effect=RuntimeError("audit failure")):
            with self.assertRaisesRegex(RuntimeError, "audit failure"):
                apply_schedule_processing(request, actor_user=self.hr, office=self.branch)
        request.refresh_from_db()
        first_schedule.refresh_from_db()
        self.assertIsNone(request.schedule_processed_at)
        self.assertEqual(first_schedule.status, EmployeeSchedule.Status.SCHEDULED)
        self.assertFalse(AttendanceRecord.objects.exists())
        custom = LeaveType.objects.create(code="COMMUNITY", name="Community Service Leave")
        request.leave_type = custom
        request.save()
        self.process(request)
        self.assertEqual(AttendanceRecord.objects.filter(
            leave_request=request, leave_type=custom, leave_type_name=custom.name,
        ).count(), 2)
        overlapping = self.approved_leave(first)
        self.assertFalse(build_schedule_processing_preview(overlapping).can_apply)
        self.assertEqual(AttendanceRecord.objects.filter(leave_request=request).count(), 2)

    def test_direct_hr_routes_effects_and_rejections(self):
        types = EmployeeRequest.RequestType
        for index, kind in enumerate(sorted(EmployeeRequest.DIRECT_HR_TYPES)):
            for rejected in (False, True):
                with self.subTest(kind=kind, rejected=rejected):
                    day = self.day - timedelta(days=index * 2 + int(rejected))
                    schedule = self.make_schedule(day)
                    absent = kind == types.ABSENCE_PERMISSION
                    first = None if absent else self.at(day, 8, 20)
                    last = None if absent else self.at(day, 18)
                    attendance = AttendanceRecord.objects.create(
                        schedule=schedule, status="absent" if absent else "late",
                        first_check_in_at=first, last_check_out_at=last,
                        late_minutes=0 if absent else 20,
                        early_leave_minutes=30 if kind == types.EARLY_DEPARTURE else 0,
                        remarks="Original evidence",
                    )
                    if first:
                        original = AttendanceEvent.objects.create(
                            attendance_record=attendance, event_type="check_in",
                            source="authorized_import", occurred_at=first,
                        )
                    fields = {}
                    if kind == types.ATTENDANCE_CORRECTION:
                        fields = {"attendance_record": attendance, "requested_check_in_at": self.at(day, 7, 55)}
                    elif kind == types.OVERTIME:
                        fields = {
                            "attendance_record": attendance, "requested_check_in_at": self.at(day, 17),
                            "requested_check_out_at": self.at(day, 18),
                        }
                    elif absent:
                        fields = {"duration_type": "full_day"}
                    record = self.pending_legacy_request(day, kind, **fields)
                    task = record.approval_steps.get()
                    self.assertEqual(task.approver, self.hr)
                    self.assertEqual(record.workflow_stage, EmployeeRequest.STAFF_HR_REVIEW)
                    self.client.force_login(self.hr)
                    self.assertContains(self.client.get(self.url("approval-pending")), record.request_number)
                    self.assertContains(self.client.get(self.url("approval-detail", task.pk)), "Staff HR decision")
                    attendance.refresh_from_db()
                    self.assertEqual(attendance.remarks, "Original evidence")
                    outcome = "rejected" if rejected else "approved"
                    self.assertEqual(self.client.post(self.url("approval-decision", task.pk, outcome)).status_code, 302)
                    record.refresh_from_db()
                    self.assertEqual(record.status, outcome)
                    self.assertTrue(record.notifications.filter(
                        recipient_user=self.employee, notification_type=f"request_{outcome}",
                    ).exists())
                    attendance.refresh_from_db()
                    self.assertEqual(attendance.remarks, "Original evidence")
                    if not rejected:
                        self.process(record)
                    else:
                        self.assertEqual(self.client.get(self.url("request-process-preview", record.pk)).status_code, 404)
                        self.client.post(self.url("request-process-result", record.pk), {"confirm": "1", "fingerprint": "forged"})
                    attendance.refresh_from_db()
                    self.assertEqual((attendance.first_check_in_at, attendance.last_check_out_at), (first, last))
                    if first:
                        original.refresh_from_db()
                        self.assertEqual(original.occurred_at, first)
                    self.assertEqual(attendance.remarks.count(record.request_number), int(not rejected))
                    self.assertEqual(attendance.approved_overtime_minutes, 60 if kind == types.OVERTIME and not rejected else 0)
                    corrections = attendance.events.filter(event_type="correction")
                    if kind == types.ATTENDANCE_CORRECTION and not rejected:
                        event = corrections.get()
                        self.assertIsNone(event.verification_log_id)
                        self.assertEqual(event.source, "approved_correction")
                        self.assertEqual(event.occurred_at, self.at(day, 7, 55))
                    else:
                        self.assertFalse(corrections.exists())

    def test_scope_mutations_and_same_profile(self):
        kind = EmployeeRequest.RequestType.ABSENCE_PERMISSION
        alt = get_user_model().objects.create_user(username="alternate")
        alt.groups.add(self.staff)
        UserEmployeeLink.objects.create(user=alt, employee=self.assignment.employee)
        record = self.pending_legacy_request(self.day, kind, duration_type="full_day")
        task = record.approval_steps.get()
        self.assertFalse(record.approval_steps.filter(approver=alt).exists())

        for user, visible in (
            (self.xefe, True), (self.director, True), (self.other_xefe, False),
            (self.foreign_director, False), (self.foreign_hr, False), (alt, True),
        ):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                detail = self.client.get(self.url("request-detail", record.pk))
                self.assertEqual(detail.status_code, 200 if visible else 404)
                if visible:
                    self.assertNotContains(detail, "Review and decide")
                task.approver = user
                task.save(update_fields=["approver"])
                for endpoint, args in (
                    ("approval-decision", (task.pk, "approved")), ("approval-decision", (task.pk, "rejected")),
                    ("approval-forward", (task.pk,)), ("request-update", (record.pk,)),
                    ("request-cancel", (record.pk,)),
                ):
                    self.assertIn(self.client.post(self.url(endpoint, *args)).status_code, (403, 404))
                record.refresh_from_db()
                self.assertEqual(record.status, "pending")

        record.status = "approved"
        record.save(update_fields=["status"])
        for user in (alt, self.director, self.xefe, self.foreign_hr):
            self.client.force_login(user)
            self.assertIn(self.client.post(self.url("request-process-result", record.pk), {
                "confirm": "1", "fingerprint": "forged",
            }).status_code, (403, 404))
        record.refresh_from_db()
        self.assertIsNone(record.schedule_processed_at)

    def test_validation_and_missing_branch_reviewer(self):
        types = EmployeeRequest.RequestType
        invalid = {
            types.LEAVE: {"duration_type": "full_day"},
            types.BUSINESS_TRIP: {"travel_destination": "  "},
            types.ABSENCE_PERMISSION: {},
            types.ATTENDANCE_CORRECTION: {},
            types.OVERTIME: {},
            types.LATE_ARRIVAL: {"requested_check_in_at": "not-a-time"},
            types.EARLY_DEPARTURE: {"end_date": self.day - timedelta(days=1)},
        }
        for kind, fields in invalid.items():
            with self.subTest(kind=kind):
                response = self.submit(kind, self.day, **fields)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["form"].errors)
        self.xefe.groups.remove(self.xefes)
        similar_name = Group.objects.create(name="HR Reviewer")
        similar_name.permissions.set(self.xefes.permissions.all())
        self.xefe.groups.add(similar_name)
        response = self.submit(types.LEAVE, self.day, duration_type="full_day", leave_type=self.leave.pk)
        self.assertContains(response, "exactly one eligible Xefe")
        self.assertFalse(EmployeeRequest.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_execution_rolls_back_if_audit_fails_and_retry_applies_once(self):
        day = self.day
        attendance = AttendanceRecord.objects.create(
            schedule=self.make_schedule(day), first_check_in_at=self.at(day, 8),
        )
        record = self.pending_legacy_request(
            day, EmployeeRequest.RequestType.ATTENDANCE_CORRECTION,
            attendance_record=attendance, requested_check_in_at=self.at(day, 7, 55),
        )
        task = record.approval_steps.get()
        self.client.force_login(self.hr)
        self.assertEqual(self.client.post(self.url("approval-decision", task.pk, "approved")).status_code, 302)
        preview = self.client.get(self.url("request-process-preview", record.pk)).context["preview"]
        data = {"confirm": "1", "fingerprint": preview.fingerprint}
        with patch("employee_requests.schedule_processing.log_action", side_effect=RuntimeError("audit failed")):
            with self.assertRaisesMessage(RuntimeError, "audit failed"):
                self.client.post(self.url("request-process-result", record.pk), data)
        record.refresh_from_db()
        attendance.refresh_from_db()
        self.assertIsNone(record.schedule_processed_at)
        self.assertEqual(attendance.remarks, "")
        self.assertFalse(attendance.events.exists())
        self.process(record)
        self.assertEqual(attendance.events.count(), 1)
        self.assertEqual(AuditLog.objects.filter(
            entity_type="EmployeeRequest", object_id=str(record.pk), action=AuditLog.Action.UPDATE,
        ).count(), 1)

    def test_correction_can_use_the_next_calendar_date_for_an_overnight_schedule(self):
        day = self.day
        next_day = day + timedelta(days=1)
        schedule = self.make_schedule(day)
        schedule.scheduled_end_at = self.at(next_day, 3)
        schedule.save(update_fields=["scheduled_end_at"])
        attendance = AttendanceRecord.objects.create(
            schedule=schedule, first_check_in_at=self.at(day, 22),
        )
        record = self.pending_legacy_request(day, EmployeeRequest.RequestType.ATTENDANCE_CORRECTION,
                                             attendance_record=attendance)
        form = RequestForm({
            "employee_assignment": self.assignment.pk, "request_type": record.request_type,
            "start_date": day, "end_date": day, "reason": "Legacy correction",
            "attendance_record": attendance.pk, "requested_check_out_at": f"{next_day}T03:00",
        }, instance=record, employee=self.assignment.employee, user=self.employee)
        self.assertTrue(form.is_valid(), form.errors)
