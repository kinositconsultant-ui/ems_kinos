from django.contrib import admin
from django.db.models import Q

from core.permissions import resolve_director_office, resolve_staff_hr_office, resolve_xefe_assignment

from .models import LeaveType, EmployeeRequest, RequestApproval, Notification


@admin.register(LeaveType)
class LeaveTypeAdmin(admin.ModelAdmin):
    list_display = ("code", "name", "category", "basis", "paid_status", "unit", "requires_approval", "is_active")
    list_filter = ("category", "basis", "paid_status", "unit", "requires_approval", "requires_attachment", "tracks_balance", "is_active")
    search_fields = ("code", "name", "description")
    fieldsets = (
        (None, {"fields": ("code", "name", "description", "category", "is_active")}),
        ("Configuration", {"fields": ("basis", "paid_status", "unit", "requires_approval", "requires_attachment", "attachment_instructions", "tracks_balance", "max_days_per_year")}),
    )

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(EmployeeRequest)
class EmployeeRequestAdmin(admin.ModelAdmin):
    list_display = ("request_number", "employee_assignment", "request_type", "status", "submitted_at", "processed_by")
    list_filter = ("request_type", "status", "submitted_at")
    search_fields = ("request_number", "employee_assignment__employee__employee_id", "employee_assignment__employee__full_name")
    readonly_fields = ("submitted_at", "created_at", "updated_at")

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if request.user.is_superuser:
            return queryset
        director_office = resolve_director_office(request.user)
        xefe = resolve_xefe_assignment(request.user)
        staff_office = resolve_staff_hr_office(request.user)
        direct_scope = Q(pk__in=[])
        if director_office:
            direct_scope |= Q(branch=director_office)
        if xefe:
            direct_scope |= Q(
                branch_id=xefe.position.office_id,
                employee_assignment__position__office_id=xefe.position.office_id,
                employee_assignment__position__department_id=xefe.position.department_id,
            )
        if staff_office:
            direct_scope |= Q(branch=staff_office)
        return queryset.filter(
            ~Q(request_type__in=EmployeeRequest.DIRECT_HR_TYPES) | direct_scope,
            workflow_version__isnull=True,
        )

    def has_change_permission(self, request, obj=None):
        if obj and obj.workflow_version_id:
            return False
        if obj and obj.request_type in EmployeeRequest.DIRECT_HR_TYPES and not request.user.is_superuser:
            return False
        return super().has_change_permission(request, obj)

    def has_add_permission(self, request):
        return False

    def get_readonly_fields(self, request, obj=None):
        return (*super().get_readonly_fields(request, obj), "request_type", "workflow_version",
                "workflow_category", "workflow_department", "workflow_position")

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RequestApproval)
class RequestApprovalAdmin(admin.ModelAdmin):
    list_display = ("request", "approver", "step_number", "decision", "assigned_at", "decided_at")
    list_filter = ("decision", "step_number")
    search_fields = ("request__request_number", "approver__username")
    readonly_fields = ("assigned_at",)

    def get_queryset(self, request):
        queryset = super().get_queryset(request).filter(request__workflow_version__isnull=True)
        if not request.user.is_superuser:
            queryset = queryset.exclude(request__request_type__in=EmployeeRequest.DIRECT_HR_TYPES)
        return queryset

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "request":
            queryset = EmployeeRequest.objects.filter(workflow_version__isnull=True)
            if not request.user.is_superuser:
                queryset = queryset.exclude(request_type__in=EmployeeRequest.DIRECT_HR_TYPES)
            kwargs["queryset"] = queryset
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ("recipient_user", "notification_type", "title", "channel", "delivery_status", "created_at", "read_at")
    list_filter = ("notification_type", "channel", "delivery_status", "created_at")
    search_fields = ("recipient_user__username", "title", "message")
    readonly_fields = ("created_at", "sent_at")

    def has_delete_permission(self, request, obj=None):
        return False
