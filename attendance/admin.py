from django.contrib import admin
from django.db.models.functions import Coalesce
from django.shortcuts import redirect

from core.permissions import is_it_admin_user
from .models import (
    Shift, EmployeeSchedule, AttendanceDevice, FaceTemplate,
    FaceVerificationLog, AttendancePolicy, AttendanceRecord,
    AttendanceEvent, Holiday,
)
from .forms import AttendancePolicyForm
from .views import _scope_verification_history, attendance_write_error, scope_attendance_registry, scope_schedules


@admin.register(Shift)
class ShiftAdmin(admin.ModelAdmin):
    list_display = ("shift_code", "name", "office", "start_time", "end_time", "is_active")
    list_filter = ("office", "is_active", "crosses_midnight")
    search_fields = ("shift_code", "name", "office__office_name")

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return scope_attendance_registry(request.user, super().get_queryset(request), include_shared=False)

    def add_view(self, request, form_url="", extra_context=None):
        return redirect("attendance:shift-create")

    def change_view(self, request, object_id, form_url="", extra_context=None):
        return redirect("attendance:shift-update", pk=object_id)


@admin.register(EmployeeSchedule)
class EmployeeScheduleAdmin(admin.ModelAdmin):
    list_display = ("work_date", "employee_assignment", "shift", "scheduled_start_at", "scheduled_end_at", "status")
    list_filter = ("work_date", "status", "shift__office")
    search_fields = ("employee_assignment__employee__employee_id", "employee_assignment__employee__full_name")
    autocomplete_fields = ("employee_assignment", "shift", "assigned_by")

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return scope_schedules(request.user, super().get_queryset(request))

    def add_view(self, request, form_url="", extra_context=None):
        return redirect("attendance:schedule-create")

    def change_view(self, request, object_id, form_url="", extra_context=None):
        return redirect("attendance:schedule-detail", pk=object_id)


@admin.register(AttendanceDevice)
class AttendanceDeviceAdmin(admin.ModelAdmin):
    list_display = ("device_code", "device_name", "office", "device_type", "status", "last_seen_at")
    list_filter = ("office", "device_type", "status")
    search_fields = ("device_code", "device_name", "office__office_name")

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(FaceTemplate)
class FaceTemplateAdmin(admin.ModelAdmin):
    list_display = ("employee", "provider", "model_version", "status", "enrolled_at", "retention_until")
    list_filter = ("provider", "status", "model_version")
    search_fields = ("employee__employee_id", "employee__full_name")
    exclude = ("encrypted_template",)

    def has_add_permission(self, request):
        # Biometric enrollment should use a dedicated, permission-checked workflow.
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(FaceVerificationLog)
class FaceVerificationLogAdmin(admin.ModelAdmin):
    list_display = (
        "occurred_at", "attempted_employee", "legacy_verification_subject", "device",
        "event_type", "match_result", "liveness_result", "liveness_score",
    )
    list_filter = ("event_type", "match_result", "liveness_result", "device__office")
    search_fields = ("verification_employee_code", "device__device_code", "failure_reason")
    readonly_fields = tuple(field.name for field in FaceVerificationLog._meta.fields)

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related("attempted_employee", "employee", "device").annotate(
            verification_employee_code=Coalesce("attempted_employee__employee_id", "employee__employee_id"),
        )
        return _scope_verification_history(request.user, queryset)

    def get_list_filter(self, request):
        if request.user.is_superuser or is_it_admin_user(request.user):
            return self.list_filter
        return self.list_filter[:-1]

    def get_readonly_fields(self, request, obj=None):
        if (
            obj and obj.attempted_employee_id and obj.employee_id
            and obj.attempted_employee_id != obj.employee_id
            and not (request.user.is_superuser or is_it_admin_user(request.user))
        ):
            return tuple(
                "different_biometric_employee" if field == "employee" else field
                for field in self.readonly_fields
            )
        return self.readonly_fields

    def get_exclude(self, request, obj=None):
        if "different_biometric_employee" in self.get_readonly_fields(request, obj):
            return ("employee",)
        return super().get_exclude(request, obj)

    @admin.display(description="Biometrically matched employee")
    def different_biometric_employee(self, obj):
        return "Different employee"

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AttendancePolicy)
class AttendancePolicyAdmin(admin.ModelAdmin):
    form = AttendancePolicyForm
    list_display = ("policy_name", "office", "shift", "closing_rule", "effective_from", "effective_until", "require_liveness", "is_active")
    list_filter = ("office", "require_liveness", "is_active")

    def get_queryset(self, request):
        return scope_attendance_registry(request.user, super().get_queryset(request)).select_related("office", "shift")

    def get_form(self, request, obj=None, **kwargs):
        form_class = super().get_form(request, obj, **kwargs)

        class ScopedPolicyForm(form_class):
            def __init__(self, *args, **form_kwargs):
                super().__init__(*args, user=request.user, **form_kwargs)

        return ScopedPolicyForm

    def has_add_permission(self, request):
        return super().has_add_permission(request) and not attendance_write_error(request.user, self.model)

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and not attendance_write_error(request.user, self.model)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AttendanceRecord)
class AttendanceRecordAdmin(admin.ModelAdmin):
    list_display = ("schedule", "status", "first_check_in_at", "last_check_out_at", "late_minutes", "review_status")
    list_filter = ("status", "review_status", "schedule__shift__office", "schedule__work_date")
    search_fields = ("schedule__employee_assignment__employee__employee_id", "schedule__employee_assignment__employee__full_name")
    readonly_fields = tuple(field.name for field in AttendanceRecord._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AttendanceEvent)
class AttendanceEventAdmin(admin.ModelAdmin):
    list_display = ("attendance_record", "event_type", "occurred_at", "source", "created_by_user")
    list_filter = ("event_type", "source", "occurred_at")
    readonly_fields = tuple(field.name for field in AttendanceEvent._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Holiday)
class HolidayAdmin(admin.ModelAdmin):
    list_display = ("name", "holiday_type", "office", "start_date", "end_date", "is_active")
    list_filter = ("holiday_type", "office", "is_active")
    search_fields = ("name",)

    def save_model(self, request, obj, form, change):
        from .services.scheduling import sync_holiday_schedules

        super().save_model(request, obj, form, change)
        sync_holiday_schedules(obj, actor_user=request.user)

    def has_delete_permission(self, request, obj=None):
        return False
