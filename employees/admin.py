from django.contrib import admin
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.forms import ModelForm
from django.utils import timezone

from accounts.admin import AccountAdminWriteMixin

from core.permissions import scope_assignments
from .forms import EmployeeAssignmentForm
from .models import Employee, EmployeeAssignment, UserEmployeeLink
from .services.contract_scheduling import snapshot_employee_state


from .forms import EmployeeGenderFormMixin


class EmployeeAdminForm(EmployeeGenderFormMixin, ModelForm):
    class Meta:
        model = Employee
        fields = "__all__"

    def clean(self):
        cleaned_data = super().clean()
        if (
            self.instance.pk
            and self.instance.employment_status == Employee.EmploymentStatus.INACTIVE
            and cleaned_data.get("employment_status") == Employee.EmploymentStatus.ACTIVE
        ):
            from .services.lifecycle import _placement_errors, effective_primary_assignments

            assignments = effective_primary_assignments(self.instance)
            errors = (
                ["Activation requires exactly one valid primary assignment effective today."]
                if len(assignments) != 1
                else _placement_errors(assignments[0], timezone.localdate())
            )
            if errors:
                self.add_error("employment_status", ValidationError(errors))
        return cleaned_data


class UserEmployeeLinkInline(admin.TabularInline):
    model = UserEmployeeLink
    extra = 0
    autocomplete_fields = ("user",)
    fields = ("user", "is_primary", "created_at", "updated_at")
    readonly_fields = ("created_at", "updated_at")


@admin.register(Employee)
class EmployeeAdmin(AccountAdminWriteMixin, admin.ModelAdmin):
    form = EmployeeAdminForm
    list_display = ("employee_id", "full_name", "employment_type", "employment_status", "linked_accounts_count")
    list_filter = ("employment_type", "employment_status")
    search_fields = ("employee_id", "contract_number", "full_name", "work_email")
    inlines = [UserEmployeeLinkInline]
    exclude = ("user",)

    @admin.display(description="Linked accounts")
    def linked_accounts_count(self, obj):
        try:
            return obj.user_account_links.count()
        except Exception:
            return 0

    def save_model(self, request, obj, form, change):
        with transaction.atomic():
            previous = None
            if change:
                from .services.lifecycle import lock_employee_schedule_scope

                lock_employee_schedule_scope(obj.pk)
                previous = snapshot_employee_state(
                    Employee.objects.select_for_update().get(pk=obj.pk)
                )
            super().save_model(request, obj, form, change)
            from .services.lifecycle import transition_employee_state

            result = transition_employee_state(
                obj,
                previous_state=previous,
                actor_user=request.user,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
        if result.pending_reasons:
            self.message_user(request, f"Automatic scheduling pending: {result.pending_reason}", level=messages.WARNING)
        if result.created_count:
            self.message_user(request, f"Automatic scheduling created {result.created_count} schedule(s).", level=messages.SUCCESS)
        if result.cancelled_count:
            self.message_user(request, f"Automatic scheduling cancelled {result.cancelled_count} future schedule(s).")
        for blocker in result.blocking_conflicts:
            self.message_user(request, blocker, level=messages.ERROR)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(EmployeeAssignment)
class EmployeeAssignmentAdmin(admin.ModelAdmin):
    form = EmployeeAssignmentForm
    list_display = ("employee", "position", "assignment_type", "start_date", "end_date", "is_primary")
    list_filter = ("assignment_type", "is_primary", "position__office")
    search_fields = ("employee__employee_id", "employee__full_name", "position__position_title", "position__office__office_name")
    autocomplete_fields = ("employee", "position", "assigned_by")

    def get_form(self, request, obj=None, **kwargs):
        base_form = super().get_form(request, obj, **kwargs)

        class RequestScopedAssignmentForm(base_form):
            def __init__(self, *args, **form_kwargs):
                form_kwargs["user"] = request.user
                super().__init__(*args, **form_kwargs)

        return RequestScopedAssignmentForm

    def get_queryset(self, request):
        return scope_assignments(request.user, super().get_queryset(request))

    def save_model(self, request, obj, form, change):
        from .services.lifecycle import save_employee_assignment

        with transaction.atomic():
            if not obj.assigned_by_id:
                obj.assigned_by = request.user
            assignment, result, closed_assignments, before_data = save_employee_assignment(
                obj,
                transition_assignment_ids=form.primary_transition_assignment_ids,
                actor_user=request.user,
            )
            for closed in closed_assignments:
                old_assignment = closed["instance"]
                from audittrail.models import AuditLog
                from audittrail.services import log_action

                log_action(
                    actor_user=request.user,
                    office=old_assignment.position.office,
                    action=AuditLog.Action.UPDATE,
                    entity_type="EmployeeAssignment",
                    object_id=old_assignment.pk,
                    before_data=closed["before"],
                    after_data={
                        **closed["before"],
                        "end_date": str(old_assignment.end_date),
                    },
                    reason=f"Primary assignment explicitly closed for transfer effective {assignment.start_date}.",
                    ip_address=request.META.get("REMOTE_ADDR"),
                )
            from audittrail.models import AuditLog
            from audittrail.services import log_action

            log_action(
                actor_user=request.user,
                office=assignment.position.office,
                action=AuditLog.Action.CREATE if not change else AuditLog.Action.UPDATE,
                entity_type="EmployeeAssignment",
                object_id=assignment.pk,
                before_data=before_data,
                after_data={
                    "employee_id": assignment.employee_id,
                    "position_id": assignment.position_id,
                    "assignment_type": assignment.assignment_type,
                    "start_date": str(assignment.start_date),
                    "end_date": str(assignment.end_date) if assignment.end_date else None,
                    "is_primary": assignment.is_primary,
                },
                ip_address=request.META.get("REMOTE_ADDR"),
            )
            obj.pk = assignment.pk
        if result.pending_reasons:
            self.message_user(request, f"Automatic scheduling pending: {result.pending_reason}", level=messages.WARNING)
        if result.created_count:
            self.message_user(request, f"Automatic scheduling created {result.created_count} schedule(s).", level=messages.SUCCESS)
        for blocker in result.blocking_conflicts:
            self.message_user(request, blocker, level=messages.ERROR)

    def has_module_permission(self, request):
        return super().has_module_permission(request)

    def has_delete_permission(self, request, obj=None):
        return False
