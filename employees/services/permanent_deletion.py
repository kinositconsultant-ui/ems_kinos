from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import models
from django.utils.crypto import salted_hmac

from attendance.models import (
    AttendanceEvent, AttendancePersistenceFailure, AttendanceRecord, EmployeeSchedule,
    FaceTemplate, FaceVerificationLog, Shift,
)
from employee_requests.models import (
    ContractExpiryAlert, EmployeeRequest, Notification, RequestApproval,
    WorkflowEvent, WorkflowTask, WorkflowTaskAccount,
)

from ..models import Employee, EmployeeAssignment, EmployeeCertification, UserEmployeeLink
from .deletion_files import plan_files


SHIFT_TARGETS = Shift.target_assignments.through

# Children precede the protected rows they reference.
DELETE_ORDER = {
    WorkflowEvent: "Owned request workflow history",
    WorkflowTaskAccount: "Owned request workflow account assignments",
    WorkflowTask: "Owned request workflow tasks",
    RequestApproval: "Request approvals",
    ContractExpiryAlert: "Contract-expiry alerts",
    Notification: "Request and contract-expiry notifications",
    EmployeeRequest: "Employee requests",
    AttendanceEvent: "Attendance events",
    AttendancePersistenceFailure: "Attendance persistence failure logs",
    FaceVerificationLog: "Face verification logs",
    AttendanceRecord: "Attendance records",
    EmployeeSchedule: "Schedules",
    SHIFT_TARGETS: "Shift targeting links",
    EmployeeAssignment: "Assignments",
    FaceTemplate: "Face templates",
    EmployeeCertification: "Certifications",
    UserEmployeeLink: "Login account associations",
    Employee: "Employee profile",
}

# Surviving rows can lose these nullable contextual links, with their history intact.
DETACH = {
    (WorkflowTask, "reviewer"): "Reviewer profile links on retained requests",
    (EmployeeRequest, "attendance_record"): "Other requests linked to deleted attendance records",
    (AttendanceEvent, "verification_log"): "Other attendance events linked to deleted verification logs",
    (FaceVerificationLog, "schedule"): "Other verification logs linked to deleted schedules",
    (FaceVerificationLog, "employee"): "Biometric matches in other employees' verification logs",
    (AttendancePersistenceFailure, "schedule"): "Other failure logs linked to deleted schedules",
    (AttendancePersistenceFailure, "attendance_record"): "Other failure logs linked to deleted attendance records",
    (Notification, "request"): "Shared notifications linked to deleted requests",
}

UPLOAD_FIELDS = {
    Employee: "photo",
    EmployeeCertification: "document_file",
    EmployeeRequest: "attachment",
}


def can_delete_employee(user):
    return user.is_authenticated and user.is_active and user.is_superuser


