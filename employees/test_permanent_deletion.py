from datetime import date, time, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.db import IntegrityError, connection
from django.db.models import QuerySet
from django.db.models.deletion import ProtectedError
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from attendance.models import (
    AttendanceDevice, AttendanceEvent, AttendancePersistenceFailure, AttendancePolicy,
    AttendanceRecord, EmployeeSchedule, FaceTemplate, FaceVerificationLog, Holiday, Shift,
)
from audittrail.models import AuditLog
from audittrail.services import log_action
from employee_requests.models import ContractExpiryAlert, EmployeeRequest, LeaveType, Notification, RequestApproval
from organization.models import Department, InstitutionProfile, Office, Position

from .models import Employee, EmployeeAssignment, EmployeeCertification, EmployeeFileCleanup, UserEmployeeLink
from .services import permanent_deletion


class EmployeePermanentDeletionTests(TransactionTestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(username="deletion-admin")
        self.employee = Employee.objects.create(
            employee_id="EMP-DELETE", full_name="Example Employee",
            employment_status=Employee.EmploymentStatus.INACTIVE,
        )
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media))
        self.url = reverse("employees:employee-delete-permanently", args=[self.employee.pk])
        self.list_url = reverse("employees:employee-list")
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.admin)

    def preview(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return response.context["preview"]

    def submit(self, preview, employee_id="EMP-DELETE", acknowledge="yes"):
        return self.client.post(self.url, {
            "preview_token": preview["token"],
            "employee_id": employee_id,
            "acknowledge_history": acknowledge,
        }, HTTP_X_CSRFTOKEN=self.client.cookies["csrftoken"].value)

    def face_log(self, **extra):
        return FaceVerificationLog.objects.create(
            event_type="check_in", match_result="matched", occurred_at=timezone.now(), **extra,
        )

    def office_setup(self, *, target_assignment_mode="all"):
        office = Office.objects.create(office_code="DIL", office_name="Dili Office")
        department = Department.objects.create(office=office, department_code="OPS", department_name="Operations")
        position = Position.objects.create(office=office, department=department, position_code="P1", position_title="Example")
        shift = Shift.objects.create(
            office=office, shift_code="DAY", name="Day", start_time=time(9), end_time=time(17),
            target_assignment_mode=target_assignment_mode,
        )
        return office, department, position, shift

    def history(self, employee, position, shift, actor, *, policy=None, leave_type=None):
        start = timezone.now()
        assignment = EmployeeAssignment.objects.create(
            employee=employee, position=position, start_date=date(2025, 1, 1), assigned_by=actor,
        )
        schedule = EmployeeSchedule.objects.create(
            employee_assignment=assignment, shift=shift, work_date=start.date(), assigned_by=actor,
            scheduled_start_at=start, scheduled_end_at=start + timedelta(hours=8),
        )
        attendance = AttendanceRecord.objects.create(schedule=schedule, reviewed_by=actor, attendance_policy=policy)
        request = EmployeeRequest.objects.create(
            employee_assignment=assignment, attendance_record=attendance,
            request_number=f"REQ-{employee.pk}", start_date=start.date(), end_date=start.date(),
            submitted_by=actor, processed_by=actor, schedule_processed_by=actor, leave_type=leave_type,
        )
        return assignment, schedule, attendance, request

    def test_permanent_deletion_removes_processed_leave_and_preserves_leave_type(self):
        _, _, position, shift = self.office_setup()
        leave_type = LeaveType.objects.create(code="DELETE-LEAVE", name="Test Leave")
        _, schedule, attendance, request = self.history(
            self.employee, position, shift, self.admin, leave_type=leave_type,
        )
        EmployeeRequest.objects.filter(pk=request.pk).update(
            request_type=EmployeeRequest.RequestType.LEAVE,
            status=EmployeeRequest.Status.APPROVED,
            schedule_processed_at=timezone.now(),
        )
        AttendanceRecord.objects.filter(pk=attendance.pk).update(
            status=AttendanceRecord.Status.ON_LEAVE,
            leave_request=request,
            leave_type=leave_type,
            leave_type_code=leave_type.code,
            leave_type_name=leave_type.name,
        )

        preview = self.preview()
        self.assertEqual(preview["blockers"], [])
        self.assertEqual(self.submit(preview).status_code, 302)
        for instance in (self.employee, schedule, attendance, request):
            self.assertFalse(type(instance).objects.filter(pk=instance.pk).exists())
        leave_type.refresh_from_db()

    def test_list_action_get_safety_and_csrf(self):
        self.assertContains(self.client.get(self.list_url), self.url)
        log = self.face_log(employee=self.employee)
        self.preview()
        self.assertEqual(self.client.post(self.url, {"employee_id": "EMP-DELETE"}).status_code, 403)
        self.employee.refresh_from_db()
        log.refresh_from_db()
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.DELETE).exists())

    def test_anonymous_it_admin_and_inactive_superuser_are_denied_even_with_csrf(self):
        preview = self.preview()
        it_admin = get_user_model().objects.create_user(username="it-admin")
        group = Group.objects.create(name="IT Admin")
        group.permissions.add(*Permission.objects.filter(
            content_type__app_label="employees", codename__in=["view_employee", "delete_employee"],
        ))
        it_admin.groups.add(group)
        inactive = get_user_model().objects.create_superuser(username="inactive", is_active=False)
        self.client.force_login(it_admin)
        self.assertNotContains(self.client.get(self.list_url), self.url)
        self.client.logout()
        for user in (None, it_admin, inactive):
            with self.subTest(user=user):
                if user:
                    self.client.force_login(user)
                self.client.get(reverse("login"))
                self.assertEqual(self.client.get(self.url).status_code, 403)
                self.assertEqual(self.submit(preview).status_code, 403)
        self.employee.refresh_from_db()

    def test_requires_exact_employee_id_acknowledgement_and_preview(self):
        preview = self.preview()
        self.assertContains(self.submit(preview, "EMP-DELETE "), "Type the exact Employee ID", status_code=400)
        self.assertContains(self.submit(preview, acknowledge=""), "Acknowledge the permanent removal", status_code=400)
        self.assertEqual(self.submit({"token": ""}).status_code, 409)
        self.employee.refresh_from_db()

    def test_verification_attempt_ownership_and_cross_employee_biometric_detachment(self):
        other = Employee.objects.create(employee_id="EMP-OTHER", full_name="Other employee")
        account = get_user_model().objects.create_user(username="attempt-account")
        UserEmployeeLink.objects.create(user=account, employee=self.employee)
        owned = self.face_log(attempted_employee=self.employee, employee=other, actor_account=account)
        retained = self.face_log(attempted_employee=other, employee=self.employee, actor_account=self.admin)
        preview = self.preview()
        self.assertEqual(preview["blockers"], [])
        self.assertEqual(self.submit(preview).status_code, 302)
        self.assertFalse(FaceVerificationLog.objects.filter(pk=owned.pk).exists())
        retained.refresh_from_db()
        self.assertIsNone(retained.employee_id)
        self.assertEqual(retained.match_result, "matched")
        self.assertEqual(retained.attempted_employee, other)
        self.assertEqual(retained.actor_account, self.admin)
        account.refresh_from_db()

    def test_complete_employee_deletion_retains_cross_employee_and_actor_records(self):
        user = get_user_model().objects.create_user(username="shared-account")
        admin_account = get_user_model().objects.create_superuser(username="linked-superuser")
        group = Group.objects.create(name="Example group")
        permission = Permission.objects.get(content_type__app_label="employees", codename="view_employee")
        group.permissions.add(permission)
        user.groups.add(group)
        office, department, position, shift = self.office_setup(target_assignment_mode="specific")
        policy = AttendancePolicy.objects.create(
            office=office, effective_from=date(2025, 1, 1), closing_mode=AttendancePolicy.ClosingMode.END_OF_DAY,
        )
        holiday = Holiday.objects.create(
            office=office, name="Example", start_date=date(2025, 1, 2), end_date=date(2025, 1, 2),
        )
        device = AttendanceDevice.objects.create(office=office, device_code="EXAMPLE", device_name="Example")
        leave_type = LeaveType.objects.create(code="EXAMPLE", name="Example leave")
        self.employee.user = user
        self.employee.photo.save("shared.jpg", ContentFile(b"shared upload"), save=False)
        self.employee.save()
        storage = self.employee.photo.storage
        shared_path = Path(storage.path(self.employee.photo.name))
        institution = InstitutionProfile.objects.create(logo=self.employee.photo.name)
        other = Employee.objects.create(employee_id="EMP-OTHER", full_name="Other Employee", user=user)
        links = [
            UserEmployeeLink.objects.create(employee=self.employee, user=account, is_primary=account == self.admin)
            for account in (self.admin, admin_account, user)
        ]
        assignment, schedule, attendance, request = self.history(
            self.employee, position, shift, self.admin, policy=policy, leave_type=leave_type,
        )
        other_assignment, other_schedule, other_attendance, other_request = self.history(
            other, position, shift, user, policy=policy, leave_type=leave_type,
        )
        shift.target_assignments.add(assignment, other_assignment)
        target = Shift.target_assignments.through.objects.get(employeeassignment=assignment)
        other_request.attendance_record = attendance
        other_request.save(update_fields=["attendance_record"])
        request.attachment.save("attachment.txt", ContentFile(b"exclusive attachment"))
        attachment = Path(storage.path(request.attachment.name))
        approval = RequestApproval.objects.create(request=request, approver=self.admin)
        other_approval = RequestApproval.objects.create(request=other_request, approver=user)
        request_notice = Notification.objects.create(recipient_user=self.admin, request=request)
        alert_notice = Notification.objects.create(recipient_user=self.admin)
        shared_notice = Notification.objects.create(recipient_user=user, request=request)
        other_notice = Notification.objects.create(recipient_user=user, request=other_request)
        generic_notice = Notification.objects.create(recipient_user=user)
        start = timezone.now()
        alert = ContractExpiryAlert.objects.create(
            employee=self.employee, contract_end_date=start.date(), recipient_user=self.admin, notification=alert_notice,
        )
        other_alert = ContractExpiryAlert.objects.create(
            employee=other, contract_end_date=start.date(), recipient_user=user, notification=shared_notice,
        )
        face = self.face_log(employee=self.employee, schedule=schedule, device=device)
        schedule_face = self.face_log(schedule=schedule)
        cross_face = self.face_log(employee=other, schedule=schedule)
        failure = AttendancePersistenceFailure.objects.create(employee=self.employee, schedule=schedule)
        schedule_failure = AttendancePersistenceFailure.objects.create(attendance_record=attendance)
        cross_failure = AttendancePersistenceFailure.objects.create(employee=other, attendance_record=attendance, schedule=schedule)
        event = AttendanceEvent.objects.create(attendance_record=attendance, verification_log=face, occurred_at=start)
        other_event = AttendanceEvent.objects.create(
            attendance_record=other_attendance, verification_log=face, occurred_at=start, created_by_user=user,
        )
        template = FaceTemplate.objects.create(employee=self.employee, encrypted_template=b"synthetic")
        other_template = FaceTemplate.objects.create(employee=other, enrolled_by=user, encrypted_template=b"other")
        certification = EmployeeCertification.objects.create(
            employee=self.employee, certificate_name="Example",
            document_file=ContentFile(b"certificate upload", name="certificate.pdf"),
        )
        document = Path(storage.path(certification.document_file.name))
        previous = log_action(actor_user=user, action=AuditLog.Action.CREATE, entity_type="Employee", object_id=self.employee.pk)
        owned = [
            self.employee, assignment, schedule, attendance, request, approval, request_notice, alert_notice, alert,
            face, schedule_face, failure, schedule_failure, event, template, certification, target, *links,
        ]
        preview = self.preview()
        self.assertEqual(preview["blockers"], [])
        self.assertEqual(sum(dict(preview["rows"]).values()), len(owned))
        self.assertEqual(dict(preview["rows"])["Attendance events"], 1)
        self.assertEqual(dict(preview["rows"])["Login account associations"], 3)
        self.assertEqual(len(preview["files"]), 2)
        self.assertEqual(preview["retained_files"], {"Shared with surviving records": 1})
        self.assertEqual(next(a for a in preview["accounts"] if a["id"] == user.pk)["other_profiles"], 1)
        self.assertTrue(next(a for a in preview["accounts"] if a["id"] == self.admin.pk)["acting"])
        self.assertTrue(next(a for a in preview["accounts"] if a["id"] == admin_account.pk)["superuser"])

        unlink = Path.unlink

        def after_commit(path):
            self.assertFalse(Employee.objects.filter(pk=self.employee.pk).exists())
            self.assertEqual(len(connection.atomic_blocks), 1)  # Only the cleanup task's transaction.
            self.assertEqual(EmployeeFileCleanup.objects.count(), 2)
            self.assertTrue(AuditLog.objects.filter(action=AuditLog.Action.DELETE).exists())
            self.assertIn(path, (attachment, document))
            return unlink(path)

        with patch.object(Path, "unlink", autospec=True, side_effect=after_commit) as remove:
            response = self.submit(preview)
            self.assertRedirects(response, self.list_url)
            self.assertEqual(remove.call_count, 2)
        self.assertEqual(self.submit(preview).status_code, 404)
        for obj in owned:
            self.assertFalse(type(obj).objects.filter(pk=obj.pk).exists(), type(obj).__name__)
        for retained in (
            other, other_assignment, other_schedule, other_attendance, other_request, other_approval,
            other_event, cross_face, cross_failure, other_template, other_alert, other_notice, shared_notice,
            generic_notice, office, department, position, shift, policy, device, holiday, leave_type,
            institution, user, group, permission, self.admin, admin_account, previous,
        ):
            retained.refresh_from_db()
        self.assertEqual(other_request.processed_by, user)
        self.assertEqual(other_approval.approver, user)
        self.assertEqual(other_attendance.reviewed_by, user)
        self.assertEqual(other_event.created_by_user, user)
        self.assertIsNone(other_request.attendance_record_id)
        self.assertIsNone(other_event.verification_log_id)
        self.assertIsNone(cross_face.schedule_id)
        self.assertIsNone(cross_failure.schedule_id)
        self.assertIsNone(cross_failure.attendance_record_id)
        self.assertIsNone(shared_notice.request_id)
        self.assertEqual(other_alert.notification_id, shared_notice.pk)
        self.assertEqual(shift.target_assignment_mode, "specific")
        self.assertEqual(list(shift.target_assignments.all()), [other_assignment])
        self.assertTrue(user.groups.filter(pk=group.pk).exists())
        self.assertTrue(group.permissions.filter(pk=permission.pk).exists())
        self.assertTrue(shared_path.exists())
        self.assertFalse(attachment.exists())
        self.assertFalse(document.exists())
        audit = AuditLog.objects.get(action=AuditLog.Action.DELETE, object_id=str(self.employee.pk))
        self.assertEqual(audit.actor_user, self.admin)
        self.assertEqual(audit.before_data, {"employee_id": "EMP-DELETE"})
        self.assertEqual(dict(audit.after_data["deleted"])["attendance.FaceTemplate"], 1)
        self.assertNotIn("synthetic", str(audit.after_data))
        self.assertNotIn(request.attachment.name, str(audit.after_data))

    def test_stale_preview_detects_replacement_at_same_count(self):
        old = self.face_log(employee=self.employee)
        preview = self.preview()
        old.delete()
        replacement = self.face_log(employee=self.employee)
        response = self.submit(preview)
        self.assertContains(response, "Review this preview", status_code=409)
        replacement.refresh_from_db()
        self.assertRedirects(self.submit(response.context["preview"]), self.list_url)

    def test_external_template_blocks_without_mutation(self):
        self.preview()
        face = FaceTemplate.objects.create(employee=self.employee, provider_reference="external-reference")
        preview = self.preview()
        self.assertTrue(preview["blockers"])
        self.assertContains(self.submit(preview), "External data removal cannot be verified", status_code=409)
        self.employee.refresh_from_db()
        face.refresh_from_db()

    def test_unexpected_protected_dependency_rolls_back_prior_deletes(self):
        face = self.face_log(employee=self.employee)
        preview = self.preview()
        delete = QuerySet.delete

        def unexpected(queryset):
            if queryset.model is Employee:
                raise ProtectedError("synthetic unexpected relation", [self.employee])
            return delete(queryset)

        with patch.object(QuerySet, "delete", autospec=True, side_effect=unexpected):
            self.assertContains(self.submit(preview), "A dependency now blocks deletion", status_code=409)
        self.employee.refresh_from_db()
        face.refresh_from_db()
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.DELETE).exists())

    def test_unmapped_incoming_reference_is_reported_and_preserved(self):
        _, _, position, shift = self.office_setup()
        _, _, attendance, _ = self.history(self.employee, position, shift, self.admin)
        other = Employee.objects.create(employee_id="OTHER", full_name="Other")
        _, _, _, other_request = self.history(other, position, shift, self.admin)
        other_request.attendance_record = attendance
        other_request.save(update_fields=["attendance_record"])
        self.preview()
        with patch.object(permanent_deletion, "DETACH", {}):
            preview = self.preview()
            self.assertContains(self.submit(preview), "EmployeeRequest.attendance_record", status_code=409)
        other_request.refresh_from_db()
        self.employee.refresh_from_db()
        self.assertEqual(other_request.attendance_record_id, attendance.pk)

    def test_audit_failure_rolls_back_complete_plan_and_file_tasks(self):
        _, _, position, shift = self.office_setup()
        history = self.history(self.employee, position, shift, self.admin)
        face = self.face_log(employee=self.employee)
        self.employee.photo.save("owned.jpg", ContentFile(b"owned upload"))
        path = Path(self.employee.photo.path)

        def fail_after_audit(**kwargs):
            self.assertFalse(Employee.objects.filter(pk=self.employee.pk).exists())
            self.assertTrue(EmployeeFileCleanup.objects.filter(status="pending").exists())
            self.assertTrue(path.exists())
            log_action(**kwargs)
            raise IntegrityError("simulated audit failure")

        preview = self.preview()
        with patch("employees.views.log_action", side_effect=fail_after_audit):
            self.assertContains(self.submit(preview), "could not be completed", status_code=503)
        for obj in (self.employee, face, *history):
            obj.refresh_from_db()
        self.assertTrue(path.exists())
        self.assertFalse(EmployeeFileCleanup.objects.exists())
        self.assertFalse(AuditLog.objects.filter(action=AuditLog.Action.DELETE).exists())

    def test_pending_file_cleanup_retries_and_rechecks_new_references(self):
        self.employee.photo.save("owned.jpg", ContentFile(b"owned upload"))
        path = Path(self.employee.photo.path)
        cert = EmployeeCertification.objects.create(
            employee=self.employee, certificate_name="Retry",
            document_file=ContentFile(b"another upload", name="certificate.pdf"),
        )
        cert_path = Path(cert.document_file.path)
        with patch.object(Path, "unlink", side_effect=PermissionError("synthetic storage failure")):
            response = self.submit(self.preview())
            self.assertRedirects(response, self.list_url, fetch_redirect_response=False)
            self.assertContains(self.client.get(self.list_url), "Upload cleanup pending or unverified: 2")
        self.assertFalse(Employee.objects.filter(pk=self.employee.pk).exists())
        self.assertTrue(path.exists())
        self.assertTrue(cert_path.exists())
        self.assertEqual(EmployeeFileCleanup.objects.filter(status="pending").count(), 2)
        other = Employee.objects.create(employee_id="OTHER", full_name="Other", photo=self.employee.photo.name)
        stdout = StringIO()
        call_command("retry_employee_file_cleanup", stdout=stdout)
        self.assertIn("Removed or already absent: 1. Retained for safety: 1. Still pending: 0.", stdout.getvalue())
        other.refresh_from_db()
        self.assertTrue(path.exists())
        self.assertFalse(cert_path.exists())
        self.assertFalse(EmployeeFileCleanup.objects.filter(status="pending").exists())

    def test_retry_retains_replacement_file_at_same_path(self):
        self.employee.photo.save("owned.jpg", ContentFile(b"owned upload"))
        path = Path(self.employee.photo.path)
        with patch.object(Path, "unlink", side_effect=PermissionError("synthetic storage failure")):
            self.assertRedirects(self.submit(self.preview()), self.list_url)
        task = EmployeeFileCleanup.objects.get(status="pending")
        path.write_bytes(b"replacement upload with different contents")
        call_command("retry_employee_file_cleanup", "--task-id", str(task.pk), stdout=StringIO())
        task.refresh_from_db()
        self.assertEqual(task.status, EmployeeFileCleanup.Status.RETAINED)
        self.assertEqual(path.read_bytes(), b"replacement upload with different contents")
