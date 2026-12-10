from core.permissions import DIRECTOR_GROUP, XEFE_GROUP, is_employee_group_user, resolve_staff_hr_office
from employees.models import get_linked_employee, is_user_linked_to_employee

from .models import EmployeeRequest


def can_submit_employee_request(user):
    return (
        user.is_active
        and is_employee_group_user(user)
        and user.has_perm("employee_requests.add_employeerequest")
        and get_linked_employee(user) is not None
    )


def is_request_owner(user, request_record):
    return (
        request_record.submitted_by_id == user.pk
        or is_user_linked_to_employee(user, request_record.employee_assignment.employee_id)
    )


def has_read_only_request_role(user):
    return user.groups.filter(name__in=(DIRECTOR_GROUP, XEFE_GROUP, "direktur_utama")).exists()


def is_read_only_reviewer(user, request_record):
    return request_record.request_type in EmployeeRequest.DIRECT_HR_TYPES and has_read_only_request_role(user)


def can_process_request(user, request_record):
    if not user.is_active or is_request_owner(user, request_record) or is_read_only_reviewer(user, request_record):
        return False
    if not user.has_perms((
        "employee_requests.view_employeerequest",
        "employee_requests.change_employeerequest",
    )):
        return False
    office = resolve_staff_hr_office(user)
    return bool(
        office
        and request_record.branch_id == office.pk
        and request_record.employee_assignment.position.office_id == office.pk
    )


def can_review_as_staff_hr(user, request_record):
    return (
        request_record.workflow_stage == EmployeeRequest.STAFF_HR_REVIEW
        and request_record.request_type in EmployeeRequest.DIRECT_HR_TYPES
        and user.has_perm("employee_requests.view_requestapproval")
        and can_process_request(user, request_record)
    )

def can_cancel_request(user, request_record):
    if request_record.workflow_version_id:
        from . import workflows

        if workflows.read_only(user) or not workflows.editable(request_record):
            return False
    return (
        not is_read_only_reviewer(user, request_record)
        and request_record.status == EmployeeRequest.Status.PENDING
        and not request_record.approval_steps.all()
        and (
            request_record.submitted_by_id == user.pk
            or (user.is_superuser and user.has_perm("employee_requests.change_employeerequest"))
        )
    )