def deletion_preview(employee, actor, *, lock=False):
    records = {}

    def select(model, condition, *fields):
        query = model._base_manager.filter(condition).order_by("pk").values_list("pk", *fields)
        if lock:
            query = query.select_for_update()
        records[model] = list(query)
        return [row[0] for row in records[model]]

    employee_id = employee.pk
    by_employee = models.Q(employee_id=employee_id)
    assignments = select(EmployeeAssignment, by_employee)
    select(SHIFT_TARGETS, models.Q(employeeassignment_id__in=assignments), "shift_id")
    schedules = select(EmployeeSchedule, models.Q(employee_assignment_id__in=assignments))
    attendance = select(AttendanceRecord, models.Q(schedule_id__in=schedules), "leave_request_id")
    select(AttendanceEvent, models.Q(attendance_record_id__in=attendance))
    # Self-service logs belong to the attempted employee. For other logs, retain
    # the existing biometric employee and schedule ownership rules.
    select(FaceVerificationLog, models.Q(attempted_employee_id=employee_id) | (
        models.Q(attempted_employee_id=None)
        & (by_employee | models.Q(employee_id=None, schedule_id__in=schedules))
    ))
    select(AttendancePersistenceFailure, by_employee | (
        models.Q(employee_id=None) & (
            models.Q(attendance_record_id__in=attendance)
            | models.Q(attendance_record_id=None, schedule_id__in=schedules)
        )
    ))
    requests = select(EmployeeRequest, models.Q(employee_assignment_id__in=assignments), "attachment")
    select(RequestApproval, models.Q(request_id__in=requests))
    tasks = select(WorkflowTask, models.Q(request_id__in=requests))
    select(WorkflowTaskAccount, models.Q(task_id__in=tasks))
    select(WorkflowEvent, models.Q(task_id__in=tasks))
    alerts = select(ContractExpiryAlert, by_employee, "notification_id")
    alert_notifications = [notification for _, notification in records[ContractExpiryAlert] if notification]
    other_alert_notifications = ContractExpiryAlert.objects.exclude(pk__in=alerts).exclude(
        notification_id=None
    ).values("notification_id")
    # Recipient is access routing. Only a request or an expiry alert establishes ownership.
    select(
        Notification,
        (
            models.Q(request_id__in=requests)
            | models.Q(pk__in=alert_notifications, request_id=None)
        ) & ~models.Q(pk__in=other_alert_notifications),
    )
    select(FaceTemplate, by_employee, "provider_reference")
    select(EmployeeCertification, by_employee, "document_file")
    select(UserEmployeeLink, by_employee, "user_id", "is_primary")
    records[Employee] = [(employee.pk, employee.photo.name)]
    owned = {model: [row[0] for row in records[model]] for model in DELETE_ORDER}

    # Check every incoming relation before using Django's deletion collector.
    detached = []
    blockers = []
    for model, ids in owned.items():
        if not ids:
            continue
        for relation in model._meta.get_fields(include_hidden=True):
            if not (relation.auto_created and not relation.concrete and relation.is_relation):
                continue
            if relation.many_to_many and relation.through is SHIFT_TARGETS:
                continue  # The through rows are checked separately as incoming foreign keys.
            if not (relation.one_to_many or relation.one_to_one):
                blockers.append(f"{model._meta.label} has an unsupported incoming relationship.")
                continue
            related = relation.related_model
            field = relation.field
            query = related._base_manager.filter(**{f"{field.attname}__in": ids}).exclude(
                pk__in=owned.get(related, ())
            ).order_by("pk").values_list("pk", flat=True)
            if lock:
                query = query.select_for_update()
            external = list(query)
            if not external:
                continue
            label = DETACH.get((related, field.name))
            if label and field.null:
                detached.append((related, field.attname, external, label))
            else:
                blockers.append(f"{related._meta.label}.{field.name} has {len(external)} unexpected reference(s).")

    if any(reference for _, reference in records[FaceTemplate]):
        blockers.append("At least one face template references an external provider. External data removal cannot be verified.")

    links = {account: "Primary association" if primary else "Association"
             for _, account, primary in records[UserEmployeeLink]}
    account_ids = set(links)
    if employee.user_id:
        account_ids.add(employee.user_id)
    accounts = []
    for account in get_user_model().objects.filter(pk__in=account_ids).order_by("pk"):
        kinds = [links[account.pk]] if account.pk in links else []
        if account.pk == employee.user_id:
            kinds.append("Legacy reference")
        other_profiles = Employee.objects.exclude(pk=employee_id).filter(
            models.Q(user_id=account.pk) | models.Q(user_account_links__user_id=account.pk)
        ).distinct().count()
        accounts.append({
            "id": account.pk,
            "name": account.get_username(),
            "links": ", ".join(kinds),
            "superuser": account.is_superuser,
            "acting": account.pk == actor.pk,
            "other_profiles": other_profiles,
        })

    names = set()
    unsupported_names = set()
    for model, field in UPLOAD_FIELDS.items():
        candidates = {name for _, name in records[model] if name}
        if model._meta.get_field(field).storage is default_storage:
            names.update(candidates)
        else:
            unsupported_names.update(candidates)
    names.difference_update(unsupported_names)
    files, retained_files = plan_files(names, owned)
    if unsupported_names:
        retained_files["Non-default upload storage. Retained for safety"] = len(unsupported_names)
    return {
        "owned": owned,
        "rows": [(DELETE_ORDER[model], len(ids)) for model, ids in owned.items()],
        "detached": detached,
        "detach_rows": [(label, len(ids)) for _, _, ids, label in detached],
        "blockers": blockers,
        "accounts": accounts,
        "files": files,
        "retained_files": retained_files,
        "token": salted_hmac(
            "employees.permanent_deletion",
            repr((
                actor.pk, employee.pk, employee.employee_id, employee.full_name,
                employee.employment_status, employee.updated_at, employee.user_id,
                records, detached, blockers, accounts, files, retained_files,
            )),
            algorithm="sha256",
        ).hexdigest(),
    }


def execute_plan(plan):
    for model, field, ids, _ in plan["detached"]:
        if model._base_manager.filter(pk__in=ids).update(**{field: None}) != len(ids):
            raise ValidationError("Retained reference set changed.")
    deleted = {}
    # Both owned rows are being deleted. Break the protected link before
    # deleting requests, which can themselves reference attendance records.
    AttendanceRecord.objects.filter(
        pk__in=plan["owned"][AttendanceRecord],
        leave_request_id__in=plan["owned"][EmployeeRequest],
    ).update(leave_request=None)
    for model, ids in plan["owned"].items():
        if ids:
            # QuerySet deletion skips the certification instance's unconditional file callback.
            _, counts = model._base_manager.filter(pk__in=ids).delete()
            if counts != {model._meta.label: len(ids)}:
                raise ValidationError("Unexpected employee deletion scope.")
            deleted.update(counts)
    return deleted
