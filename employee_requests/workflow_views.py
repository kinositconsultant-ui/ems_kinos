from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Group
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.db.models.deletion import ProtectedError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.http import require_POST

from .workflow_lock import lock_workflow_writes
from audittrail.models import AuditLog
from audittrail.services import log_action
from core.permissions import can_manage_groups
from employees.models import EmployeeAssignment
from organization.models import Position

from .forms import DecisionForm
from .models import EmployeeRequest, WorkflowBinding, WorkflowDefinition, WorkflowRoutingBlock, WorkflowTask, WorkflowVersion
from .workflow_configuration import BINDINGS, apply_assignments, binding_snapshot, publish_locked, requires_leave_default, validate_applicability, validate_version
from .workflow_lifecycle import archive_version, latest_lifecycle_event, lifecycle_state, restore_archived, retire_workflow, retirement_plan, version_archive_plan
from .workflow_forms import ActivateVersionForm, DraftSteps, PublishForm, RoutingPreviewForm, WorkflowNameForm
from .workflows import (
    Action, Scope, Selector, account_tasks, can_act, can_reassign, candidates, configuration_allowed,
    reassign, record_action, role_scope, routing_issue,
)

MANAGE = "manage_workflow_drafts"
PUBLISH = "publish_workflows"
CHANGE_DEFINITION = "change_workflowdefinition"
SIGNING_SALT = "employee-requests.workflow-publication"
DELETE_SALT = "employee-requests.workflow-retirement"
VERSION_SALT = "employee-requests.workflow-version-transition"
NAME_SALT = "employee-requests.workflow-name"


def workspace_allowed(user):
    return any(configuration_allowed(user, permission) for permission in (
        MANAGE, PUBLISH, CHANGE_DEFINITION, "delete_workflowdefinition", "delete_workflowversion",
    ))


def require_access(user, permission):
    if not configuration_allowed(user, permission):
        raise PermissionDenied


def return_draft_id(request):
    return_to = request.GET.get("return_to", "")
    return int(return_to) if return_to.isascii() and return_to.isdigit() and len(return_to) <= 18 else None


def version_url(version_id, return_to=None):
    url = reverse("employee_requests:workflow-version", args=[version_id])
    return f"{url}?{urlencode({'return_to': return_to})}" if return_to else url


@login_required
def workflow_list(request):
    if not workspace_allowed(request.user):
        raise PermissionDenied
    archived = request.GET.get("archived") == "1"
    setup_leave = request.GET.get("setup") == "leave"
    return_to = return_draft_id(request) if setup_leave else None
    form = WorkflowNameForm(
        request.POST if request.method == "POST" else None,
        initial={"name": "Default Leave workflow"} if setup_leave else None,
    )
    if request.method == "POST":
        require_access(request.user, MANAGE)
        if form.is_valid():
            with transaction.atomic():
                lock_workflow_writes()
                workflow, created = WorkflowDefinition.objects.get_or_create(name=form.cleaned_data["name"])
                if created:
                    version = workflow.versions.create(
                        number=1, draft_applicability={"bindings": ["leave"]} if setup_leave else {},
                    )
                    return redirect(version_url(version.pk, return_to))
                form.add_error("name", "A workflow with this name already exists.")
    workflows = WorkflowDefinition.objects.filter(archived_at__isnull=not archived).prefetch_related("versions").order_by("name")
    bindings = binding_snapshot()
    for workflow in workflows:
        for version in workflow.versions.all():
            version.active_routes = [label for key, label in BINDINGS if bindings.get(key) == version.pk]
    return render(request, "employee_requests/builder/index.html", {
        "page_title": "Workflow Builder",
        "workflows": workflows,
        "archived": archived,
        "unconfigured_routes": [
            dict(BINDINGS).get(key, key) for key in WorkflowRoutingBlock.objects.order_by("key").values_list("key", flat=True)
        ] if not archived else [],
        "bindings": binding_snapshot(),
        "form": form, "setup_leave": setup_leave, "return_to": return_to,
        "can_manage": configuration_allowed(request.user, MANAGE),
        "can_edit": configuration_allowed(request.user, MANAGE) or configuration_allowed(request.user, CHANGE_DEFINITION),
        "can_restore_workflow": configuration_allowed(request.user, CHANGE_DEFINITION),
    })


