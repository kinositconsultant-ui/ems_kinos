"""Authorization and transactional transitions for versioned requests."""
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from audittrail.models import AuditLog
from audittrail.services import log_action
from core.permissions import (
    XEFE_GROUP, current_primary_assignment, resolve_director_office, resolve_staff_hr_office,
    resolve_xefe_assignment,
)
from employees.models import Employee, UserEmployeeLink, get_linked_employee

from .models import (
    EmployeeRequest, Notification, WorkflowAccessProfile, WorkflowBinding, WorkflowEvent,
    WorkflowRoutingBlock, WorkflowStep, WorkflowTask, WorkflowTaskAccount, WorkflowVersion,
)
from .workflow_permissions import can_process_request, is_request_owner

Action = WorkflowStep.Action
Selector = WorkflowStep.Selector
State = WorkflowTask.State
Scope = WorkflowAccessProfile.Scope
PREFIX = "employee_requests."
ACTION_PERMISSIONS = {
    Action.FORWARD: "forward_workflow_step",
    Action.APPROVE: "decide_workflow_step",
}
PROTECTED_EXECUTIVE_GROUPS = ("direktur_utama", "Ministro", "Vice")


def configuration_allowed(user, permission):
    return user.is_authenticated and user.is_active and user.has_perm(PREFIX + permission)


def read_only(user):
    return (
        user.groups.filter(name__in=PROTECTED_EXECUTIVE_GROUPS).exists()
        or user.groups.filter(workflow_access_profile__scope=Scope.READ_ONLY).exists()
    )


def current_placement(user):
    employee = get_linked_employee(user)
    if employee is None or employee.employment_status != Employee.EmploymentStatus.ACTIVE:
        return None
    assignment = current_primary_assignment(employee)
    if assignment is None:
        return None
    position = assignment.position
    if not position.is_active or not position.office.is_active:
        return None
    if position.department_id and (
        not position.department.is_active or position.department.office_id != position.office_id
    ):
        return None
    return assignment


def has_configured_scope(user, request, placement):
    scopes = set(user.groups.values_list("workflow_access_profile__scope", flat=True))
    if placement.position.office_id != request.branch_id:
        return False
    if not scopes.intersection({Scope.DEPARTMENT, Scope.OFFICE}):
        return False
    if Scope.DEPARTMENT in scopes or user.groups.filter(name=XEFE_GROUP).exists():
        return bool(request.workflow_department_id and
                    request.workflow_department_id == placement.position.department_id)
    return True


def mapping_key(selector, office_id, department_id):
    if selector == Selector.DEPARTMENT:
        return f"{office_id}:{department_id}"
    return str(office_id)


def prior_approver(task, employee_id):
    if task.request_id is None:
        return False
    return task.request.workflow_tasks.filter(
        state=State.COMPLETED, step__action=Action.APPROVE, reviewer_id=employee_id,
    ).exclude(pk=task.pk).exists()


def role_scope(group):
    scope = getattr(getattr(group, "workflow_access_profile", None), "scope", None)
    return scope if scope in (Scope.DEPARTMENT, Scope.OFFICE) else None


def eligible_account(user, task):
    request = task.request
    step = task.step
    if not user.is_active or read_only(user) or (request.pk and is_request_owner(user, request)):
        return False
    placement = current_placement(user)
    if placement is None or placement.position.office_id != request.branch_id:
        return False
    scopes = set(user.groups.values_list("workflow_access_profile__scope", flat=True))
    if (Scope.DEPARTMENT in scopes or user.groups.filter(name=XEFE_GROUP).exists()) and (
        not request.workflow_department_id or placement.position.department_id != request.workflow_department_id
    ):
        return False
    if step.selector == Selector.ROLE:
        scope = role_scope(step.reviewer_group)
        if not scope or not user.groups.filter(pk=step.reviewer_group_id).exists():
            return False
        if scope == Scope.DEPARTMENT and (
            not request.workflow_department_id or placement.position.department_id != request.workflow_department_id
        ):
            return False
    if step.action == Action.PROCESS:
        return bool(resolve_staff_hr_office(user) and can_process_request(user, request))
    if step.action == Action.APPROVE and prior_approver(task, placement.employee_id):
        return False
    if step.selector == Selector.LEGACY_DEPARTMENT:
        return bool(
            resolve_xefe_assignment(user) and request.workflow_department_id
            and placement.position.department_id == request.workflow_department_id
            and user.has_perms((PREFIX + "view_requestapproval", PREFIX + "change_requestapproval"))
        )
    if step.selector == Selector.LEGACY_DIRECTOR:
        return bool(
            resolve_director_office(user)
            and user.has_perms((PREFIX + "view_requestapproval", PREFIX + "change_requestapproval"))
        )
    if step.selector == Selector.DEPARTMENT and (
        not request.workflow_department_id or placement.position.department_id != request.workflow_department_id
    ):
        return False
    if not (
        has_configured_scope(user, request, placement)
        and user.has_perms((PREFIX + "view_requestapproval", PREFIX + ACTION_PERMISSIONS[step.action]))
    ):
        return False
    if step.selector == Selector.ROLE:
        return True
    if step.selector == Selector.GROUP:
        if not user.groups.filter(pk=step.reviewer_group_id).exists():
            return False
        if step.group_scope == WorkflowStep.GroupScope.BRANCH:
            return True
        return bool(
            step.group_scope == WorkflowStep.GroupScope.DEPARTMENT
            and request.workflow_department_id
            and placement.position.department_id == request.workflow_department_id
            and placement.position.is_management
        )
    return step.mappings.filter(
        scope_key=mapping_key(step.selector, request.branch_id, request.workflow_department_id),
        position_id=placement.position_id,
    ).exists()


