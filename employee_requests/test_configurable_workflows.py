from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection, connections
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from attendance.models import AttendanceRecord
from audittrail.models import AuditLog
from employees.models import UserEmployeeLink
from organization.models import Department, Office, Position

from . import test_approved_routing as legacy
from .schedule_processing import apply_schedule_processing
from .models import EmployeeRequest, LeaveType, WorkflowAccessProfile, WorkflowBinding, WorkflowEvent, WorkflowRoutingBlock, WorkflowTask
from .workflow_configuration import binding_snapshot, bootstrap, publish_locked
from .workflows import State, mapping_key


class ConfigurableWorkflowTests(TestCase):
    setUpTestData = classmethod(legacy.ApprovedRoutingTests.setUpTestData.__func__)
    make_account = classmethod(legacy.ApprovedRoutingTests.make_account.__func__)
    setUp = legacy.ApprovedRoutingTests.setUp
    url = legacy.ApprovedRoutingTests.url
    submit = legacy.ApprovedRoutingTests.submit
    process = legacy.ApprovedRoutingTests.process
    at = legacy.ApprovedRoutingTests.at
    make_schedule = legacy.ApprovedRoutingTests.make_schedule

    def login(self, user):
        client = Client()
        client.force_login(user)
        return client

    def admin(self):
        return self.login(get_user_model().objects.create_superuser(username="workflow-admin"))

    def submit_leave(self, day=None):
        day = day or self.day
        response = self.submit("leave", day, leave_type=self.leave.pk, duration_type="full_day")
        self.assertEqual(response.status_code, 302, response.context and response.context["form"].errors)
        return EmployeeRequest.objects.get(start_date=day)

    def act(self, client, task, outcome="approved", expected=302):
        response = client.post(self.url("workflow-action", task.pk, outcome), {"decision_note": "Synthetic"})
        self.assertEqual(response.status_code, expected)

    def create_group(self, admin, name, scope, codenames):
        permissions = list(Permission.objects.filter(
            content_type__app_label="employee_requests", codename__in=codenames,
        ).values_list("pk", flat=True))
        response = admin.post(reverse("group-create"), {
            "name": name, "workflow_scope": scope, "permissions": permissions,
        })
        self.assertEqual(response.status_code, 302, response.context and response.context["form"].errors)
        return Group.objects.get(name=name)

    def edit_group(self, admin, group, *, name, codenames):
        url = reverse("group-update", args=[group.pk])
        page = admin.get(url)
        permissions = list(Permission.objects.filter(
            content_type__app_label="employee_requests", codename__in=codenames,
        ).values_list("pk", flat=True))
        response = admin.post(url, {
            "revision": page.context["form"]["revision"].value(), "name": name,
            "workflow_scope": group.workflow_access_profile.scope, "permissions": permissions,
        })
        self.assertEqual(response.status_code, 302, response.context and response.context["form"].errors)

    def publish(self, admin, name, steps, bindings):
        response = admin.post(self.url("workflow-list"), {"name": name})
        self.assertEqual(response.status_code, 302)
        url = response.url
        # Seed pre-role workflow versions directly for compatibility tests.
        if any(step[1] != "role" for step in steps):
            version = admin.get(url).context["version"]
            for index, (action, selector, positions, *options) in enumerate(steps, 1):
                group, scope = options or (None, "")
                step = version.steps.create(
                    order=index, action=action, selector=selector, reviewer_group=group, group_scope=scope,
                )
                for position in Position.objects.filter(pk__in=positions):
                    step.mappings.create(
                        position=position, scope_key=mapping_key(selector, position.office_id, position.department_id),
                    )
            actor = get_user_model().objects.get(pk=admin.session["_auth_user_id"])
            publish_locked(version, actor, bindings, [], binding_snapshot())
            return version
        page = admin.get(url)
        self.assertContains(page, "Responsible Role")
        self.assertNotContains(page, 'name="steps-__prefix__-positions"')
        data = {
            "event": "save", "draft_revision": "0",
            "steps-TOTAL_FORMS": str(len(steps)), "steps-INITIAL_FORMS": "0",
        }
        for index, (action, _, _, group) in enumerate(steps):
            data.update({
                f"steps-{index}-action": action, f"steps-{index}-reviewer_group": group.pk,
                f"steps-{index}-ORDER": str(index + 1),
            })
        response = admin.post(url, data)
        self.assertEqual(response.status_code, 302)
        page = admin.get(url)
        self.assertEqual(page.status_code, 200)
        version = page.context["version"]
        data.update({
            "event": "summary", "bindings": bindings, "draft_revision": str(version.revision),
            "steps-INITIAL_FORMS": str(len(steps)),
            "revision": page.context["publication"]["revision"].value(),
        })
        preview = admin.get(url, {"office": self.assignment.position.office_id, "department": self.assignment.position.department_id})
        self.assertEqual(preview.status_code, 200)
        summary = admin.post(url, data)
        self.assertTrue(summary.context["summary"])
        response = admin.post(url, data | {
            "event": "publish", "confirmation": summary.context["confirmation"], "revision": summary.context["revision"],
        })
        self.assertEqual(response.status_code, 302, response.context and response.context["errors"])
        version.refresh_from_db()
        self.assertIsNotNone(version.published_at)
        self.assertContains(admin.post(url, {"event": "save"}), "Published versions are immutable")
        with self.assertRaises(ValidationError):
            version.steps.first().save()
        with self.assertRaises(ValidationError):
            version.save()
        return version

    def test_bootstrapped_route_leave_and_trip_processing_and_legacy(self):
        legacy_request = self.submit_leave(self.day - timedelta(days=2))
        self.assertIsNone(legacy_request.workflow_version_id)
        self.assertTrue(bootstrap())
        self.assertFalse(bootstrap())
        schedule = self.make_schedule(self.day)
        leave = self.submit_leave()
        trip_day = self.day - timedelta(days=1)
        trip_schedule = self.make_schedule(trip_day)
        self.assertEqual(self.submit("business_trip", trip_day, travel_destination="Trip test").status_code, 302)
        trip = EmployeeRequest.objects.get(request_type="business_trip")
        for record in (leave, trip):
            with self.subTest(record=record.request_type):
                forward, approval, processing = record.workflow_tasks.all()
                self.assertContains(
                    self.login(self.xefe).get(self.url("workflow-task-detail", forward.pk)), "Review and forward",
                )
                self.act(self.login(self.xefe), forward, "approved", expected=403)
                self.act(self.login(self.xefe), forward, "forwarded")
                self.act(self.login(self.director), approval)
                self.assertFalse(AttendanceRecord.objects.exists() if record == leave else
                                 AttendanceRecord.objects.filter(schedule=trip_schedule).exists())
                if record == trip:
                    audit = AuditLog.objects.filter(entity_type="EmployeeRequest", object_id=str(trip.pk))
                    audit_count = audit.count()
                    with patch("employee_requests.workflows.complete", side_effect=RuntimeError("completion failed")):
                        with self.assertRaisesRegex(RuntimeError, "completion failed"):
                            apply_schedule_processing(trip, actor_user=self.hr, office=self.branch)
                    trip.refresh_from_db()
                    processing.refresh_from_db()
                    self.assertIsNone(trip.schedule_processed_at)
                    self.assertEqual(processing.state, State.ACTIVE)
                    self.assertFalse(AttendanceRecord.objects.filter(schedule=trip_schedule).exists())
                    self.assertEqual(audit.count(), audit_count)
                self.process(record)
                processing.refresh_from_db()
                self.assertEqual(processing.state, State.COMPLETED)
                self.assertEqual(processing.events.filter(kind="processed").count(), 1)
        schedule.refresh_from_db()
        trip_schedule.refresh_from_db()
        self.assertEqual(schedule.status, "cancelled")
        self.assertEqual(trip_schedule.status, "scheduled")
        self.assertEqual(AttendanceRecord.objects.get(schedule=trip_schedule).business_trip_request_id, trip.pk)
        self.assertEqual(AttendanceRecord.objects.get(schedule=schedule).leave_type_name, self.leave.name)
        legacy_request.refresh_from_db()
        self.assertIsNone(legacy_request.workflow_version_id)
        task = legacy_request.approval_steps.get()
        self.assertEqual(self.login(self.xefe).post(self.url("approval-forward", task.pk)).status_code, 302)

    def test_unknown_group_scope_and_live_effective_permissions(self):
        bootstrap()
        admin = self.admin()
        permissions = ["view_requestapproval", "decide_workflow_step"]
        group = self.create_group(admin, "Synthetic position approvers", "department", permissions)
        actor, placement = self.make_account("category-approver", group, self.assignment.position.department)
        second = get_user_model().objects.create_user(username="second-linked-account")
        UserEmployeeLink.objects.create(user=second, employee=placement.employee)
        response = admin.post(reverse("user-update", args=[second.pk]), {
            "username": second.username, "full_name": "Synthetic linked reviewer",
            "employee_profile": placement.employee_id, "groups": [group.pk], "is_active": "on",
        })
        self.assertEqual(response.status_code, 302, response.context and response.context["form"].errors)
        view_only = get_user_model().objects.create_user(username="view-only-linked-account")
        UserEmployeeLink.objects.create(user=view_only, employee=placement.employee)
        view_only.user_permissions.add(Permission.objects.get(codename="view_requestapproval"))
        self.leave.category = LeaveType.Category.ANNUAL
        self.leave.save()
        version = self.publish(admin, "Annual Leave", [
            ("approve", "department", [placement.position_id]), ("process", "staff_hr", []),
        ], ["leave:annual"])
        record = self.submit_leave()
        self.assertEqual(record.workflow_version_id, version.pk)
        admin_change = reverse("admin:employee_requests_employeerequest_change", args=[record.pk])
        self.assertEqual(admin.post(admin_change, {"status": "approved"}).status_code, 403)
        task = record.workflow_tasks.first()
        self.assertEqual(task.accounts.count(), 2)
        actor_client = self.login(actor)
        inbox = self.url("approval-pending")
        task_url = self.url("workflow-task-detail", task.pk)
        self.assertContains(actor_client.get(inbox), record.request_number)
        self.assertContains(actor_client.get(task_url), "Approve")
        self.act(self.login(view_only), task, expected=403)
        self.act(self.login(self.foreign_director), task, expected=403)
        self.assertEqual(actor_client.post(self.url("workflow-list"), {"name": "Unauthorized"}).status_code, 403)
        self.assertEqual(actor_client.post(self.url("request-process-result", record.pk)).status_code, 403)
        grant = Permission.objects.get(codename="decide_workflow_step")
        supplemental = Group.objects.create(name="Supplemental grants")
        supplemental.permissions.add(grant)
        actor.groups.add(supplemental)
        self.edit_group(admin, group, name="Renamed synthetic approvers", codenames=["view_requestapproval"])
        self.assertContains(actor_client.get(task_url), "Approve")
        actor.user_permissions.add(grant)
        supplemental.permissions.remove(grant)
        self.assertContains(actor_client.get(task_url), "Approve")
        actor.user_permissions.remove(grant)
        self.assertEqual(actor_client.get(task_url).status_code, 403)
        self.act(actor_client, task, expected=403)
        self.assertEqual(actor_client.get(inbox).status_code, 403)
        group.refresh_from_db()
        self.edit_group(admin, group, name=group.name, codenames=permissions)
        self.assertContains(actor_client.get(task_url), "Approve")
        self.act(actor_client, task)
        self.act(self.login(second), task, expected=403)
        self.assertEqual(task.events.filter(kind="approved").count(), 1)
        record.refresh_from_db()
        self.assertEqual(record.status, EmployeeRequest.Status.APPROVED)
        new_version = self.publish(admin, "Annual Leave Replacement", [
            ("approve", "legacy_director", []), ("process", "staff_hr", []),
        ], ["leave:annual"])
        record.refresh_from_db()
        self.assertEqual(record.workflow_version_id, version.pk)
        next_request = self.submit_leave(self.day - timedelta(days=2))
        self.assertEqual(next_request.workflow_version_id, new_version.pk)
        self.assertEqual(next_request.workflow_tasks.first().step.action, "approve")
        self.act(self.login(self.director), next_request.workflow_tasks.first())
        self.leave.category = LeaveType.Category.SICK
        self.leave.save()
        default = self.submit_leave(self.day - timedelta(days=1))
        self.assertEqual(default.workflow_version_id, WorkflowBinding.objects.get(pk="leave").version_id)

    def test_approvals_with_intervening_review_rejection_and_reassignment(self):
        bootstrap()
        admin = self.admin()
        group = self.create_group(admin, "Review and decision", "department", [
            "view_requestapproval", "forward_workflow_step", "decide_workflow_step",
        ])
        first, first_placement = self.make_account("first-reviewer", group, self.assignment.position.department)
        second, second_placement = self.make_account("second-reviewer", group, self.assignment.position.department)
        self.publish(admin, "Two independent decisions", [
            ("approve", "department", [first_placement.position_id]),
            ("forward", "department", [first_placement.position_id]),
            ("approve", "department", [second_placement.position_id]),
            ("process", "staff_hr", []),
        ], ["leave"])
        record = self.submit_leave()
        approval, review, final, processing = record.workflow_tasks.all()
        self.act(self.login(first), approval)
        record.refresh_from_db()
        self.assertEqual(record.status, EmployeeRequest.Status.UNDER_REVIEW)
        self.assertEqual(record.workflow_tasks.get(pk=processing.pk).state, State.WAITING)
        self.act(self.login(first), review, "forwarded")
        replacement, replacement_placement = self.make_account(
            "replacement-reviewer", group, self.assignment.position.department,
        )
        second_placement.position = replacement_placement.position
        second_placement.save(update_fields=["position"])
        replacement_placement.position = final.step.mappings.get().position
        replacement_placement.save(update_fields=["position"])
        self.act(self.login(second), final, expected=403)
        url = self.url("workflow-reassign", final.pk)
        self.assertEqual(self.login(first).post(url, {"employee": replacement_placement.employee_id, "reason": "Changed placement"}).status_code, 403)
        self.assertEqual(admin.post(url, {"employee": replacement_placement.employee_id, "reason": "Changed placement"}).status_code, 302)
        self.assertTrue(WorkflowEvent.objects.filter(task=final, kind="reassigned").exists())
        self.act(self.login(replacement), final, "rejected")
        record.refresh_from_db()
        processing.refresh_from_db()
        self.assertEqual(record.status, EmployeeRequest.Status.REJECTED)
        self.assertEqual(processing.state, State.CLOSED)

    def test_no_self_approval_and_read_only_profiles(self):
        bootstrap()
        admin = self.admin()
        group = self.create_group(admin, "Position authority", "department", [
            "view_requestapproval", "decide_workflow_step",
        ])
        readonly = self.create_group(admin, "Executive observer", "read_only", ["view_requestapproval"])
        alternate = get_user_model().objects.create_user(username="requester-alternate")
        UserEmployeeLink.objects.create(user=alternate, employee=self.assignment.employee)
        alternate.groups.add(group)
        approver, placement = self.make_account("different-employee", group, self.assignment.position.department)
        approver.groups.add(readonly)
        placement.position = self.assignment.position
        placement.save(update_fields=["position"])
        self.publish(admin, "Scope enforcement", [
            ("approve", "department", [self.assignment.position_id]), ("process", "staff_hr", []),
        ], ["leave"])
        response = self.submit("leave", self.day, leave_type=self.leave.pk, duration_type="full_day")
        self.assertContains(response, "No eligible reviewer")
        self.assertFalse(EmployeeRequest.objects.exists())
        approver.groups.remove(readonly)
        record = self.submit_leave()
        task = record.workflow_tasks.first()
        self.act(self.login(alternate), task, expected=403)
        approver.groups.add(readonly)
        self.act(self.login(approver), task, expected=403)
        self.assertContains(admin.get(self.url("request-detail", record.pk)), "Reassign current task")

    def test_distinct_approver_blocks_route_and_edit_cancel_without_forward(self):
        bootstrap()
        admin = self.admin()
        group = self.create_group(admin, "Independent decisions", "office", [
            "view_requestapproval", "decide_workflow_step",
        ])
        actor, placement = self.make_account("single-incumbent", group, self.assignment.position.department)
        self.publish(admin, "Repeat reviewer", [
            ("approve", "office", [placement.position_id]),
            ("approve", "office", [placement.position_id]),
            ("process", "staff_hr", []),
        ], ["leave"])
        record = self.submit_leave()
        owner = self.login(self.employee)
        self.assertContains(owner.get(self.url("request-detail", record.pk)), "Edit request")
        self.assertContains(owner.get(self.url("request-detail", record.pk)), "Cancel request")
        self.assertEqual(owner.post(self.url("request-cancel", record.pk)).status_code, 302)
        record.refresh_from_db()
        self.assertEqual(record.status, EmployeeRequest.Status.CANCELLED)
        self.assertFalse(record.workflow_tasks.exclude(state=State.CLOSED).exists())
        record = self.submit_leave(self.day - timedelta(days=1))
        first, second, process = record.workflow_tasks.all()
        self.act(self.login(actor), first)
        record.refresh_from_db()
        second.refresh_from_db()
        process.refresh_from_db()
        self.assertIsNone(record.forwarded_at)
        self.assertEqual(record.status, EmployeeRequest.Status.UNDER_REVIEW)
        self.assertEqual(second.state, State.BLOCKED)
        self.assertEqual(process.state, State.WAITING)
        self.act(self.login(actor), second, expected=403)
        self.assertEqual(owner.post(self.url("request-cancel", record.pk)).status_code, 403)

    def test_forged_requests_with_action_grant_and_cross_scope(self):
        bootstrap()
        admin = self.admin()
        group = self.create_group(admin, "Department restricted", "department", [
            "view_requestapproval", "decide_workflow_step",
        ])
        actor, placement = self.make_account("same-department", group, self.assignment.position.department)
        outsider, _ = self.make_account("other-department", group, self.other_xefe.employee_account_link.employee.assignments.get().position.department)
        foreign, _ = self.make_account("foreign-office", group, self.foreign_director.employee_account_link.employee.assignments.get().position.department)
        self.publish(admin, "Department isolation", [
            ("approve", "department", [placement.position_id]), ("process", "staff_hr", []),
        ], ["leave"])
        task = self.submit_leave().workflow_tasks.first()
        for user in (outsider, foreign):
            client = self.login(user)
            self.assertEqual(client.get(self.url("workflow-task-detail", task.pk)).status_code, 403)
            self.act(client, task, expected=403)
        self.act(self.login(actor), task)


    def test_forward_after_last_approval_does_not_credit_reviewer_with_decision(self):
        bootstrap()
        admin = self.admin()
        group = self.create_group(admin, "Decision and review roles", "department", [
            "view_requestapproval", "forward_workflow_step", "decide_workflow_step",
        ])
        approver, placement = self.make_account("last-approver", group, self.assignment.position.department)
        reviewer, reviewer_placement = self.make_account("final-reviewer", group, self.assignment.position.department)
        self.publish(admin, "Final review", [
            ("approve", "department", [placement.position_id]),
            ("forward", "department", [reviewer_placement.position_id]),
            ("process", "staff_hr", []),
        ], ["leave"])
        record = self.submit_leave()
        approval, review, processing = record.workflow_tasks.all()
        self.act(self.login(approver), approval)
        record.refresh_from_db()
        self.assertEqual(record.status, EmployeeRequest.Status.UNDER_REVIEW)
        self.assertEqual(record.workflow_tasks.get(pk=processing.pk).state, State.WAITING)
        self.act(self.login(reviewer), review, "forwarded")
        record.refresh_from_db()
        self.assertEqual(record.status, EmployeeRequest.Status.APPROVED)
        self.assertEqual(record.processed_by, approver)



    def test_employee_deletion_preview_includes_owned_workflow_records(self):
        from employees.services.permanent_deletion import deletion_preview, execute_plan

        bootstrap()
        request = self.submit_leave()
        task = request.workflow_tasks.first()
        admin = get_user_model().objects.create_superuser(username="retention-admin")
        requester_plan = deletion_preview(self.assignment.employee, admin)
        self.assertFalse(requester_plan["blockers"])
        self.assertIn(task.pk, requester_plan["owned"][WorkflowTask])
        self.assertIn(task.events.get().pk, requester_plan["owned"][WorkflowEvent])
        reviewer_plan = deletion_preview(task.reviewer, admin)
        self.assertFalse(reviewer_plan["blockers"])
        self.assertIn(
            (WorkflowTask, "reviewer_id", [task.pk], "Reviewer profile links on retained requests"),
            reviewer_plan["detached"],
        )
        execute_plan(reviewer_plan)
        task.refresh_from_db()
        self.assertIsNone(task.reviewer_id)
        self.assertTrue(task.events.filter(kind="activated").exists())
        self.assertTrue(task.accounts.filter(user=self.xefe).exists())
        self.assertEqual(self.login(self.xefe).get(self.url("workflow-task-detail", task.pk)).status_code, 403)
        execute_plan(deletion_preview(self.assignment.employee, admin))
        self.assertFalse(WorkflowTask.objects.filter(pk=task.pk).exists())



    def test_role_builder_routes_departments_and_branches_and_preserves_processing(self):
        bootstrap()
        admin = self.admin()
        grants = ["view_requestapproval", "forward_workflow_step"]
        group = self.create_group(admin, "Synthetic shared department leaders", "department", grants)
        director_role = self.create_group(admin, "Branch decisions", "office", [
            "view_requestapproval", "decide_workflow_step",
        ])
        self.director.groups.add(director_role)
        self.foreign_director.groups.add(director_role)
        WorkflowAccessProfile.objects.create(group=self.staff, scope="office")
        second_branch = Office.objects.create(office_code="GS2", office_name="Second branch")
        branch_department = Department.objects.create(
            office=second_branch, department_code="HQ", department_name="Branch administration",
        )
        branch_director, _ = self.make_account("second-branch-decider", director_role, branch_department)
        records = []
        for office in (self.branch, second_branch):
            for code in ("IT", "Business"):
                department = Department.objects.create(office=office, department_code=code, department_name=code)
                suffix = f"{office.pk}-{code}"
                submitter, placement = self.make_account("submit-" + suffix, self.members, department)
                reviewer, leadership = self.make_account("review-" + suffix, group, department)
                leadership.position.is_management = False
                leadership.position.save(update_fields=["is_management"])
                records.append((submitter, placement, reviewer, leadership))
        version = self.publish(admin, "Shared departmental workflow", [
            ("forward", "role", [], group),
            ("approve", "role", [], director_role), ("process", "role", [], self.staff),
        ], ["leave"])
        step = version.steps.first()
        self.assertEqual(step.reviewer_group, group)
        self.assertFalse(step.mappings.exists())
        clone = admin.post(self.url("workflow-version", version.pk), {"event": "clone"})
        clone_step = admin.get(clone.url).context["version"].steps.first()
        self.assertEqual((clone_step.reviewer_group_id, clone_step.group_scope), (group.pk, ""))
        shared = get_user_model().objects.create_user(username="group-shared-profile")
        UserEmployeeLink.objects.create(user=shared, employee=records[0][3].employee)
        shared.groups.add(group)
        alternate_submitter = get_user_model().objects.create_user(username="requester-alternate-role")
        UserEmployeeLink.objects.create(user=alternate_submitter, employee=records[0][1].employee)
        active_tasks = []
        for submitter, placement, reviewer, _ in records:
            preview = admin.get(self.url("workflow-version", version.pk), {"office": placement.position.office_id, "department": placement.position.department_id})
            self.assertIn("eligible account(s)", preview.context["route"][0][1])
            if not active_tasks:
                alternate_submitter.groups.add(group)
            response = self.login(submitter).post(self.url("request-create"), {
                "employee_assignment": placement.pk, "request_type": "leave", "leave_type": self.leave.pk,
                "duration_type": "full_day", "start_date": self.day, "end_date": self.day, "reason": "Scoped review",
            })
            self.assertEqual(response.status_code, 302, response.context and response.context["form"].errors)
            task = EmployeeRequest.objects.get(submitted_by=submitter).workflow_tasks.first()
            expected = {reviewer.pk, shared.pk} if not active_tasks else {reviewer.pk}
            self.assertEqual(set(task.accounts.values_list("user_id", flat=True)), expected)
            if not active_tasks:
                self.act(self.login(alternate_submitter), task, "forwarded", expected=403)
                alternate_submitter.groups.remove(group)
            active_tasks.append(task)
        for index, (_, _, reviewer, _) in enumerate(records):
            client = self.login(reviewer)
            for task_index, task in enumerate(active_tasks):
                expected = 200 if index == task_index else 403
                self.assertEqual(client.get(self.url("workflow-task-detail", task.pk)).status_code, expected)
                if expected == 403:
                    self.act(client, task, "forwarded", expected=403)
        _, placement, reviewer, leadership = records[0]
        task = active_tasks[0]
        client = self.login(reviewer)
        task_url = self.url("workflow-task-detail", task.pk)
        self.edit_group(admin, group, name="Renamed shared leaders", codenames=grants)
        group.refresh_from_db()
        self.assertContains(client.get(task_url), "Review and forward")
        reviewer.groups.remove(group)
        reviewer.user_permissions.add(*group.permissions.all())
        self.assertEqual(client.get(task_url).status_code, 403)
        self.act(client, task, "forwarded", expected=403)
        reviewer.groups.add(group)
        reviewer.user_permissions.clear()
        self.edit_group(admin, group, name=group.name, codenames=["view_requestapproval"])
        self.assertEqual(client.get(task_url).status_code, 403)
        self.act(client, task, "forwarded", expected=403)
        self.edit_group(admin, group, name=group.name, codenames=grants)

        second, _ = self.make_account("ambiguous-leader", group, placement.position.department)
        preview = admin.get(self.url("workflow-version", version.pk), {"office": placement.position.office_id, "department": placement.position.department_id})
        self.assertContains(preview, "Multiple eligible employees")
        self.assertContains(admin.get(self.url("request-detail", task.request_id)), "Multiple eligible employees")
        self.act(client, task, "forwarded", expected=403)
        second.groups.remove(group)
        self.assertEqual(client.get(task_url).status_code, 200)
        reviewer.groups.remove(group)
        shared.groups.remove(group)
        self.assertContains(
            admin.get(self.url("workflow-version", version.pk), {"office": placement.position.office_id, "department": placement.position.department_id}),
            "No eligible reviewer",
        )
        self.act(client, task, "forwarded", expected=403)
        reviewer.groups.add(group)
        shared.groups.add(group)
        self.act(client, task, "forwarded")
        self.act(self.login(shared), task, "forwarded", expected=403)
        self.assertEqual(task.events.filter(kind="forwarded").count(), 1)
        approval = task.request.workflow_tasks.get(step__action="approve")
        self.assignment = task.request.employee_assignment
        schedule = self.make_schedule(self.day)
        self.act(self.login(self.foreign_director), approval, expected=403)
        self.act(self.login(self.director), approval)
        self.assertFalse(AttendanceRecord.objects.filter(schedule=schedule).exists())
        self.process(task.request)
        self.assertTrue(AttendanceRecord.objects.filter(schedule=schedule, leave_request=task.request).exists())
        for index in range(1, len(active_tasks)):
            self.act(self.login(records[index][2]), active_tasks[index], "forwarded")
            approval = active_tasks[index].request.workflow_tasks.get(step__action="approve")
            eligible_director = self.director if index == 1 else branch_director
            foreign_director = branch_director if index == 1 else self.director
            self.assertEqual(approval.accounts.get().user, eligible_director)
            self.act(self.login(foreign_director), approval, expected=403)
            self.act(self.login(eligible_director), approval)


    def test_builder_reports_missing_role_profile_and_links_group_settings(self):
        admin = self.admin()
        group = Group.objects.create(name="Unconfigured role")
        draft = admin.post(self.url("workflow-list"), {"name": "Requires scope"}).url
        response = admin.post(draft, {
            "event": "save", "draft_revision": "0", "steps-INITIAL_FORMS": "0", "steps-TOTAL_FORMS": "1",
            "steps-0-action": "approve", "steps-0-reviewer_group": group.pk, "steps-0-ORDER": "1",
        })
        self.assertContains(response, "Configure a department or branch workflow access profile for this role.")
        self.assertContains(response, reverse("group-update", args=[group.pk]))
        self.assertFalse(response.context["version"].steps.exists())

    def test_group_branch_scope_requires_membership_and_explicit_office_access(self):
        bootstrap()
        admin = self.admin()
        grants = ["view_requestapproval", "decide_workflow_step"]
        group = self.create_group(admin, "Synthetic branch approvers", "office", grants)
        outside = self.other_xefe.employee_account_link.employee.assignments.get().position.department
        reviewer, placement = self.make_account("branch-approver", group, outside)
        placement.position.is_management = False
        placement.position.save(update_fields=["is_management"])
        foreign_department = self.foreign_director.employee_account_link.employee.assignments.get().position.department
        foreign, _ = self.make_account("foreign-group-approver", group, foreign_department)
        version = self.publish(admin, "Branch group workflow", [
            ("approve", "group", [], group, "branch"), ("process", "staff_hr", []),
        ], ["leave"])
        access_group = self.create_group(admin, "Separate office access", "office", grants)
        reviewer.groups.add(access_group)
        reviewer.groups.remove(group)
        response = self.submit("leave", self.day, leave_type=self.leave.pk, duration_type="full_day")
        self.assertContains(response, "No eligible reviewer")
        self.assertFalse(EmployeeRequest.objects.exists())
        reviewer.groups.add(group)
        record = self.submit_leave()
        self.assertEqual(record.workflow_version_id, version.pk)
        task = record.workflow_tasks.first()
        self.assertEqual(task.accounts.get().user, reviewer)
        self.act(self.login(foreign), task, expected=403)
        self.act(self.login(reviewer), task)



    def test_first_setup_saves_override_and_publishes_leave_without_trip(self):
        admin = self.admin()
        WorkflowAccessProfile.objects.create(group=self.directors, scope="office")
        WorkflowAccessProfile.objects.create(group=self.staff, scope="office")
        url = admin.post(self.url("workflow-list"), {"name": "Annual override"}).url
        def draft_payload(page, binding):
            version = page.context["version"]
            existing = version.steps.count()
            return {
                "draft_revision": str(version.revision),
                "revision": page.context["publication"]["revision"].value(),
                "steps-TOTAL_FORMS": "2", "steps-INITIAL_FORMS": str(existing),
                "steps-0-action": "approve", "steps-0-reviewer_group": self.directors.pk, "steps-0-ORDER": "1",
                "steps-1-action": "process", "steps-1-reviewer_group": self.staff.pk, "steps-1-ORDER": "2",
                "bindings": [binding],
            }

        page = admin.get(url)
        self.assertEqual(admin.post(url, draft_payload(page, "leave:annual") | {"event": "save"}).status_code, 302)
        self.assertFalse(WorkflowBinding.objects.exists())
        page = admin.get(url)
        self.assertEqual(page.context["publication"]["bindings"].value(), ["leave:annual"])
        latest = draft_payload(page, "leave:annual") | {"event": "summary"}
        latest.update({"steps-0-reviewer_group": self.staff.pk})
        self.assertEqual(admin.post(url, latest).status_code, 302)
        page = admin.get(url)
        override = page.context["version"]
        self.assertEqual(override.steps.first().reviewer_group_id, self.staff.pk)
        self.assertContains(page, "Set up Default Leave workflow")
        setup_url = f"{self.url('workflow-list')}?setup=leave&return_to={override.pk}"
        default_url = admin.post(setup_url, {"name": "Default Leave workflow"}).url
        default_page = admin.get(default_url)
        self.assertEqual(default_page.context["publication"]["bindings"].value(), ["leave"])
        self.assertContains(default_page, "Return to the Leave Category draft")

        def publish_from(page, path, binding, **changes):
            payload = draft_payload(page, binding) | changes
            summary = admin.post(path, payload | {"event": "summary"})
            self.assertContains(summary, "Confirm publication")
            self.assertEqual(admin.post(path, {
                "event": "publish", "bindings": [binding], "revision": summary.context["revision"],
                "confirmation": summary.context["confirmation"],
            }).status_code, 302)

        publish_from(default_page, default_url, "leave")
        self.assertEqual(set(WorkflowBinding.objects.values_list("pk", flat=True)), {"leave"})
        self.assertEqual(self.submit("business_trip", self.day, travel_destination="Synthetic trip").status_code, 302)
        self.assertIsNone(EmployeeRequest.objects.get().workflow_version_id)
        page = admin.get(url)
        self.assertNotContains(page, "Set up Default Leave workflow")
        self.assertEqual(page.context["publication"]["bindings"].value(), ["leave:annual"])
        publish_from(page, url, "leave:annual")
        self.assertEqual(WorkflowBinding.objects.get(pk="leave:annual").version_id, override.pk)
        self.assertFalse(WorkflowBinding.objects.filter(pk="trip").exists())

    def test_first_setup_can_publish_business_trip_before_leave(self):
        admin = self.admin()
        WorkflowAccessProfile.objects.create(group=self.directors, scope="office")
        WorkflowAccessProfile.objects.create(group=self.staff, scope="office")
        version = self.publish(admin, "Trip first", [
            ("approve", "role", [], self.directors), ("process", "role", [], self.staff),
        ], ["trip"])
        self.assertEqual(WorkflowBinding.objects.get(pk="trip").version_id, version.pk)
        self.assertFalse(WorkflowBinding.objects.filter(pk="leave").exists())
        self.assertIsNone(self.submit_leave().workflow_version_id)

    def test_publish_reviews_current_steps_and_saved_applicability(self):
        bootstrap()
        admin = self.admin()
        WorkflowAccessProfile.objects.create(group=self.directors, scope="office")
        WorkflowAccessProfile.objects.create(group=self.staff, scope="office")
        url = admin.post(self.url("workflow-list"), {"name": "Current editor changes"}).url
        steps = {
            "event": "save", "draft_revision": "0", "steps-TOTAL_FORMS": "2", "steps-INITIAL_FORMS": "0",
            "steps-0-action": "approve", "steps-0-reviewer_group": self.directors.pk, "steps-0-ORDER": "1",
            "steps-1-action": "process", "steps-1-reviewer_group": self.staff.pk, "steps-1-ORDER": "2",
            "bindings": ["leave:annual"],
        }
        self.assertEqual(admin.post(url, steps).status_code, 302)
        page = admin.get(url)
        self.assertEqual(page.context["publication"]["bindings"].value(), ["leave:annual"])
        self.assertFalse(WorkflowBinding.objects.filter(pk="leave:annual").exists())
        data = steps | {
            "event": "summary", "draft_revision": "1", "steps-INITIAL_FORMS": "2",
            "revision": page.context["publication"]["revision"].value(),
        }
        for missing, error in [
            ({"steps-0-action": ""}, "Choose the required action for this step."),
            ({"steps-0-reviewer_group": ""}, "Choose the responsible role for this step."),
            ({"bindings": []}, "Select at least one request type or Leave Category"),
        ]:
            result = admin.post(url, data | missing)
            self.assertContains(result, error)
            self.assertEqual(result.context["version"].revision, 1)
        update = Group.objects.create(name="Replacement approval role")
        WorkflowAccessProfile.objects.create(group=update, scope="office")
        response = admin.post(url, data | {"steps-0-reviewer_group": update.pk})
        self.assertContains(response, "Replacement approval role")
        self.assertContains(response, "Confirm publication")
        confirmation = {
            "event": "publish", "bindings": ["leave:annual"], "revision": response.context["revision"],
            "confirmation": response.context["confirmation"],
        }
        self.assertEqual(self.login(self.director).post(url, confirmation).status_code, 403)
        self.assertContains(admin.post(url, confirmation | {"bindings": ["trip"]}), "selections changed")
        self.assertEqual(admin.post(url, confirmation).status_code, 302)
        active = WorkflowBinding.objects.get(pk="leave:annual").version
        self.assertEqual(active.steps.first().reviewer_group, update)
        self.assertContains(admin.get(url), "Active applicability")

    def test_delete_drafts_requires_confirmation_permissions_and_preserves_history(self):
        from audittrail.models import AuditLog
        from .models import WorkflowDefinition, WorkflowVersion

        bootstrap()
        admin = self.admin()
        unused_url = admin.post(self.url("workflow-list"), {"name": "Unused workflow"}).url
        unused = admin.get(unused_url).context["version"]
        delete_url = self.url("workflow-delete", unused.pk)
        page = admin.get(delete_url)
        self.assertContains(page, "Delete Workflow")
        self.assertTrue(WorkflowVersion.objects.filter(pk=unused.pk).exists())
        self.assertEqual(self.login(self.director).post(delete_url, {"confirmation": page.context["confirmation"]}).status_code, 403)
        self.assertEqual(admin.post(delete_url, {"confirmation": "forged"}).status_code, 409)
        WorkflowVersion.objects.filter(pk=unused.pk).update(revision=1)
        self.assertEqual(admin.post(delete_url, {"confirmation": page.context["confirmation"]}).status_code, 409)
        self.assertEqual(admin.post(delete_url, {"confirmation": admin.get(delete_url).context["confirmation"]}).status_code, 302)
        self.assertFalse(WorkflowDefinition.objects.filter(pk=unused.workflow_id).exists())
        request = self.submit_leave()
        published = request.workflow_version
        draft_url = admin.post(self.url("workflow-version", published.pk), {"event": "clone"}).url
        draft = admin.get(draft_url).context["version"]
        delete_url = self.url("workflow-delete", draft.pk)
        page = admin.get(delete_url)
        self.assertContains(page, "Delete Draft")
        self.assertEqual(admin.post(delete_url, {"confirmation": page.context["confirmation"]}).status_code, 302)
        self.assertFalse(WorkflowVersion.objects.filter(pk=draft.pk).exists())
        self.assertEqual(admin.post(self.url("workflow-delete", published.pk), {}).status_code, 409)
        self.assertEqual(request.workflow_tasks.count(), 3)
        self.assertTrue(published.publications.exists())
        self.assertTrue(AuditLog.objects.filter(entity_type="WorkflowVersion", object_id=str(published.pk)).exists())
        self.assertEqual(WorkflowBinding.objects.get(pk="leave").version_id, published.pk)



    def test_rename_is_independent_of_drafts_and_preserves_published_history(self):
        from audittrail.models import AuditLog

        bootstrap()
        admin = self.admin()
        new = admin.post(self.url("workflow-list"), {"name": "Blank draft"}).url
        version = admin.get(new).context["version"]
        page = admin.get(new)
        payload = {"event": "save_name", "name_revision": page.context["name_revision"]}
        self.assertContains(admin.post(new, payload | {"name": ""}), "Enter a workflow name.")
        self.assertEqual(self.login(self.director).post(new, payload | {"name": "Forbidden"}).status_code, 403)
        self.assertEqual(admin.post(new, payload | {"name": "Renamed blank draft"}).status_code, 302)
        self.assertContains(admin.post(new, payload | {"name": "Stale rename"}), "The name changed.")
        self.assertContains(admin.get(new), "Renamed blank draft")
        self.assertContains(admin.get(self.url("workflow-list")), "Renamed blank draft")
        record = self.submit_leave()
        published = record.workflow_version
        before = list(published.steps.values_list("pk", "action", "reviewer_group_id"))
        original = published.historical_name
        editor = self.url("workflow-version", published.pk) + "?edit_name=1"
        page = admin.get(editor)
        self.assertContains(page, "Save Name Only")
        self.assertEqual(admin.post(editor, {
            "event": "save_name", "name": "Renamed published route", "name_revision": page.context["name_revision"],
        }).status_code, 302)
        self.assertEqual(WorkflowBinding.objects.get(pk="leave").version_id, published.pk)
        self.assertEqual(list(published.steps.values_list("pk", "action", "reviewer_group_id")), before)
        self.assertEqual(record.workflow_version_id, published.pk)
        self.assertContains(admin.get(self.url("request-detail", record.pk)), original)
        self.assertTrue(AuditLog.objects.filter(
            entity_type="WorkflowDefinition", object_id=str(published.workflow_id),
            before_data__name=original, after_data__name="Renamed published route",
        ).exists())

    def test_unified_editor_reuses_draft_and_applies_proposed_name_only_on_publish(self):
        bootstrap()
        admin = self.admin()
        old_request = self.submit_leave()
        original = old_request.workflow_version
        workflow = original.workflow
        original_name = workflow.name
        for group, scope in ((self.directors, "office"), (self.staff, "office")):
            WorkflowAccessProfile.objects.create(group=group, scope=scope)
        self.directors.permissions.add(Permission.objects.get(codename="decide_workflow_step"))
        edit = self.url("workflow-edit", workflow.pk)
        self.assertEqual(admin.get(edit).status_code, 405)
        self.assertEqual(workflow.versions.count(), 1)
        self.assertEqual(self.login(self.director).post(edit).status_code, 403)
        first = admin.post(edit)
        self.assertEqual(admin.post(edit, {"source": original.pk}).url, first.url)
        self.assertEqual(workflow.versions.count(), 2)
        page = admin.get(first.url)
        self.assertCountEqual(page.context["publication"]["bindings"].value(), ["leave", "trip"])
        self.assertEqual(WorkflowBinding.objects.get(pk="leave").version_id, original.pk)
        payload = {
            "event": "save", "name": "Proposed shared route", "name_revision": page.context["name_revision"],
            "draft_revision": "0", "steps-TOTAL_FORMS": "3", "steps-INITIAL_FORMS": "3",
            "steps-0-DELETE": "on", "steps-1-action": "approve", "steps-1-ORDER": "1",
            "steps-1-reviewer_group": self.directors.pk, "steps-2-action": "process", "steps-2-ORDER": "2",
            "steps-2-reviewer_group": self.staff.pk, "bindings": ["leave"],
        }
        self.assertEqual(admin.post(first.url, payload).status_code, 302)
        self.assertContains(admin.post(first.url, payload), "This draft changed.")
        page = admin.get(first.url)
        draft = page.context["version"]
        self.assertEqual(page.context["name_form"]["name"].value(), "Proposed shared route")
        self.assertEqual(page.context["publication"]["bindings"].value(), ["leave"])
        self.assertEqual(list(draft.steps.values_list("action", "reviewer_group_id")), [
            ("approve", self.directors.pk), ("process", self.staff.pk),
        ])
        workflow.refresh_from_db()
        self.assertEqual(workflow.name, original_name)
        self.assertEqual(WorkflowBinding.objects.get(pk="leave").version_id, original.pk)
        summary = admin.post(first.url, {
            "event": "summary", "name": "Reviewed name", "name_revision": page.context["name_revision"],
            "draft_revision": str(draft.revision), "revision": page.context["publication"]["revision"].value(),
            "steps-TOTAL_FORMS": "2", "steps-INITIAL_FORMS": "2",
            "steps-0-action": "approve", "steps-0-ORDER": "1", "steps-0-reviewer_group": self.directors.pk,
            "steps-1-action": "process", "steps-1-ORDER": "2", "steps-1-reviewer_group": self.staff.pk,
            "bindings": ["leave"],
        })
        self.assertContains(summary, "Reviewed name")
        workflow.refresh_from_db()
        self.assertEqual(workflow.name, original_name)
        self.assertEqual(admin.post(first.url, {
            "event": "publish", "bindings": ["leave"], "revision": summary.context["revision"],
            "confirmation": summary.context["confirmation"],
        }).status_code, 302)
        workflow.refresh_from_db()
        self.assertEqual(workflow.name, "Reviewed name")
        self.assertEqual(WorkflowBinding.objects.get(pk="trip").version_id, original.pk)
        self.assertEqual(self.submit_leave(self.day + timedelta(days=1)).workflow_version_id, draft.pk)
        old_request.refresh_from_db()
        self.assertEqual(old_request.workflow_version_id, original.pk)
        self.assertEqual(old_request.workflow_version.historical_name, original_name)
        next_page = admin.get(admin.post(edit).url)
        self.assertEqual(next_page.context["publication"]["bindings"].value(), ["leave"])
        self.assertCountEqual(next_page.context["split_bindings"], [
            ("Default Leave workflow", draft.number), ("Business Trip", original.number),
        ])

    def test_category_deletion_blocks_fallback_and_rolls_back_on_audit_failure(self):
        from unittest.mock import patch
        from audittrail.models import AuditLog
        from .models import WorkflowDefinition, WorkflowVersion

        bootstrap()
        admin = self.admin()
        default = WorkflowBinding.objects.get(pk="leave").version
        version = self.publish(admin, "Unused category workflow", [
            ("approve", "legacy_director", []), ("process", "staff_hr", []),
        ], ["leave:annual"])
        url = self.url("workflow-delete", version.pk)
        page = admin.get(url)
        self.assertContains(page, "Delete Workflow")
        self.assertContains(page, "Annual leave")
        self.assertContains(page, "even if a Default Leave workflow exists")
        self.assertNotContains(page, "Choose a published version")
        payload = {"confirmation": page.context["confirmation"]}
        self.assertEqual(self.login(self.director).post(url, payload).status_code, 403)
        with patch("employee_requests.workflow_lifecycle.log_action", side_effect=ValidationError("Synthetic audit failure")):
            self.assertContains(admin.post(url, payload), "Synthetic audit failure", status_code=409)
        self.assertEqual(WorkflowBinding.objects.get(pk="leave:annual").version_id, version.pk)
        self.assertFalse(WorkflowRoutingBlock.objects.filter(pk="leave:annual").exists())
        self.assertTrue(WorkflowVersion.objects.filter(pk=version.pk).exists())
        self.assertEqual(admin.post(url, payload).status_code, 302)
        self.assertFalse(WorkflowDefinition.objects.filter(pk=version.workflow_id).exists())
        self.assertFalse(WorkflowBinding.objects.filter(pk="leave:annual").exists())
        self.assertEqual(WorkflowBinding.objects.get(pk="leave").version_id, default.pk)
        self.assertTrue(WorkflowRoutingBlock.objects.filter(pk="leave:annual").exists())
        event = AuditLog.objects.get(entity_type="WorkflowDefinition", object_id=str(version.workflow_id), action="delete")
        self.assertEqual(event.after_data["bindings"]["leave:annual"], {"previous": version.pk, "current": None})
        self.assertEqual(event.before_data["publication_history"][0]["version_id"], version.pk)

        self.leave.category = LeaveType.Category.ANNUAL
        self.leave.save(update_fields=["category"])
        response = self.submit("leave", self.day, leave_type=self.leave.pk, duration_type="full_day")
        self.assertContains(response, "Routing for Annual leave is unconfigured.")
        self.assertFalse(EmployeeRequest.objects.exists())

        # The explicit return-to-default action clears the category block.
        new_default = WorkflowDefinition.objects.create(name="Explicit return").versions.create(number=1)
        for step in default.steps.all():
            new_default.steps.create(order=step.order, selector=step.selector, action=step.action)
        publish_locked(new_default, self.employee, ["leave"], ["leave:annual"], binding_snapshot())
        self.assertFalse(WorkflowRoutingBlock.objects.filter(pk="leave:annual").exists())
        self.assertEqual(self.submit_leave().workflow_version_id, new_default.pk)

    def test_default_leave_deletion_keeps_explicit_categories_usable(self):
        admin = self.admin()
        route = [("approve", "legacy_director", []), ("process", "staff_hr", [])]
        default = self.publish(admin, "Unused Leave default", route, ["leave"])
        annual = self.publish(admin, "Annual route", route, ["leave:annual"])
        url = self.url("workflow-delete", default.pk)
        page = admin.get(url)
        self.assertContains(page, "Leave Categories without their own published route will be blocked.")
        self.assertNotContains(page, "Choose a published version")
        self.assertEqual(admin.post(url, {"confirmation": page.context["confirmation"]}).status_code, 302)
        self.assertFalse(WorkflowBinding.objects.filter(pk="leave").exists())
        response = self.submit("leave", self.day, leave_type=self.leave.pk, duration_type="full_day")
        self.assertContains(response, "Default Leave routing is unconfigured.")
        self.assertFalse(EmployeeRequest.objects.exists())
        self.leave.category = LeaveType.Category.ANNUAL
        self.leave.save(update_fields=["category"])
        self.assertEqual(self.submit_leave().workflow_version_id, annual.pk)

    def test_business_trip_deletion_blocks_legacy_until_a_new_route_is_published(self):
        admin = self.admin()
        route = [("approve", "legacy_director", []), ("process", "staff_hr", [])]
        trip = self.publish(admin, "Unused trip", route, ["trip"])
        url = self.url("workflow-delete", trip.pk)
        page = admin.get(url)
        self.assertContains(page, "New Business Trip requests will be blocked.")
        self.assertNotContains(page, "Choose a published version")
        self.assertEqual(admin.post(url, {"confirmation": page.context["confirmation"]}).status_code, 302)
        response = self.submit("business_trip", self.day, travel_destination="Synthetic destination")
        self.assertContains(response, "Business Trip routing is unconfigured.")
        self.assertFalse(EmployeeRequest.objects.exists())
        restored = self.publish(admin, "Restored Trip", route, ["trip"])
        self.assertFalse(WorkflowRoutingBlock.objects.filter(pk="trip").exists())
        self.assertEqual(self.submit("business_trip", self.day, travel_destination="Synthetic destination").status_code, 302)
        self.assertEqual(EmployeeRequest.objects.get().workflow_version_id, restored.pk)

    def test_archive_blocks_its_routes_and_preserves_pending_requests(self):
        from unittest.mock import patch

        from audittrail.models import AuditLog
        from .models import WorkflowDefinition

        bootstrap()
        admin = self.admin()
        self.make_schedule(self.day)
        record = self.submit_leave()
        used = record.workflow_version
        workflow = used.workflow
        archive = self.url("workflow-archive", used.pk)
        initial = admin.get(archive)
        self.assertIsNone(WorkflowDefinition.objects.get(pk=workflow.pk).archived_at)

        route = [("approve", "legacy_director", []), ("process", "staff_hr", [])]
        sick = self.publish(admin, "Unrelated Sick Leave", route, ["leave:sick"])
        annual = workflow.versions.create(number=2)
        for order, (action, selector, _) in enumerate(route, 1):
            annual.steps.create(order=order, action=action, selector=selector)
        publish_locked(annual, self.employee, ["leave:annual"], [], binding_snapshot())
        self.assertContains(
            admin.post(archive, {"confirmation": initial.context["confirmation"]}),
            "Review the impact again", status_code=409,
        )

        page = admin.get(archive)
        self.assertContains(page, "Existing requests can continue")
        self.assertContains(page, "Annual leave")
        self.assertContains(page, "New Business Trip requests will be blocked")
        self.assertNotContains(page, "Choose a published version")
        payload = {"confirmation": page.context["confirmation"]}
        self.assertEqual(self.login(self.director).post(archive, payload).status_code, 403)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(get_user_model().objects.get(username="workflow-admin"))
        self.assertEqual(csrf_client.post(archive, payload).status_code, 403)
        with patch("employee_requests.workflow_lifecycle.log_action", side_effect=ValidationError("Synthetic audit failure")):
            self.assertContains(admin.post(archive, payload), "Synthetic audit failure", status_code=409)
        self.assertIsNone(WorkflowDefinition.objects.get(pk=workflow.pk).archived_at)
        self.assertEqual(WorkflowBinding.objects.get(pk="leave").version_id, used.pk)
        self.assertFalse(WorkflowRoutingBlock.objects.exists())

        self.assertEqual(admin.post(archive, payload).status_code, 302)
        self.assertContains(admin.post(archive, payload), "already archived", status_code=409)
        self.assertNotContains(admin.get(self.url("workflow-list")), workflow.name)
        self.assertContains(admin.get(self.url("workflow-list") + "?archived=1"), workflow.name)
        self.assertEqual(dict(WorkflowBinding.objects.values_list("pk", "version_id")), {"leave:sick": sick.pk})
        self.assertEqual(set(WorkflowRoutingBlock.objects.values_list("pk", flat=True)), {"leave", "trip", "leave:annual"})

        next_day = self.day + timedelta(days=1)
        self.assertContains(
            self.submit("business_trip", next_day, travel_destination="Synthetic destination"),
            "Business Trip routing is unconfigured",
        )
        self.assertContains(
            self.submit("leave", next_day, leave_type=self.leave.pk, duration_type="full_day"),
            "Default Leave routing is unconfigured",
        )
        self.leave.category = LeaveType.Category.SICK
        self.leave.save(update_fields=["category"])
        self.assertEqual(self.submit_leave(next_day).workflow_version_id, sick.pk)
        self.leave.category = LeaveType.Category.ANNUAL
        self.leave.save(update_fields=["category"])
        later = next_day + timedelta(days=1)
        self.assertContains(
            self.submit("leave", later, leave_type=self.leave.pk, duration_type="full_day"),
            "Routing for Annual leave is unconfigured",
        )
        restored = self.publish(admin, "New Trip", route, ["trip"])
        self.assertEqual(self.submit("business_trip", later, travel_destination="Synthetic destination").status_code, 302)
        self.assertEqual(EmployeeRequest.objects.get(request_type="business_trip").workflow_version_id, restored.pk)
        default = WorkflowDefinition.objects.create(name="New Leave default").versions.create(number=1)
        for order, (action, selector, _) in enumerate(route, 1):
            default.steps.create(order=order, action=action, selector=selector)
        publish_locked(default, self.employee, ["leave"], ["leave:annual"], binding_snapshot())
        self.assertEqual(self.submit_leave(later + timedelta(days=1)).workflow_version_id, default.pk)

        record.refresh_from_db()
        self.assertEqual(record.workflow_version_id, used.pk)
        self.assertContains(admin.get(self.url("request-detail", record.pk)), workflow.name)
        forward, approval, _ = record.workflow_tasks.all()
        self.act(self.login(self.xefe), forward, "forwarded")
        self.act(self.login(self.director), approval)
        self.assertFalse(AttendanceRecord.objects.exists())
        self.process(record)
        self.assertTrue(AttendanceRecord.objects.filter(leave_request=record).exists())
        self.assertTrue(used.publications.exists())
        audit = AuditLog.objects.get(entity_type="WorkflowDefinition", object_id=str(workflow.pk), after_data__archived=True)
        self.assertEqual(audit.after_data["bindings"]["leave:annual"], {"previous": annual.pk, "current": None})


    def publish_revision(self, original, keys):
        version = original.workflow.versions.create(number=original.number + 1)
        for step in original.steps.all():
            version.steps.create(order=step.order, action=step.action, selector=step.selector)
        publish_locked(version, self.employee, keys, [], binding_snapshot())
        return version

    def test_activation_and_archival_are_independent_and_preserve_pinned_requests(self):
        bootstrap()
        admin = self.admin()
        self.make_schedule(self.day)
        first = self.submit_leave()
        original = first.workflow_version
        revision = self.publish_revision(original, ["leave", "trip", "leave:annual"])
        type(revision).objects.filter(pk=revision.pk).update(number=12)
        second_day = self.day + timedelta(days=1)
        self.make_schedule(second_day)
        second = self.submit_leave(second_day)
        self.assertEqual(second.workflow_version_id, revision.pk)

        url = self.url("workflow-activate-version", original.pk)
        selected = {"bindings": ["leave", "trip"]}
        review = admin.post(url, {"event": "review", **selected})
        self.assertContains(review, "(version 12)")
        self.assertContains(review, "Proposed:")
        self.assertEqual(WorkflowBinding.objects.get(pk="trip").version_id, revision.pk)
        activate = {"event": "activate", "confirmation": review.context["confirmation"], **selected}
        self.assertEqual(self.login(self.director).post(url, activate).status_code, 403)
        self.assertEqual(admin.post(url, activate).status_code, 302)
        self.assertEqual(admin.post(url, activate).status_code, 409)
        revision.refresh_from_db()
        self.assertIsNone(revision.archived_at)
        self.assertEqual(WorkflowBinding.objects.get(pk="trip").version_id, original.pk)
        self.assertEqual(WorkflowBinding.objects.get(pk="leave:annual").version_id, revision.pk)

        archive = self.url("workflow-archive-version", revision.pk)
        confirmation = admin.get(archive).context["confirmation"]
        self.assertEqual(admin.post(archive, {"confirmation": confirmation}).status_code, 302)
        self.assertEqual(admin.post(archive, {"confirmation": confirmation}).status_code, 409)
        revision.refresh_from_db()
        original.refresh_from_db()
        self.assertIsNotNone(revision.archived_at)
        self.assertIsNone(original.archived_at)
        self.assertIsNone(original.workflow.archived_at)
        self.assertTrue(WorkflowRoutingBlock.objects.filter(pk="leave:annual").exists())
        self.assertFalse(WorkflowRoutingBlock.objects.filter(pk="trip").exists())
        self.assertContains(admin.get(self.url("workflow-list")), "Version archived")
        self.assertNotContains(admin.get(self.url("workflow-version", revision.pk)), "Use Version")
        self.assertEqual(self.submit_leave(second_day + timedelta(days=1)).workflow_version_id, original.pk)
        self.assertEqual(self.submit("business_trip", second_day, travel_destination="Synthetic trip").status_code, 302)
        self.assertEqual(EmployeeRequest.objects.get(request_type="business_trip").workflow_version_id, original.pk)
        for record, expected in ((first, original), (second, revision)):
            record.refresh_from_db()
            self.assertEqual(record.workflow_version_id, expected.pk)
            forward, approval, _ = record.workflow_tasks.all()
            self.act(self.login(self.xefe), forward, "forwarded")
            self.act(self.login(self.director), approval)
            self.process(record)
            self.assertTrue(AttendanceRecord.objects.filter(leave_request=record).exists())

    def test_plain_version_archive_blocks_only_its_route(self):
        bootstrap()
        original = WorkflowBinding.objects.get(pk="leave").version
        revision = self.publish_revision(original, ["leave:annual"])
        admin = self.admin()
        url = self.url("workflow-archive-version", revision.pk)
        page = admin.get(url)
        self.assertEqual(admin.post(url, {"confirmation": page.context["confirmation"]}).status_code, 302)
        self.assertEqual(set(WorkflowRoutingBlock.objects.values_list("pk", flat=True)), {"leave:annual"})
        self.assertEqual(WorkflowBinding.objects.get(pk="leave").version_id, original.pk)
        self.assertIsNone(original.workflow.archived_at)
        self.leave.category = LeaveType.Category.ANNUAL
        self.leave.save(update_fields=["category"])
        self.assertContains(
            self.submit("leave", self.day, leave_type=self.leave.pk, duration_type="full_day"),
            "Routing for Annual leave is unconfigured",
        )

    def test_restore_parent_and_version_keep_bindings_and_archival_states_independent(self):
        bootstrap()
        admin = self.admin()
        original = WorkflowBinding.objects.get(pk="trip").version
        revision = self.publish_revision(original, ["trip", "leave:annual"])
        archive_v1 = self.url("workflow-archive-version", original.pk)
        self.assertEqual(admin.post(archive_v1, {"confirmation": admin.get(archive_v1).context["confirmation"]}).status_code, 302)
        whole = self.url("workflow-archive", revision.pk)
        self.assertEqual(admin.post(whole, {"confirmation": admin.get(whole).context["confirmation"]}).status_code, 302)
        parent = self.url("workflow-restore", original.workflow_id)
        activate_v2 = self.url("workflow-activate-version", revision.pk)
        self.assertContains(admin.get(activate_v2), "Restore the parent workflow", status_code=409)
        self.assertContains(admin.get(activate_v2), parent, status_code=409)
        token = admin.get(parent).context["confirmation"]
        self.assertEqual(self.login(self.director).post(parent, {"confirmation": token}).status_code, 403)
        self.assertEqual(admin.post(parent, {"confirmation": token}).status_code, 302)
        self.assertEqual(admin.post(parent, {"confirmation": token}).status_code, 409)
        original.refresh_from_db()
        revision.refresh_from_db()
        self.assertIsNone(original.workflow.archived_at)
        self.assertIsNotNone(original.archived_at)
        self.assertIsNone(revision.archived_at)
        self.assertFalse(WorkflowBinding.objects.exists())
        self.assertEqual(set(WorkflowRoutingBlock.objects.values_list("pk", flat=True)), {"leave", "trip", "leave:annual"})
        restore_v1 = self.url("workflow-restore-version", original.pk)
        self.assertEqual(admin.post(restore_v1, {"confirmation": admin.get(restore_v1).context["confirmation"]}).status_code, 302)
        original.refresh_from_db()
        revision.refresh_from_db()
        self.assertIsNone(original.archived_at)
        self.assertIsNone(revision.archived_at)
        self.assertFalse(WorkflowBinding.objects.exists())
        self.assertTrue(WorkflowRoutingBlock.objects.filter(pk="trip").exists())
        self.assertEqual(admin.post(f"/workflow-builder/versions/{revision.pk}/use/{original.pk}/", {}).status_code, 404)

    def test_activation_rechecks_assignment_and_rolls_back_when_audit_fails(self):
        bootstrap()
        admin = self.admin()
        original = WorkflowBinding.objects.get(pk="trip").version
        revision = self.publish_revision(original, ["trip"])
        activation = self.url("workflow-activate-version", original.pk)
        fields = {"bindings": ["trip"]}
        review = admin.post(activation, {"event": "review", **fields})
        old = {"event": "activate", "confirmation": review.context["confirmation"], **fields}
        archive = self.url("workflow-archive-version", revision.pk)
        self.assertEqual(admin.post(archive, {"confirmation": admin.get(archive).context["confirmation"]}).status_code, 302)
        self.assertEqual(admin.post(activation, old).status_code, 409)
        review = admin.post(activation, {"event": "review", **fields})
        activate = {"event": "activate", "confirmation": review.context["confirmation"], **fields}
        with patch("employee_requests.workflow_views.log_action", side_effect=ValidationError("Synthetic audit failure")):
            self.assertContains(admin.post(activation, activate), "Synthetic audit failure", status_code=409)
        self.assertFalse(WorkflowBinding.objects.filter(pk="trip").exists())
        self.assertTrue(WorkflowRoutingBlock.objects.filter(pk="trip").exists())
        self.assertEqual(admin.post(activation, activate).status_code, 302)
        self.assertFalse(WorkflowRoutingBlock.objects.filter(pk="trip").exists())
        self.assertEqual(WorkflowBinding.objects.get(pk="trip").version_id, original.pk)


@skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row locking")
class PostgreSQLWorkflowConcurrencyTests(TransactionTestCase):
    make_account = ConfigurableWorkflowTests.__dict__["make_account"]
    url = ConfigurableWorkflowTests.url
    submit = ConfigurableWorkflowTests.submit
    submit_leave = ConfigurableWorkflowTests.submit_leave
    login = ConfigurableWorkflowTests.login
    admin = ConfigurableWorkflowTests.admin
    at = ConfigurableWorkflowTests.at
    make_schedule = ConfigurableWorkflowTests.make_schedule

    def setUp(self):
        legacy.ApprovedRoutingTests.setUpTestData.__func__(type(self))
        legacy.ApprovedRoutingTests.setUp(self)
        bootstrap()

    def race(self, *operations):
        start = Barrier(len(operations), timeout=15)

        def run(operation):
            close_old_connections()
            try:
                start.wait()
                return operation()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(operations)) as pool:
            futures = [pool.submit(run, operation) for operation in operations]
            return [future.result(timeout=45) for future in futures]

    def test_shared_decision_and_processing_commit_once(self):
        second = get_user_model().objects.create_user(username="second-director-account")
        second.groups.add(self.directors)
        UserEmployeeLink.objects.create(user=second, employee=self.director.employee_account_link.employee)
        schedule = self.make_schedule(self.day)
        record = self.submit_leave()
        forward, approval, processing = record.workflow_tasks.all()
        self.assertEqual(self.login(self.xefe).post(self.url("workflow-action", forward.pk, "forwarded")).status_code, 302)
        approve = self.url("workflow-action", approval.pk, "approved")
        one, two = self.login(self.director), self.login(second)
        statuses = self.race(lambda: one.post(approve).status_code, lambda: two.post(approve).status_code)
        self.assertCountEqual(statuses, [302, 403])
        self.assertEqual(approval.events.filter(kind="approved").count(), 1)
        hr_one, hr_two = self.login(self.hr), self.login(self.hr)
        preview = hr_one.get(self.url("request-process-preview", record.pk)).context["preview"]
        submit = self.url("request-process-result", record.pk)
        payload = {"confirm": "1", "fingerprint": preview.fingerprint}
        self.assertEqual(self.race(
            lambda: hr_one.post(submit, payload).status_code,
            lambda: hr_two.post(submit, payload).status_code,
        ), [302, 302])
        self.assertEqual(processing.events.filter(kind="processed").count(), 1)
        self.assertEqual(AttendanceRecord.objects.filter(schedule=schedule, leave_request=record).count(), 1)

    def test_publication_rejects_one_of_two_confirmed_stale_bindings(self):
        admin = self.admin()
        second_admin = self.login(get_user_model().objects.create_superuser(username="second-workflow-admin"))
        initial = WorkflowBinding.objects.get(pk="leave").version
        initial_url = self.url("workflow-version", initial.pk)
        for group in (self.xefes, self.directors, self.staff):
            WorkflowAccessProfile.objects.create(group=group, scope="office")
        edit = self.url("workflow-edit", initial.workflow_id)
        first, second = self.race(lambda: admin.post(edit).url, lambda: second_admin.post(edit).url)
        self.assertEqual(first, second)
        self.assertEqual(initial.workflow.versions.count(), 2)
        page = admin.get(first)
        data = {
            "event": "summary", "draft_revision": "0", "steps-TOTAL_FORMS": "3", "steps-INITIAL_FORMS": "3",
            "revision": page.context["publication"]["revision"].value(), "bindings": ["leave"],
        }
        for index, (action, group) in enumerate(zip(("forward", "approve", "process"), (self.xefes, self.directors, self.staff))):
            data.update({f"steps-{index}-action": action, f"steps-{index}-reviewer_group": group.pk,
                         f"steps-{index}-ORDER": str(index + 1)})
        results = self.race(lambda: admin.post(first, data), lambda: second_admin.post(first, data))
        confirmations = [page for page in results if b"Confirm publication" in page.content]
        self.assertEqual(len(confirmations), 1)
        review = confirmations[0]
        statuses = self.race(*[
            lambda client=client: client.post(first, {
                "event": "publish", "bindings": ["leave"], "revision": review.context["revision"],
                "confirmation": review.context["confirmation"],
            }).status_code for client in (admin, second_admin)
        ])
        self.assertCountEqual(statuses, [302, 200])
        self.assertEqual(initial.workflow.versions.filter(published_at__isnull=False).count(), 2)

    def test_deletion_and_submission_serialize_on_the_active_binding(self):
        from django.db import transaction
        from .workflow_lock import lock_workflow_writes
        from .models import WorkflowDefinition, WorkflowVersion

        old = WorkflowBinding.objects.get(pk="leave").version
        with transaction.atomic():
            lock_workflow_writes()
            replacement = WorkflowDefinition.objects.create(name="Concurrent replacement").versions.create(number=1)
            for step in old.steps.all():
                replacement.steps.create(order=step.order, selector=step.selector, action=step.action)
            publish_locked(replacement, None, ["trip"], [], binding_snapshot())
        admin, submitter = self.admin(), self.login(self.employee)
        url = self.url("workflow-delete", old.pk)
        preview = admin.get(url)
        deletion, submission = self.race(
            lambda: admin.post(url, {"confirmation": preview.context["confirmation"]}).status_code,
            lambda: submitter.post(self.url("request-create"), {
                "employee_assignment": self.assignment.pk, "request_type": "leave", "leave_type": self.leave.pk,
                "duration_type": "full_day", "start_date": self.day, "end_date": self.day, "reason": "Synthetic race",
            }).status_code,
        )
        if deletion == 302:
            self.assertEqual(submission, 200)
            self.assertFalse(EmployeeRequest.objects.exists())
            self.assertTrue(WorkflowRoutingBlock.objects.filter(pk="leave").exists())
            self.assertFalse(WorkflowVersion.objects.filter(pk=old.pk).exists())
        else:
            self.assertEqual(deletion, 409)
            self.assertEqual(submission, 302)
            record = EmployeeRequest.objects.get()
            self.assertEqual(record.workflow_version_id, old.pk)
            self.assertTrue(WorkflowVersion.objects.filter(pk=old.pk).exists())
            self.assertEqual(record.workflow_tasks.count(), 3)


    def test_archive_and_submission_recheck_the_reviewed_impact(self):
        version = WorkflowBinding.objects.get(pk="trip").version
        admin, submitter = self.admin(), self.login(self.employee)
        url = self.url("workflow-archive", version.pk)
        token = admin.get(url).context["confirmation"]
        archive, submission = self.race(
            lambda: admin.post(url, {"confirmation": token}).status_code,
            lambda: submitter.post(self.url("request-create"), {
                "employee_assignment": self.assignment.pk, "request_type": "business_trip",
                "start_date": self.day, "end_date": self.day, "reason": "Synthetic race",
                "travel_destination": "Synthetic destination",
            }).status_code,
        )
        if archive == 302:
            self.assertEqual(submission, 200)
            self.assertFalse(EmployeeRequest.objects.exists())
            self.assertTrue(WorkflowRoutingBlock.objects.filter(pk="trip").exists())
        else:
            self.assertEqual((archive, submission), (409, 302))
            self.assertEqual(EmployeeRequest.objects.get().workflow_version_id, version.pk)
            self.assertEqual(WorkflowBinding.objects.get(pk="trip").version_id, version.pk)

    def test_version_activation_serializes_with_new_trip_submission(self):
        original = WorkflowBinding.objects.get(pk="trip").version
        revision = original.workflow.versions.create(number=2)
        for step in original.steps.all():
            revision.steps.create(order=step.order, action=step.action, selector=step.selector)
        publish_locked(revision, self.employee, ["trip"], [], binding_snapshot())
        admin, submitter = self.admin(), self.login(self.employee)
        url = self.url("workflow-activate-version", original.pk)
        page = admin.post(url, {"event": "review", "bindings": ["trip"]})
        rollback, submission = self.race(
            lambda: admin.post(url, {"event": "activate", "confirmation": page.context["confirmation"], "bindings": ["trip"]}).status_code,
            lambda: submitter.post(self.url("request-create"), {
                "employee_assignment": self.assignment.pk, "request_type": "business_trip",
                "start_date": self.day, "end_date": self.day, "reason": "Synthetic rollback race",
                "travel_destination": "Synthetic destination",
            }).status_code,
        )
        self.assertEqual((rollback, submission), (302, 302))
        revision.refresh_from_db()
        self.assertIsNone(revision.archived_at)
        self.assertEqual(WorkflowBinding.objects.get(pk="trip").version_id, original.pk)
        request = EmployeeRequest.objects.get()
        self.assertIn(request.workflow_version_id, (original.pk, revision.pk))
        self.assertEqual(request.workflow_tasks.count(), 3)