def prepare_draft(workflow, source=None):
    existing = workflow.versions.filter(published_at__isnull=True).order_by("-number").first()
    if existing:
        return existing, False
    source = source or workflow.versions.filter(published_at__isnull=False, archived_at__isnull=True).order_by("-number").first()
    number = (workflow.versions.aggregate(number=Max("number"))["number"] or 0) + 1
    bindings = binding_snapshot()
    draft = workflow.versions.create(number=number, draft_applicability={
        "bindings": [key for key, version_id in bindings.items() if source and version_id == source.pk],
    })
    if source:
        for step in source.steps.prefetch_related("mappings"):
            copy = draft.steps.create(
                order=step.order, action=step.action, selector=step.selector,
                reviewer_group_id=step.reviewer_group_id, group_scope=step.group_scope,
            )
            for mapping in step.mappings.all():
                copy.mappings.create(position=mapping.position, scope_key=mapping.scope_key)
    return draft, True


@login_required
@require_POST
def workflow_edit(request, pk):
    can_manage = configuration_allowed(request.user, MANAGE)
    if not can_manage:
        require_access(request.user, CHANGE_DEFINITION)
    with transaction.atomic():
        lock_workflow_writes()
        workflow = get_object_or_404(WorkflowDefinition.objects.select_for_update(), pk=pk)
        if workflow.archived_at:
            raise PermissionDenied("Archived workflows cannot be edited.")
        if not can_manage:
            version = workflow.versions.order_by("-number").first()
            if version is None:
                raise Http404
            return redirect(version_url(version.pk) + "?edit_name=1")
        source_pk = request.POST.get("source")
        if source_pk and (not source_pk.isascii() or not source_pk.isdigit() or len(source_pk) > 18):
            raise Http404
        source = get_object_or_404(workflow.versions, pk=source_pk, published_at__isnull=False, archived_at__isnull=True) if source_pk else None
        draft, created = prepare_draft(workflow, source)
        if not created and (source or workflow.versions.filter(published_at__isnull=False).exists()):
            messages.info(request, "Opened the existing draft. Its saved edits were kept.")
        return redirect(version_url(draft.pk))


def validate_workflow_name(workflow, name):
    if WorkflowDefinition.objects.filter(name=name).exclude(pk=workflow.pk).exists():
        raise ValidationError("A workflow with this name already exists.")


def save_workflow_name(workflow, name, actor):
    if name == workflow.name:
        return
    validate_workflow_name(workflow, name)
    previous = workflow.name
    workflow.name = name
    workflow.name_revision += 1
    workflow.save(update_fields=["name", "name_revision"])
    log_action(
        actor_user=actor, action=AuditLog.Action.UPDATE, entity_type="WorkflowDefinition",
        object_id=workflow.pk, before_data={"name": previous}, after_data={"name": name},
        reason="Renamed workflow.",
    )


def editor_name_form(version, data=None, *, current_only=False):
    name = version.workflow.name if current_only else (version.proposed_name or version.workflow.name)
    form = WorkflowNameForm(data, initial={"name": name})
    form.fields["name"].widget.attrs["form"] = "workflow-draft"
    return form


def draft_forms(version, data=None):
    initial = [
        {"action": step.action, "ORDER": step.order, "reviewer_group": step.reviewer_group_id}
        for step in version.steps.all()
    ]
    return DraftSteps(data, initial=initial, prefix="steps")


def save_draft(version, forms, applicability, proposed_name):
    version.steps.all().delete()
    for number, form in enumerate(forms.ordered_forms, 1):
        data = form.cleaned_data
        version.steps.create(
            order=number, action=data["action"], selector=Selector.ROLE,
            reviewer_group=data["reviewer_group"],
        )
    version.revision += 1
    version.draft_applicability = applicability
    version.proposed_name = proposed_name
    version.save(update_fields=["revision", "draft_applicability", "proposed_name"])