def can_act(user, task):
    processing = task.step.action == Action.PROCESS
    allowed_status = (
        (EmployeeRequest.Status.APPROVED,) if processing
        else (EmployeeRequest.Status.PENDING, EmployeeRequest.Status.UNDER_REVIEW)
    )
    authorized = (
        user.is_authenticated
        and task.state == State.ACTIVE
        and task.step.version_id == task.request.workflow_version_id
        and task.request.status in allowed_status
        and task.accounts.filter(user=user, active=True).exists()
        and eligible_account(user, task)
        and (processing or get_linked_employee(user).pk == task.reviewer_id)
    )
    if authorized and not processing and task.step.selector in (Selector.GROUP, Selector.ROLE):
        eligible, _ = candidates(task)
        return any(account.pk == user.pk for account in eligible.get(task.reviewer_id, ()))
    return authorized


def has_eligible_assignee(task):
    return any(can_act(account.user, task) for account in task.accounts.filter(active=True).select_related("user"))


def routing_issue(task):
    if task.issue:
        return task.issue
    if task.state != State.ACTIVE or has_eligible_assignee(task):
        return ""
    if task.step.selector in (Selector.GROUP, Selector.ROLE):
        _, issue = candidates(task)
        if issue:
            return issue
    return "The assigned accounts are no longer eligible. Ask an authorized administrator to reassign the task."


def account_tasks(user):
    if not user.is_authenticated or not user.is_active:
        return []
    candidates = WorkflowTask.objects.filter(
        state=State.ACTIVE, accounts__user=user, accounts__active=True,
    ).exclude(step__action=Action.PROCESS).select_related("request__employee_assignment", "step")
    return [task for task in candidates if can_act(user, task)]


def processing_allowed(user, request):
    task = request.workflow_tasks.filter(state=State.ACTIVE, step__action=Action.PROCESS).first()
    return task is not None and can_act(user, task)


def can_reassign(user, task):
    if not configuration_allowed(user, "reassign_workflow_tasks") or read_only(user):
        return False
    if task.state not in (State.ACTIVE, State.BLOCKED) or is_request_owner(user, task.request):
        return False
    if user.is_superuser:
        return True
    placement = current_placement(user)
    return placement is not None and has_configured_scope(user, task.request, placement)


def editable(request):
    return request.status == EmployeeRequest.Status.PENDING and not request.workflow_tasks.filter(
        state=State.COMPLETED,
    ).exists()


def select_version(request):
    if request.request_type == EmployeeRequest.RequestType.BUSINESS_TRIP:
        keys = ["trip"]
    else:
        keys = [f"leave:{request.leave_type.category}", "leave"] if request.leave_type.category else ["leave"]
    bindings = {binding.key: binding.version for binding in WorkflowBinding.objects.filter(
        key__in=keys,
    ).select_related("version__workflow")}
    blocked = set(WorkflowRoutingBlock.objects.filter(key__in=keys).values_list("key", flat=True))
    for key in keys:
        if key in blocked:
            if key == "trip":
                raise ValidationError("Business Trip routing is unconfigured. Ask an administrator to publish a Business Trip workflow.")
            if key == "leave":
                raise ValidationError("Default Leave routing is unconfigured. Ask an administrator to publish a Default Leave workflow.")
            raise ValidationError(
                f"Routing for {request.leave_type.get_category_display()} is unconfigured. "
                "Ask an administrator to publish a workflow for this category or explicitly return it to Default Leave."
            )
        if key in bindings:
            version = bindings[key]
            if not version.published_at or version.archived_at or version.workflow.archived_at:
                raise ValidationError("The workflow binding does not point to an active published version.")
            return version
    if keys[-1] == "leave" and WorkflowBinding.objects.filter(key__startswith="leave:").exists():
        raise ValidationError("The Default Leave workflow is missing.")
    return None


