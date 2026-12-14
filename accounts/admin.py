from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import GroupAdmin, UserAdmin
from django.contrib.auth.models import Group
from django.db import router, transaction

from employee_requests.workflow_lock import lock_workflow_writes


class AccountAdminWriteMixin:
    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if request.method == "POST":
            with transaction.atomic(using=router.db_for_write(self.model)):
                lock_workflow_writes()
                return super().changeform_view(request, object_id, form_url, extra_context)
        return super().changeform_view(request, object_id, form_url, extra_context)


User = get_user_model()
admin.site.unregister(User)
admin.site.unregister(Group)


@admin.register(User)
class ProtectedUserAdmin(AccountAdminWriteMixin, UserAdmin):
    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Group)
class AccountGroupAdmin(AccountAdminWriteMixin, GroupAdmin):
    pass
