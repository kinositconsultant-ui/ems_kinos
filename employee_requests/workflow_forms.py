from django import forms
from django.contrib.auth.models import Group
from django.forms import formset_factory

from organization.models import Department, Office

from .models import WorkflowStep
from .workflow_configuration import BINDINGS
from .workflows import Action, role_scope


class WorkflowNameForm(forms.Form):
    name = forms.CharField(max_length=120, label="Workflow Name", widget=forms.TextInput(attrs={"class": "form-control"}), error_messages={"required": "Enter a workflow name."})


class DraftStepForm(forms.Form):
    action = forms.ChoiceField(label="Required Action", widget=forms.Select(attrs={"class": "form-select"}), error_messages={"required": "Choose the required action for this step."}, choices=[
        ("", "Choose an action"),
        (Action.FORWARD, "Review & Forward"),
        (Action.APPROVE, "Approve / Reject"),
        (Action.PROCESS, "Process Approved Request"),
    ])
    reviewer_group = forms.ModelChoiceField(
        queryset=Group.objects.select_related("workflow_access_profile").order_by("name"),
        label="Responsible Role", widget=forms.Select(attrs={"class": "form-select"}),
        error_messages={"required": "Choose the responsible role for this step."},
    )

    def clean_reviewer_group(self):
        group = self.cleaned_data["reviewer_group"]
        if not role_scope(group):
            raise forms.ValidationError("Configure a department or branch workflow access profile for this role.")
        return group


DraftSteps = formset_factory(DraftStepForm, extra=0, can_order=True, can_delete=True, max_num=30, validate_max=True)


class PublishForm(forms.Form):
    bindings = forms.MultipleChoiceField(
        choices=BINDINGS, widget=forms.CheckboxSelectMultiple(attrs={"form": "workflow-draft"}),
        error_messages={"required": "Select at least one request type or Leave Category for this version."},
    )
    remove = forms.MultipleChoiceField(
        choices=BINDINGS[2:], widget=forms.CheckboxSelectMultiple(attrs={"form": "workflow-draft"}), required=False,
        label="Remove category overrides",
    )
    revision = forms.CharField(widget=forms.HiddenInput(attrs={"form": "workflow-draft"}))

    def __init__(self, *args, allow_empty=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["bindings"].required = not allow_empty
        self.fields["revision"].required = not allow_empty

    def clean(self):
        data = super().clean()
        if set(data.get("bindings", ())) & set(data.get("remove", ())):
            self.add_error("remove", "A Leave Category cannot be assigned and returned to the default in the same change.")
        return data


class ActivateVersionForm(forms.Form):
    bindings = forms.MultipleChoiceField(
        choices=BINDINGS, widget=forms.CheckboxSelectMultiple, label="Request applicability",
        error_messages={"required": "Select at least one request type or Leave Category."},
    )


class RoutingPreviewForm(forms.Form):
    office = forms.ModelChoiceField(
        queryset=Office.objects.filter(is_active=True), label="Submitted branch",
    )
    department = forms.ModelChoiceField(
        queryset=Department.objects.filter(is_active=True, office__is_active=True).select_related("office"),
        label="Requester department", required=False,
    )

    def clean(self):
        data = super().clean()
        office = data.get("office")
        department = data.get("department")
        if office and department and department.office_id != office.pk:
            self.add_error("department", "Choose a department in the submitted branch.")
        return data