def candidates(task, *, allow_multiple=False):
    request = task.request
    selector = task.step.selector
    links = UserEmployeeLink.objects.filter(
        employee__employment_status=Employee.EmploymentStatus.ACTIVE, user__is_active=True,
        employee__assignments__position__office_id=request.branch_id,
    ).select_related("user").distinct()
    if selector in (Selector.DEPARTMENT, Selector.OFFICE):
        mapping = task.step.mappings.filter(
            scope_key=mapping_key(selector, request.branch_id, request.workflow_department_id),
        ).first()
        if mapping is None:
            return {}, "No position mapping covers the submitted office and department."
        links = links.filter(employee__assignments__position_id=mapping.position_id)
    if selector in (Selector.GROUP, Selector.ROLE):
        links = links.filter(user__groups=task.step.reviewer_group_id)
        scope = role_scope(task.step.reviewer_group) if selector == Selector.ROLE else task.step.group_scope
        if not scope:
            return {}, "The responsible role needs a department or branch workflow access profile."
        if scope == Scope.DEPARTMENT and not request.workflow_department_id:
            return {}, "The submitted placement has no department for this group step."
    eligible = {}
    for link in links:
        if eligible_account(link.user, task):
            eligible.setdefault(link.employee_id, []).append(link.user)
    if not eligible:
        if selector == Selector.ROLE:
            return {}, "No eligible reviewer. Check responsible role membership, placement, access profile, and effective permissions."
        if selector == Selector.GROUP:
            return {}, "No eligible reviewer. Check group membership, scoped placement, leadership where required, access profile, and effective permissions."
        return {}, "No eligible reviewer. Check current placement, workflow access profile, effective permissions, and prior approvals."
    if (not allow_multiple or selector in (Selector.GROUP, Selector.ROLE)) and task.step.action != Action.PROCESS and len(eligible) != 1:
        return {}, "Multiple eligible employees match this step. Review the selector, placement, and authorization."
    return eligible, ""


def notify(user, request, kind, title, message):
    Notification.objects.create(
        recipient_user=user, request=request, notification_type=kind, title=title, message=message,
        delivery_status=Notification.DeliveryStatus.SENT, sent_at=timezone.now(),
    )


def activate(task, eligible=None):
    if eligible is None:
        eligible, issue = candidates(task)
    else:
        issue = ""
    task.state = State.BLOCKED if issue else State.ACTIVE
    task.issue = issue
    task.reviewer_id = next(iter(eligible)) if eligible and task.step.action != Action.PROCESS else None
    task.save(update_fields=["state", "issue", "reviewer"])
    task.accounts.filter(active=True).update(active=False)
    for accounts in eligible.values():
        for user in accounts:
            WorkflowTaskAccount.objects.update_or_create(task=task, user=user, defaults={"active": True})
            processing = task.step.action == Action.PROCESS
            notify(
                user, task.request,
                Notification.NotificationType.REQUEST_APPROVED if processing else Notification.NotificationType.REQUEST_SUBMITTED,
                f"Request {task.request.request_number}",
                "Approved request is ready for Staff HR processing." if processing else "Request is awaiting your review.",
            )
    WorkflowEvent.objects.create(task=task, kind="blocked" if issue else "activated", note=issue)
    return issue


def initialize(request):
    WorkflowTask.objects.bulk_create([
        WorkflowTask(request=request, step=step) for step in request.workflow_version.steps.all()
    ])
    issue = activate(request.workflow_tasks.select_related("step").first())
    if issue:
        raise ValidationError(issue)
    WorkflowVersion.objects.filter(pk=request.workflow_version_id, first_used_at__isnull=True).update(
        first_used_at=request.submitted_at,
    )


def complete(task, user, kind, note=""):
    if not WorkflowTask.objects.filter(pk=task.pk, state=State.ACTIVE).update(
        state=State.COMPLETED, completed_by=user,
    ):
        raise PermissionDenied("This step is no longer active.")
    task.accounts.filter(active=True).update(active=False)
    WorkflowEvent.objects.create(task=task, actor=user, kind=kind, note=note)


def lock_request(request_id):
    records = EmployeeRequest.objects.filter(pk=request_id)
    if connection.vendor == "sqlite":
        # Acquire the writer lock before taking a read snapshot.
        records.update(updated_at=F("updated_at"))
    return records.select_for_update().get()