def publication_summary(version, form, current_bindings, proposed_name):
    selected = form.cleaned_data["bindings"]
    removed = form.cleaned_data["remove"]
    labels = dict(BINDINGS)
    versions = {
        item.pk: item for item in WorkflowVersion.objects.filter(pk__in=current_bindings.values()).select_related("workflow")
    }
    summary = []
    for key in selected + removed:
        current = versions.get(current_bindings.get(key))
        future = f"{proposed_name} (version {version.number})" if key in selected else "Default Leave workflow"
        previous = f"{current.workflow.name} (version {current.number})" if current else "No separate assignment"
        summary.append((labels[key], previous, future))
    return summary


def routing_preview(version, office, department):
    position = Position(office=office, department=department)
    sample = EmployeeRequest(
        employee_assignment=EmployeeAssignment(position=position),
        branch=position.office, workflow_department=position.department,
    )
    rows = []
    approvals = set()
    for step in version.steps.all():
        task = WorkflowTask(request=sample, step=step)
        eligible, issue = candidates(task)
        if step.action == Action.APPROVE and eligible:
            employee = next(iter(eligible))
            if employee in approvals:
                issue = "This employee already covers an earlier approval."
            approvals.add(employee)
        rows.append((step, issue or f"{sum(map(len, eligible.values()))} eligible account(s)"))
    return rows


def publication_state(version, bindings):
    blocks = list(WorkflowRoutingBlock.objects.order_by("key").values_list("key", flat=True))
    return [version.pk, version.revision, bindings, version.workflow.name_revision, blocks]


def read_signature(value, salt, message):
    try:
        return signing.loads(value or "", salt=salt)
    except signing.BadSignature as exc:
        raise ValidationError(message) from exc


