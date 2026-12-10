"""Retirement plans for workflow configuration, with request history kept separately."""
from django.core.exceptions import ValidationError
from django.utils import timezone

from audittrail.models import AuditLog
from audittrail.services import log_action

from .models import (
    EmployeeRequest, WorkflowBinding, WorkflowEvent, WorkflowPublication, WorkflowRoutingBlock,
    WorkflowStep, WorkflowTask, WorkflowTaskAccount, WorkflowVersion,
)
from .workflow_configuration import BINDINGS
from .workflows import configuration_allowed


def retirement_plan(user, version, *, archive=False):
    workflow = version.workflow
    whole_workflow = archive or bool(version.published_at) or not workflow.versions.filter(
        published_at__isnull=False,
    ).exists()
    targets = list(workflow.versions.order_by("pk")) if whole_workflow else [version]
    version_ids = [target.pk for target in targets]
    references = EmployeeRequest.objects.filter(workflow_version_id__in=version_ids).count()
    tasks = WorkflowTask.objects.filter(step__version_id__in=version_ids)
    task_count = tasks.count()
    previously_used = any(target.first_used_at for target in targets)
    used = bool(references or task_count or previously_used)
    bindings = dict(WorkflowBinding.objects.filter(version_id__in=version_ids).order_by("key").values_list(
        "key", "version_id",
    ))
    publications = WorkflowPublication.objects.filter(version_id__in=version_ids)
    permission = "change_workflowdefinition" if archive else (
        "delete_workflowdefinition" if whole_workflow else "delete_workflowversion"
    )
    reason = ""
    if archive and workflow.archived_at:
        reason = "This workflow is already archived."
    elif not archive and used:
        reason = "This workflow has been used by a request. Archive it to keep its versions and request history."
    label = "Archive Workflow" if archive else ("Delete Workflow" if whole_workflow else "Delete Draft")
    labels = dict(BINDINGS)
    assignment_count = WorkflowTaskAccount.objects.filter(task__in=tasks).count() if task_count else 0
    event_count = WorkflowEvent.objects.filter(task__in=tasks).count() if task_count else 0
    publication_count = publications.count()
    return {
        "affected_routes": [(key, labels.get(key, key)) for key in bindings],
        "version_ids": version_ids, "whole_workflow": whole_workflow, "bindings": bindings,
        "targets": targets, "used": used, "requests": references, "tasks": task_count,
        "assignments": assignment_count, "events": event_count,
        "publications": publications, "publication_count": publication_count, "permission": permission,
        "reason": reason, "allowed": not reason and configuration_allowed(user, permission),
        "label": label, "archive": archive,
        "snapshot": [
            workflow.pk, workflow.name_revision, bool(workflow.archived_at), archive, whole_workflow,
            [[target.pk, target.revision, bool(target.published_at)] for target in targets], bindings,
            [references, task_count, assignment_count, event_count, publication_count],
        ],
    }


def block_assignments(bindings):
    changes = {}
    for key, previous in bindings.items():
        changed, _ = WorkflowBinding.objects.filter(pk=key, version_id=previous).delete()
        if changed != 1:
            raise ValidationError("An active assignment changed. Review the impact again.")
        WorkflowRoutingBlock.objects.get_or_create(key=key)
        changes[key] = {"previous": previous, "current": None}
    return changes


def retire_workflow(version, plan, actor):
    workflow = version.workflow
    changes = block_assignments(plan["bindings"])
    original = {
        "workflow_id": workflow.pk, "name": workflow.name,
        "versions": [{"id": v.pk, "number": v.number, "published_name": v.name_at_publication}
                     for v in plan["targets"]],
    }
    if plan["archive"]:
        workflow.archived_at = timezone.now()
        workflow.save(update_fields=["archived_at"])
    else:
        original["publication_history"] = [
            {**entry, "created_at": entry["created_at"].isoformat()}
            for entry in plan["publications"].values("id", "version_id", "actor_id", "created_at", "changes")
        ]
        plan["publications"].delete()
        WorkflowStep.objects.filter(version_id__in=plan["version_ids"]).delete()
        WorkflowVersion.objects.filter(pk__in=plan["version_ids"]).delete()
        if plan["whole_workflow"]:
            workflow.delete()
    log_action(
        actor_user=actor, action=AuditLog.Action.UPDATE if plan["archive"] else AuditLog.Action.DELETE,
        entity_type="WorkflowDefinition" if plan["whole_workflow"] else "WorkflowVersion",
        object_id=version.workflow_id if plan["whole_workflow"] else version.pk,
        before_data=original, after_data={"bindings": changes, "archived": plan["archive"]},
        reason="Archived workflow." if plan["archive"] else "Deleted unused workflow configuration.",
    )
def lifecycle_state(subject):
    return subject.archived_at.isoformat() if subject.archived_at else None


def latest_lifecycle_event(subject):
    return AuditLog.objects.filter(
        entity_type=type(subject).__name__, object_id=str(subject.pk),
    ).order_by("-pk").values_list("pk", flat=True).first()


def version_archive_plan(version):
    bindings = dict(WorkflowBinding.objects.filter(version=version).order_by("key").values_list("key", "version_id"))
    labels = dict(BINDINGS)
    return bindings, [(key, labels.get(key, key)) for key in bindings]


def archive_version(version, bindings, actor):
    changes = block_assignments(bindings)
    WorkflowVersion.objects.filter(pk=version.pk).update(archived_at=timezone.now())
    log_action(
        actor_user=actor, action=AuditLog.Action.UPDATE, entity_type="WorkflowVersion", object_id=version.pk,
        before_data={"workflow_id": version.workflow_id, "version": version.number},
        after_data={"archived": True, "bindings": changes}, reason="Archived workflow version.",
    )


def restore_archived(subject, actor):
    previous = lifecycle_state(subject)
    # Archival metadata is independent of the immutable published version.
    type(subject).objects.filter(pk=subject.pk).update(archived_at=None)
    log_action(
        actor_user=actor, action=AuditLog.Action.UPDATE, entity_type=type(subject).__name__,
        object_id=subject.pk, before_data={"archived_at": previous},
        after_data={"archived": False}, reason="Restored workflow version." if isinstance(subject, WorkflowVersion)
        else "Restored workflow.",
    )