def record_action(user, task_id, outcome, note):
    user_model = get_user_model()
    request_id = WorkflowTask.objects.values_list("request_id", flat=True).get(pk=task_id)
    with transaction.atomic():
        request = lock_request(request_id)
        task = WorkflowTask.objects.select_for_update().get(pk=task_id, request=request)
        task.request = request
        actor = user_model.objects.get(pk=user.pk)
        options = {Action.FORWARD: {"forwarded"}, Action.APPROVE: {"approved", "rejected"}}
        if outcome not in options.get(task.step.action, set()) or not can_act(actor, task):
            raise PermissionDenied("You cannot perform this workflow action.")
        previous_status = request.status
        complete(task, actor, outcome, note)
        following = request.workflow_tasks.filter(state=State.WAITING).select_related("step").first()
        if outcome == "rejected":
            request.status = EmployeeRequest.Status.REJECTED
            request.workflow_tasks.filter(state=State.WAITING).update(state=State.CLOSED)
        elif following and following.step.action == Action.PROCESS:
            request.status = EmployeeRequest.Status.APPROVED
        else:
            request.status = EmployeeRequest.Status.UNDER_REVIEW
        if outcome == "forwarded" and request.forwarded_at is None:
            request.forwarded_at = timezone.now()
        if request.status in (EmployeeRequest.Status.APPROVED, EmployeeRequest.Status.REJECTED):
            request.final_decision_at = timezone.now()
            request.processed_at = request.final_decision_at
            request.processed_by = actor
            request.processing_note = note
            if outcome == "forwarded":
                decision = WorkflowEvent.objects.filter(
                    task__request=request, kind="approved",
                ).order_by("-task__step__order").first()
                if decision is not None:
                    request.processed_by = decision.actor
                    request.processing_note = decision.note
        request.save(update_fields=[
            "status", "forwarded_at", "final_decision_at", "processed_at", "processed_by",
            "processing_note", "updated_at",
        ])
        if outcome != "rejected" and following:
            following.request = request
            activate(following)
        log_action(
            actor_user=actor, office=request.branch,
            action={"approved": AuditLog.Action.APPROVE, "rejected": AuditLog.Action.REJECT}.get(
                outcome, AuditLog.Action.UPDATE,
            ),
            entity_type="EmployeeRequest", object_id=request.pk,
            before_data={"status": previous_status},
            after_data={"status": request.status, "step": task.step.order, "outcome": outcome},
            reason=note,
        )
        kind = {
            EmployeeRequest.Status.APPROVED: Notification.NotificationType.REQUEST_APPROVED,
            EmployeeRequest.Status.REJECTED: Notification.NotificationType.REQUEST_REJECTED,
        }.get(request.status, Notification.NotificationType.REQUEST_UPDATED)
        message = f"Your request is {request.get_status_display().lower()}."
        if outcome == "rejected" and note:
            message += f" Reason: {note}"
        notify(request.submitted_by, request, kind, f"Request {request.request_number}", message)
    return request


def reassign(user, task_id, employee_id, reason):
    request_id = WorkflowTask.objects.values_list("request_id", flat=True).get(pk=task_id)
    with transaction.atomic():
        request = lock_request(request_id)
        task = WorkflowTask.objects.select_for_update().get(pk=task_id, request=request)
        task.request = request
        actor = get_user_model().objects.get(pk=user.pk)
        if not can_reassign(actor, task):
            raise PermissionDenied
        if not reason.strip():
            raise ValidationError("Enter a reassignment reason.")
        before = list(task.accounts.filter(active=True).values_list("user_id", flat=True))
        eligible, issue = candidates(task, allow_multiple=True)
        if task.step.action == Action.PROCESS:
            if not eligible or employee_id is not None:
                raise ValidationError(issue or "Reassign processing to the currently eligible Staff HR pool.")
        elif employee_id in eligible:
            eligible = {employee_id: eligible[employee_id]}
        else:
            raise ValidationError(issue or "Select an eligible employee for this step.")
        activate(task, eligible)
        after = list(task.accounts.filter(active=True).values_list("user_id", flat=True))
        details = {"previous_accounts": before, "assigned_accounts": after}
        WorkflowEvent.objects.create(task=task, actor=actor, kind="reassigned", note=reason, details=details)
        log_action(
            actor_user=actor, office=request.branch, action=AuditLog.Action.UPDATE,
            entity_type="EmployeeRequest", object_id=request.pk, before_data={"accounts": before},
            after_data={"accounts": after, "step": task.step.order}, reason=reason,
        )
    return request