@login_required
def workflow_version(request, pk):
    if not workspace_allowed(request.user):
        raise PermissionDenied
    version = get_object_or_404(WorkflowVersion.objects.select_related("workflow"), pk=pk)
    forms = draft_forms(version)
    can_manage = configuration_allowed(request.user, MANAGE)
    can_publish = configuration_allowed(request.user, PUBLISH)
    can_rename = configuration_allowed(request.user, CHANGE_DEFINITION)
    name_only = request.GET.get("edit_name") == "1" and can_rename
    name_form = editor_name_form(version, current_only=name_only)
    bindings = binding_snapshot()
    publication = PublishForm(initial={
        "revision": signing.dumps(publication_state(version, bindings), salt=SIGNING_SALT),
        **version.draft_applicability,
    })
    return_to = return_draft_id(request)
    preview_values = request.GET if "office" in request.GET or "department" in request.GET else None
    preview = RoutingPreviewForm(preview_values)
    errors = []
    missing_leave = False
    if request.method == "POST":
        event = request.POST.get("event")
        if event == "save_name":
            require_access(request.user, CHANGE_DEFINITION)
        else:
            require_access(request.user, PUBLISH if event in ("summary", "publish") else MANAGE)
        try:
            with transaction.atomic():
                lock_workflow_writes()
                version = get_object_or_404(WorkflowVersion.objects.select_for_update(), pk=pk)
                bindings = binding_snapshot()
                current = publication_state(version, bindings)
                if version.workflow.archived_at or version.archived_at:
                    raise ValidationError("Archived workflows or versions cannot be edited or published.")
                if event == "clone":
                    if not version.published_at:
                        raise ValidationError("Select a published version to edit.")
                    draft, _ = prepare_draft(version.workflow, version)
                    return redirect(version_url(draft.pk))
                if event == "save_name":
                    name_only = name_only or bool(version.published_at)
                    name_form = editor_name_form(version, request.POST, current_only=True)
                    if not name_form.is_valid():
                        raise ValidationError("Check the workflow name.")
                    try:
                        expected = read_signature(request.POST.get("name_revision"), NAME_SALT, "Reopen the editor before saving the name.")
                        if expected != [version.workflow_id, version.workflow.name_revision]:
                            raise ValidationError("The name changed. Reopen the editor before saving the name.")
                        if version.proposed_name and can_manage:
                            if request.POST.get("draft_revision") != str(version.revision):
                                raise ValidationError("The draft changed. Reopen the editor before saving the name.")
                            version.proposed_name = ""
                            version.revision += 1
                            version.save(update_fields=["proposed_name", "revision"])
                        save_workflow_name(version.workflow, name_form.cleaned_data["name"], request.user)
                    except ValidationError as exc:
                        name_form.add_error("name", exc)
                        raise ValidationError("The workflow name was not saved.") from exc
                    messages.success(request, "Workflow name saved. Routing and published versions are unchanged.")
                    return redirect(version_url(pk, return_to))
                if version.published_at:
                    raise ValidationError("Published versions are immutable. Choose Edit Workflow to open a draft.")
                if event not in ("save", "summary", "publish"):
                    raise Http404
                publication = PublishForm(request.POST, allow_empty=event == "save")
                editing = event == "save" or (event == "summary" and can_manage)
                proposed_name = version.proposed_name or version.workflow.name
                name_valid = True
                if editing:
                    forms = draft_forms(version, request.POST)
                    if "name" in request.POST:
                        require_access(request.user, CHANGE_DEFINITION)
                        name_form = editor_name_form(version, request.POST)
                        name_valid = name_form.is_valid()
                        if name_valid:
                            proposed_name = name_form.cleaned_data["name"]
                            try:
                                expected = read_signature(request.POST.get("name_revision"), NAME_SALT, "Reopen the editor before saving the name.")
                                if expected != [version.workflow_id, version.workflow.name_revision]:
                                    raise ValidationError("The name changed. Reopen the editor before saving.")
                                validate_workflow_name(version.workflow, proposed_name)
                            except ValidationError as exc:
                                name_form.add_error("name", exc)
                                name_valid = False
                steps_valid = forms.is_valid() if editing else True
                applicability_valid = publication.is_valid()
                if steps_valid and applicability_valid and name_valid:
                    if editing and request.POST.get("draft_revision") != str(version.revision):
                        raise ValidationError("This draft changed. Reopen it before saving.")
                    keys = publication.cleaned_data["bindings"]
                    remove = publication.cleaned_data["remove"]
                    if event != "save":
                        signed = read_signature(
                            publication.cleaned_data["revision"], SIGNING_SALT,
                            "Reopen the draft and review publication again.",
                        )
                        if signed != current:
                            raise ValidationError("The draft or its applicability changed. Reopen the draft.")
                        missing_leave = requires_leave_default(keys, remove, bindings)
                        if missing_leave and event == "summary" and editing:
                            save_draft(version, forms, {"bindings": keys, "remove": remove}, proposed_name if proposed_name != version.workflow.name else "")
                            messages.info(request, "Draft saved. Set up a Default Leave workflow before publishing this override.")
                            return redirect(version_url(pk, return_to))
                        validate_applicability(keys, remove, bindings)
                    if editing:
                        save_draft(version, forms, {"bindings": keys, "remove": remove}, proposed_name if proposed_name != version.workflow.name else "")
                    if event == "save":
                        messages.success(request, "Draft saved. New requests continue to use the published workflows.")
                        return redirect(version_url(pk, return_to))
                    if version.steps.exclude(selector=Selector.ROLE).exists():
                        raise ValidationError("Choose a responsible role for each step and save the draft before publishing.")
                    if proposed_name != version.workflow.name:
                        require_access(request.user, CHANGE_DEFINITION)
                        validate_workflow_name(version.workflow, proposed_name)
                    if event == "summary":
                        validate_version(version)
                        current = publication_state(version, bindings)
                        return render(request, "employee_requests/builder/publish.html", {
                            "version": version, "summary": publication_summary(version, publication, bindings, proposed_name),
                            "proposed_name": proposed_name,
                            "revision": signing.dumps(current, salt=SIGNING_SALT),
                            "confirmation": signing.dumps([current, keys, remove, proposed_name], salt=SIGNING_SALT),
                            "selected_keys": keys, "removed_keys": remove, "return_to": return_to,
                            "back_to_draft": version_url(version.pk, return_to),
                        })
                    confirmed = read_signature(
                        request.POST.get("confirmation"), SIGNING_SALT,
                        "Review the publication summary before publishing.",
                    )
                    if confirmed != [current, keys, remove, proposed_name]:
                        raise ValidationError("The publication selections changed. Review the summary again.")
                    save_workflow_name(version.workflow, proposed_name, request.user)
                    publish_locked(version, request.user, keys, remove, bindings)
                    messages.success(request, "Workflow published.")
                    return redirect(version_url(pk, return_to))
        except ValidationError as exc:
            errors = exc.messages
            version.refresh_from_db()
        except IntegrityError:
            errors = ["This workflow changed while saving. Reopen it and try again."]
            version.refresh_from_db()
    route = routing_preview(version, **preview.cleaned_data) if preview.is_valid() else []
    group_settings_url = reverse("group-list") if can_manage_groups(request.user) else ""
    scope_labels = {
        Scope.DEPARTMENT: "Requester's department within the submitted branch.",
        Scope.OFFICE: "Requester's submitted branch.",
    }
    roles = {
        group.pk: {
            "scope": scope_labels.get(role_scope(group), ""),
            "settings": reverse("group-update", args=[group.pk]) if group_settings_url else "",
        }
        for group in Group.objects.select_related("workflow_access_profile")
    } if can_manage or can_publish else {}
    split_bindings = [
        (dict(BINDINGS).get(key, key), number)
        for key, number in WorkflowBinding.objects.filter(version__workflow_id=version.workflow_id)
        .order_by("key").values_list("key", "version__number")
    ]
    return render(request, "employee_requests/builder/editor.html", {
        "page_title": version.workflow.name,
        "version": version, "forms": forms, "publication": publication, "errors": errors,
        "can_manage": can_manage, "can_publish": can_publish, "preview": preview, "route": route,
        "deletion": retirement_plan(request.user, version),
        "can_archive": not version.workflow.archived_at and configuration_allowed(request.user, CHANGE_DEFINITION),
        "can_archive_version": version.published_at and not version.archived_at
        and configuration_allowed(request.user, CHANGE_DEFINITION),
        "can_restore_version": version.archived_at and configuration_allowed(request.user, CHANGE_DEFINITION),
        "can_restore_workflow": version.workflow.archived_at and configuration_allowed(request.user, CHANGE_DEFINITION),
        "can_activate": version.published_at and not version.archived_at and not version.workflow.archived_at and can_publish,
        "can_rename": can_rename,
        "can_edit": can_manage or can_rename,
        "name_only": name_only, "name_form": name_form, "split_bindings": split_bindings,
        "name_revision": signing.dumps([version.workflow_id, version.workflow.name_revision], salt=NAME_SALT),
        "roles": roles, "group_settings_url": group_settings_url,
        "active_applicability": [label for key, label in BINDINGS if bindings.get(key) == version.pk],
        "missing_leave": missing_leave or (not version.published_at and requires_leave_default(
            version.draft_applicability.get("bindings", []), version.draft_applicability.get("remove", []), bindings,
        )),
        "return_to": return_to,
    })


