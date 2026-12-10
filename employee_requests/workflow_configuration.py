"""Draft validation, publication, and default configuration."""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .workflow_lock import lock_workflow_writes
from audittrail.models import AuditLog
from audittrail.services import log_action

from .models import LeaveType, WorkflowBinding, WorkflowDefinition, WorkflowPublication, WorkflowRoutingBlock, WorkflowVersion
from .workflows import Action, Selector, mapping_key, role_scope

BINDINGS = [
    ("leave", "Default Leave workflow"), ("trip", "Business Trip"),
    *((f"leave:{key}", label) for key, label in LeaveType.Category.choices),
]
DEFAULT_STEPS = [
    (Action.FORWARD, Selector.LEGACY_DEPARTMENT),
    (Action.APPROVE, Selector.LEGACY_DIRECTOR),
    (Action.PROCESS, Selector.STAFF_HR),
]


def binding_snapshot():
    return dict(WorkflowBinding.objects.order_by("key").values_list("key", "version_id"))


def validate_version(version):
    steps = list(version.steps.prefetch_related("mappings__position__office", "mappings__position__department"))
    actions = [step.action for step in steps]
    if Action.APPROVE not in actions:
        raise ValidationError("Workflow steps need at least one Approve / Reject action.")
    processing_steps = [step.order for step in steps if step.action == Action.PROCESS]
    if len(processing_steps) != 1:
        raise ValidationError("Workflow steps need exactly one Process Approved Request action.")
    if actions[-1] != Action.PROCESS:
        raise ValidationError(f"Move step {processing_steps[0]} (Process Approved Request) to the end.")
    if [step.order for step in steps] != list(range(1, len(steps) + 1)):
        raise ValidationError("Step order must be consecutive.")
    for step in steps:
        step.full_clean(exclude=["version"])
        mappings = list(step.mappings.all())
        fixed = {Action.PROCESS: Selector.STAFF_HR}
        if step.selector == Selector.ROLE and not role_scope(step.reviewer_group):
            raise ValidationError(f"Step {step.order}: configure a department or branch workflow access profile for its responsible role.")
        if step.action in fixed and step.selector not in (fixed[step.action], Selector.ROLE):
            raise ValidationError("The final processing step requires eligible branch Staff HR.")
        if step.selector == Selector.STAFF_HR and step.action != Action.PROCESS:
            raise ValidationError("The Staff HR selector is reserved for processing.")
        if step.selector == Selector.LEGACY_DEPARTMENT and step.action != Action.FORWARD:
            raise ValidationError("The default department reviewer can only forward.")
        if step.selector == Selector.LEGACY_DIRECTOR and step.action != Action.APPROVE:
            raise ValidationError("The default branch approver can only approve or reject.")
        if step.selector not in (Selector.DEPARTMENT, Selector.OFFICE):
            if mappings:
                raise ValidationError(f"Step {step.order} does not use position mappings.")
            continue
        if not mappings:
            raise ValidationError(f"Select at least one position mapping for step {step.order}.")
        for mapping in mappings:
            position = mapping.position
            if not position.is_active or not position.office.is_active:
                raise ValidationError(f"Step {step.order} has an inactive position or office.")
            department = position.department
            if department and (department.office_id != position.office_id or not department.is_active):
                raise ValidationError(f"Step {step.order} has an invalid or inactive department.")
            if step.selector == Selector.DEPARTMENT and department is None:
                raise ValidationError(f"Step {step.order} requires positions with departments.")
            if mapping.scope_key != mapping_key(step.selector, position.office_id, position.department_id):
                raise ValidationError(f"Step {step.order} has a mismatched mapping.")


def requires_leave_default(keys, remove, before):
    return "leave" not in before and "leave" not in keys and any(
        key.startswith("leave:") for key in [*keys, *remove]
    )


def validate_applicability(keys, remove, before):
    allowed = dict(BINDINGS)
    if not keys or set(keys) & set(remove) or any(key not in allowed for key in keys + remove):
        raise ValidationError("Select valid, non-overlapping applicability changes.")
    if any(key in ("leave", "trip") for key in remove):
        raise ValidationError("Required defaults must be replaced with a published workflow.")
    if requires_leave_default(keys, remove, before):
        raise ValidationError("Publish a Default Leave workflow before publishing a Leave Category override.")


def apply_assignments(version, keys, remove, before):
    for key in keys:
        WorkflowBinding.objects.update_or_create(key=key, defaults={"version": version})
    WorkflowBinding.objects.filter(key__in=remove).delete()
    WorkflowRoutingBlock.objects.filter(key__in=[*keys, *remove]).delete()
    changes = {key: {"previous": before.get(key), "current": version.pk if key in keys else None}
               for key in keys + remove}
    return changes


def publish_locked(version, actor, keys, remove, before):
    if version.workflow.archived_at or version.archived_at:
        raise ValidationError("Archived workflows or versions cannot be published.")
    validate_version(version)
    validate_applicability(keys, remove, before)
    version.published_at = timezone.now()
    version.published_by = actor
    version.name_at_publication = version.workflow.name
    version.save(update_fields=["published_at", "published_by", "name_at_publication"])
    changes = apply_assignments(version, keys, remove, before)
    WorkflowPublication.objects.create(version=version, actor=actor, changes=changes)
    log_action(
        actor_user=actor, action=AuditLog.Action.UPDATE, entity_type="WorkflowVersion",
        object_id=version.pk, after_data=changes, reason="Published approval workflow.",
    )


@transaction.atomic
def bootstrap():
    lock_workflow_writes()
    before = binding_snapshot()
    if {"leave", "trip"}.issubset(before):
        return False
    if before:
        raise ValidationError("Applicability is partially configured. Review it before bootstrapping.")
    workflow = WorkflowDefinition.objects.create(name="Default Employee Request workflow")
    version = WorkflowVersion.objects.create(workflow=workflow, number=1)
    for order, (action, selector) in enumerate(DEFAULT_STEPS, 1):
        version.steps.create(order=order, action=action, selector=selector)
    publish_locked(version, None, ["leave", "trip"], [], before)
    return True
