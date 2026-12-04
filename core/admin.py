from django.contrib.admin import AdminSite
from django.contrib.admin.apps import AdminConfig

from core.permissions import is_it_admin_user


class AttendanceAdminSite(AdminSite):
    def has_permission(self, request):
        # Admin registrations and auto-complete query across the institution.
        return super().has_permission(request) and (
            request.user.is_superuser or is_it_admin_user(request.user)
        )


class AttendanceAdminConfig(AdminConfig):
    default_site = "core.admin.AttendanceAdminSite"