@login_required
def workflow_delete(request, pk, archive=False):
    version = get_object_or_404(WorkflowVersion.objects.select_related("workflow"), pk=pk)
    plan = retirement_plan(request.user, version, archive=archive)
    require_access(request.user, plan["permission"])
    error = ""
    if request.method == "POST":
        try:
            with transaction.atomic():
                lock_workflow_writes()
                version = get_object_or_404(WorkflowVersion.objects.select_for_update(), pk=pk)
                plan = retirement_plan(request.user, version, archive=archive)
                require_access(request.user, plan["permission"])
                if plan["reason"]:
                    raise ValidationError(plan["reason"])
                confirmed = read_signature(
                    request.POST.get("confirmation"), DELETE_SALT,
                    "Open this workflow's confirmation page before proceeding.",
                )
                if confirmed != plan["snapshot"]:
                    raise ValidationError("This workflow or its assignments changed. Review the impact again.")
                retire_workflow(version, plan, request.user)
                message = "Workflow archived." if archive else (
                    "Workflow deleted." if plan["whole_workflow"] else "Draft deleted."
                )
                messages.success(request, message)
                return redirect("employee_requests:workflow-list")
        except ProtectedError:
            error = "This workflow is referenced and cannot be deleted."
        except ValidationError as exc:
            error = " ".join(exc.messages)
    return render(request, "employee_requests/builder/delete.html", {
        "version": version, "deletion": plan, "error": error,
        "can_archive": plan["used"] and not version.workflow.archived_at
        and configuration_allowed(request.user, CHANGE_DEFINITION),
        "confirmation": signing.dumps(plan["snapshot"], salt=DELETE_SALT),
    }, status=409 if error or plan["reason"] else 200)


@login_required
def workflow_version_transition(request, pk, operation):
    require_access(request.user, CHANGE_DEFINITION)
    parent = operation == "restore_workflow"
    archiving = operation == "archive_version"
    model = WorkflowDefinition if parent else WorkflowVersion

    def state(subject):
        bindings, routes = version_archive_plan(subject) if archiving else ({}, [])
        error = ""
        if archiving and (not subject.published_at or subject.archived_at):
            error = "Only a published, non-archived version can be archived."
        elif not archiving and not subject.archived_at:
            error = "This workflow or version is already restored."
        elif not archiving:
            scope = {"version__workflow_id": subject.pk} if parent else {"version_id": subject.pk}
            if WorkflowBinding.objects.filter(**scope).exists():
                error = "This archived item still has active assignments. Resolve them before restoring it."
        snapshot = [operation, subject.pk, lifecycle_state(subject), bindings, latest_lifecycle_event(subject)]
        return snapshot, bindings, routes, error

    subject = get_object_or_404(model, pk=pk)
    snapshot, bindings, routes, unavailable = state(subject)
    error = ""
    if request.method == "POST":
        try:
            with transaction.atomic():
                lock_workflow_writes()
                subject = get_object_or_404(model.objects.select_for_update(), pk=pk)
                snapshot, bindings, routes, unavailable = state(subject)
                if unavailable:
                    raise ValidationError(unavailable)
                token = read_signature(request.POST.get("confirmation"), VERSION_SALT, "Open the confirmation page before continuing.")
                if token != snapshot:
                    raise ValidationError("The archive state or active assignments changed. Review the impact again.")
                if archiving:
                    archive_version(subject, bindings, request.user)
                else:
                    restore_archived(subject, request.user)
                messages.success(request, "Workflow restored." if parent else "Version archived." if archiving else "Version restored.")
                return redirect("employee_requests:workflow-list" if parent else version_url(subject.pk))
        except ValidationError as exc:
            error = " ".join(exc.messages)
    return render(request, "employee_requests/builder/version_transition.html", {
        "label": "Restore Workflow" if parent else "Archive Version" if archiving else "Restore Version",
        "parent": parent, "archiving": archiving, "subject": subject,
        "routes": routes, "unavailable": unavailable, "error": error,
        "confirmation": signing.dumps(snapshot, salt=VERSION_SALT),
    }, status=409 if error or unavailable else 200)


@login_required
def workflow_activate_version(request, pk):
    require_access(request.user, PUBLISH)
    version = get_object_or_404(WorkflowVersion, pk=pk)
    form = ActivateVersionForm(request.POST if request.method == "POST" else None)
    summary = []
    selected = []
    error = ""

    def eligibility(current):
        if current.workflow.archived_at:
            return "Restore the parent workflow before activating this version."
        if current.archived_at:
            return "Restore this version before activating it."
        if not current.published_at:
            return "Publish the draft before it can serve new requests."
        return ""

    unavailable = eligibility(version)
    bindings = binding_snapshot()
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                lock_workflow_writes()
                version = get_object_or_404(WorkflowVersion.objects.select_for_update(), pk=pk)
                unavailable = eligibility(version)
                if unavailable:
                    raise ValidationError(unavailable)
                bindings = binding_snapshot()
                selected = form.cleaned_data["bindings"]
                validate_applicability(selected, [], bindings)
                current_state = publication_state(version, bindings)
                blocked = set(current_state[-1])
                snapshot = ["activate", current_state, selected,
                            latest_lifecycle_event(version), latest_lifecycle_event(version.workflow)]
                if request.POST.get("event") == "activate":
                    token = read_signature(request.POST.get("confirmation"), VERSION_SALT, "Review the proposed assignments before activating.")
                    if token != snapshot:
                        raise ValidationError("The selected assignments or version changed. Review the impact again.")
                    changes = [key for key in selected if bindings.get(key) != version.pk
                               or key in blocked]
                    if changes:
                        audit = apply_assignments(version, changes, [], bindings)
                        log_action(
                            actor_user=request.user, action=AuditLog.Action.UPDATE, entity_type="WorkflowVersion",
                            object_id=version.pk, after_data={"bindings": audit}, reason="Activated published workflow version.",
                        )
                    messages.success(request, "Active assignments saved." if changes else "These routes already use this version.")
                    return redirect(version_url(pk))
                if request.POST.get("event") != "review":
                    raise Http404
                current_versions = {
                    item.pk: item for item in WorkflowVersion.objects.filter(pk__in=bindings.values()).select_related("workflow")
                }
                labels = dict(BINDINGS)
                for key in selected:
                    owner = current_versions.get(bindings.get(key))
                    if key in blocked:
                        current = "Unconfigured"
                    elif owner:
                        current = f"{owner.workflow.name} (version {owner.number})"
                    elif key.startswith("leave:") and "leave" in bindings:
                        current = "Default Leave workflow"
                    else:
                        current = "No explicit assignment"
                    summary.append((labels[key], current))
                return render(request, "employee_requests/builder/activate_version.html", {
                    "version": version, "summary": summary, "selected": selected,
                    "confirmation": signing.dumps(snapshot, salt=VERSION_SALT),
                })
        except ValidationError as exc:
            error = " ".join(exc.messages)
        except IntegrityError:
            error = "An assignment changed while saving. Review the impact again."
    return render(request, "employee_requests/builder/activate_version.html", {
        "version": version, "form": form, "unavailable": unavailable, "error": error,
        "can_restore_workflow": configuration_allowed(request.user, CHANGE_DEFINITION),
    }, status=409 if error or unavailable else 200)


@login_required
def workflow_inbox(request):
    return render(request, "employee_requests/workflow_inbox.html", {
        "page_title": "Workflow Tasks", "tasks": account_tasks(request.user),
    })


@login_required
def workflow_task_detail(request, pk):
    task = get_object_or_404(WorkflowTask.objects.select_related("request", "step"), pk=pk)
    if task.step.action == Action.PROCESS or not can_act(request.user, task):
        raise PermissionDenied
    return render(request, "employee_requests/workflow_task_detail.html", {
        "task": task, "timeline": task.request.workflow_tasks.select_related("step"),
    })


@login_required
@require_POST
def workflow_action(request, pk, outcome):
    get_object_or_404(WorkflowTask, pk=pk)
    form = DecisionForm(request.POST)
    if not form.is_valid():
        return render(request, "employee_requests/workflow_action_error.html", {"errors": form.errors}, status=400)
    record_action(request.user, pk, outcome, form.cleaned_data["decision_note"])
    messages.success(request, "Workflow action recorded.")
    return redirect("employee_requests:workflow-inbox")


@login_required
def workflow_reassign(request, pk):
    task = get_object_or_404(WorkflowTask.objects.select_related("request", "step"), pk=pk)
    if not can_reassign(request.user, task):
        raise PermissionDenied
    eligible, issue = candidates(task, allow_multiple=True)
    issue = issue or routing_issue(task)
    employees = [
        (employee_id, str(accounts[0].employee_account_link.employee))
        for employee_id, accounts in eligible.items()
    ] if task.step.action != Action.PROCESS else []
    error = ""
    if request.method == "POST":
        try:
            employee_id = int(request.POST["employee"]) if request.POST.get("employee") else None
            reassign(request.user, pk, employee_id, request.POST.get("reason", ""))
            messages.success(request, "Workflow task reassigned.")
            return redirect("employee_requests:workflow-reassign", pk=pk)
        except (ValueError, ValidationError) as exc:
            error = str(exc)
    return render(request, "employee_requests/workflow_reassign.html", {
        "page_title": "Reassign workflow task", "task": task, "employees": employees,
        "issue": issue, "error": error,
    })
