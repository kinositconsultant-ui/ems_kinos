import mimetypes
import os
import logging

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, transaction
from django.db.models import Prefetch, Q
from django.db.models.deletion import ProtectedError, RestrictedError
from django.http import FileResponse, Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.http import urlencode
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.generic import CreateView, DetailView, ListView, UpdateView

from employee_requests.workflow_lock import lock_workflow_writes
from audittrail.models import AuditLog
from audittrail.services import log_action
from core.permissions import has_organizational_scope, is_employee_group_user, require_office_scoped_admin
from organization.models import Department, InstitutionProfile, Office, Position

from .forms import (
    CERTIFICATION_FORMSET_PREFIX, EmployeeAssignmentForm, EmployeeCertificationFormSet,
    EmployeeForm, EmployeeSelfServiceForm, EmployeeSelfServiceCertificationFormSet,
)
from .models import (
    Employee,
    EmployeeAssignment,
    EmployeeCertification,
    EmployeeFileCleanup,
    get_linked_employee,
)
from .services.deletion_files import queue_file_cleanup
from .services.permanent_deletion import can_delete_employee, deletion_preview, execute_plan

logger = logging.getLogger(__name__)


def add_validation_errors_to_form(form, error, *, field_aliases=None):
    aliases = field_aliases or {}
    if not hasattr(error, "error_dict"):
        form.add_error(None, error)
        return
    for field, errors in error.error_dict.items():
        target = aliases.get(field, field)
        for field_error in errors:
            if target == "__all__" or target not in form.fields:
                form.add_error(None, field_error)
            else:
                form.add_error(target, field_error)


def build_id_card(employee, assignment=None):
    """Data shown on the ID card. Only non-sensitive fields are exposed here: no national
    ID number, address, birth date, spouse, emergency contact, phone or contract data."""
    position = assignment.position if assignment else None
    return {
        "name": employee.full_name if employee else "",
        "employee_id": employee.employee_id if employee else "",
        "office": position.office.office_name if position else "",
        "department": position.department.department_name if position and position.department else "",
        "position": position.position_title if position else "",
        "photo_url": employee.photo.url if employee and employee.photo else "",
        "qr_url": employee.qr_code_data_url if employee and employee.pk else "",
    }


def get_certificate_permissions(user):
    return {
        "view": user.has_perm("employees.view_employeecertification"),
        "add": user.has_perm("employees.add_employeecertification"),
        "change": user.has_perm("employees.change_employeecertification"),
        "delete": user.has_perm("employees.delete_employeecertification"),
    }


def can_delete_own_certifications(user):
    return (
        user.is_active
        and is_employee_group_user(user)
        and user.has_perm("employees.delete_employeecertification")
    )


class EmployeeAccessMixin(LoginRequiredMixin, PermissionRequiredMixin):
    raise_exception = True

    def dispatch(self, request, *args, **kwargs):
        from core.permissions import is_employee_group_user, is_staff_hr_user, staff_hr_scope

        if is_employee_group_user(request.user) and isinstance(self, (CreateView, UpdateView)):
            raise PermissionDenied("Use the employee self-service profile to edit your information.")
        if is_staff_hr_user(request.user):
            office, reason = staff_hr_scope(request.user)
            if office is None:
                raise PermissionDenied(reason)
        if isinstance(self, (CreateView, UpdateView)) and not has_organizational_scope(request.user):
            raise PermissionDenied("Ask an administrator to verify your role group and authorized placement.")
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        from core.permissions import scope_assignments, scope_employees

        queryset = super().get_queryset()
        if queryset.model is Employee:
            return scope_employees(self.request.user, queryset)
        if queryset.model is EmployeeAssignment:
            return scope_assignments(self.request.user, queryset)
        return queryset


class EmployeeListView(EmployeeAccessMixin, ListView):
    model = Employee
    template_name = "employees/employee_list.html"
    context_object_name = "employees"
    permission_required = "employees.view_employee"
    paginate_by = 20

    def get_queryset(self):
        from core.permissions import (
            effective_primary_assignments, is_branch_hr_user, is_director_user, is_employee_group_user,
            is_xefe_user, parse_record_id, scope_assignments, scope_organizational_queryset,
        )

        user = self.request.user
        assignments = scope_assignments(user, effective_primary_assignments()).select_related(
            "position__office", "position__department"
        )
        queryset = super().get_queryset().prefetch_related(
            Prefetch("assignments", queryset=assignments, to_attr="current_assignments")
        )
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(employee_id__icontains=query) | Q(full_name__icontains=query)
                | Q(work_email__icontains=query) | Q(personal_phone__icontains=query)
                | Q(personal_email__icontains=query)
            )
        for field in ("employment_status", "employment_type"):
            value = self.request.GET.get(field)
            if value:
                queryset = queryset.filter(**{field: value})

        if is_employee_group_user(user):
            return queryset.order_by("employee_id")

        filters = {}
        for field, lookup in (
            ("office_id", "position__office_id"),
            ("department_id", "position__department_id"),
            ("position_id", "position_id"),
        ):
            value = self.request.GET.get(field)
            if not value:
                continue
            if field == "office_id" and (is_branch_hr_user(user) or is_director_user(user) or is_xefe_user(user)):
                continue
            pk = parse_record_id(value)
            if pk is None:
                return queryset.none()
            if field == "position_id" and is_director_user(user):
                positions = scope_organizational_queryset(user, Position.objects.all(), "office_id", "department_id")
                if not positions.filter(pk=pk).exists():
                    continue
            filters[lookup] = pk
        if filters:
            queryset = queryset.filter(pk__in=assignments.filter(**filters).values("employee_id"))
        return queryset.order_by("employee_id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from core.permissions import (
            is_branch_hr_user, is_director_user, is_employee_group_user, is_it_admin_user,
            is_xefe_user, organizational_offices, scope_organizational_queryset,
        )

        user = self.request.user
        employee_only = is_employee_group_user(user)
        hr_only = is_branch_hr_user(user)
        director_only = is_director_user(user)
        xefe_only = is_xefe_user(user)
        offices = scope_organizational_queryset(user, Office.objects.order_by("office_name"), "pk")
        departments = scope_organizational_queryset(
            user, Department.objects.order_by("department_name"), "office_id", "pk"
        )
        positions = Position.objects.order_by("position_title")
        if organizational_offices(user) is not None:
            positions = scope_organizational_queryset(user, positions, "office_id", "department_id")
        elif not (user.is_superuser or is_it_admin_user(user)):
            positions = positions.none()

        filter_definitions = (
            ("employment_status", "Employment status", Employee.EmploymentStatus.choices),
            ("employment_type", "Employment type", Employee.EmploymentType.choices),
            ("office_id", "Office", offices.values_list("pk", "office_name")),
            ("department_id", "Department", departments.values_list("pk", "department_name")),
            ("position_id", "Position", positions.values_list("pk", "position_title")),
        )
        removed_names = set()
        if director_only or xefe_only:
            removed_names.add("office_id")
        if xefe_only:
            removed_names.add("department_id")
        can_manage = not employee_only and has_organizational_scope(user)
        context.update(
            page_title="Employee List",
            search_query=self.request.GET.get("q", ""),
            filters=[
                {
                    "name": name,
                    "label": label,
                    "choices": choices,
                    "value": self.request.GET.get(name, ""),
                }
                for name, label, choices in filter_definitions
                if name not in removed_names
                and not (
                    employee_only and name in {"office_id", "department_id", "position_id"}
                )
                and not (hr_only and name == "office_id")
            ],
            querystring=urlencode({
                key: value for key, value in self.request.GET.items()
                if key != "page" and key not in removed_names
            }),
            can_add=can_manage and user.has_perm("employees.add_employee"),
            can_add_assignment=can_manage and user.has_perm("employees.add_employeeassignment"),
            can_delete_permanently=can_delete_employee(self.request.user),
            can_deactivate=(
                self.request.user.is_superuser
                and self.request.user.has_perm("employees.change_employee")
            ),
            can_activate=(
                self.request.user.is_superuser
                and self.request.user.has_perm("employees.change_employee")
            ),
        )
        context["table_rows"] = [
            {
                "employee": employee,
                "assignment": employee.current_assignments[0]
                if employee.current_assignments else None,
                "deactivate_url": reverse(
                    "employees:employee-deactivate", args=[employee.pk]
                ),
                "activate_url": reverse(
                    "employees:employee-activate", args=[employee.pk]
                ),
            }
            for employee in context["employees"]
        ]
        return context


class EmployeeDetailView(EmployeeAccessMixin, DetailView):
    model = Employee
    template_name = "employees/employee_detail.html"
    permission_required = "employees.view_employee"
    queryset = Employee.objects.prefetch_related(
        "face_templates",
        "employee_certifications",
    )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        employee = self.object
        today = timezone.localdate()
        from core.permissions import is_employee_group_user, scope_assignments

        can_manage = not is_employee_group_user(self.request.user)
        assignments = list(scope_assignments(
            self.request.user, employee.assignments.select_related("position__office", "position__department")
        ))
        current = [
            item for item in assignments
            if item.is_primary and item.start_date <= today
            and (item.end_date is None or item.end_date >= today)
            and item.is_effective_active_on(today)
        ]
        certificate_perms = get_certificate_permissions(self.request.user)
        institution = InstitutionProfile.objects.filter(pk=1).first()
        context.update(
            page_title="Employee Details",
            institution=institution,
            id_card=build_id_card(employee, current[0] if current else None),
            contract_status_label=employee.derived_contract_status_label,
            contract_status_code=employee.derived_contract_status,
            show_spouse=employee.is_married,
            can_view_certificates=certificate_perms["view"],
            certifications=list(employee.employee_certifications.all()) if certificate_perms["view"] else [],
            assignments=assignments,
            current_assignments=current,
            can_edit=can_manage and self.request.user.has_perm("employees.change_employee"),
            can_add_assignment=can_manage and self.request.user.has_perm("employees.add_employeeassignment"),
            can_deactivate=(
                employee.employment_status == Employee.EmploymentStatus.ACTIVE
                and self.request.user.is_superuser
                and self.request.user.has_perm("employees.change_employee")
            ),
            can_activate=(
                employee.employment_status == Employee.EmploymentStatus.INACTIVE
                and self.request.user.is_superuser
                and self.request.user.has_perm("employees.change_employee")
            ),
            deactivate_url=reverse("employees:employee-deactivate", args=[employee.pk]),
            activate_url=reverse("employees:employee-activate", args=[employee.pk]),
            face_templates=employee.face_templates.all(),
        )
        return context


class EmployeeFormContextMixin:
    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["assigned_by"] = self.request.user
        return kwargs

    def get_certification_formset(self, bound=False):
        """Return the certificate formset, or None when it must not be processed.

        - Users without any add/change/delete certificate permission get no editable formset.
        - A POST that carries no certificate management form (e.g. an older client) simply
          leaves certificates untouched instead of failing the whole employee form.
        """
        perms = get_certificate_permissions(self.request.user)
        if not (perms["add"] or perms["change"] or perms["delete"]):
            return None
        data = files = None
        if bound:
            if f"{CERTIFICATION_FORMSET_PREFIX}-TOTAL_FORMS" not in self.request.POST:
                return None
            data, files = self.request.POST, self.request.FILES
        formset_class = type(
            "EmployeeCertificationFormSetForUser",
            (EmployeeCertificationFormSet,),
            {
                "can_add_certificates": perms["add"],
                "can_change_certificates": perms["change"],
                "can_delete_certificates": perms["delete"],
            },
        )
        return formset_class(
            data, files,
            instance=self.object if self.object is not None else Employee(),
            prefix=CERTIFICATION_FORMSET_PREFIX,
        )

    def post(self, request, *args, **kwargs):
        self.object = self.get_object() if self.pk_url_kwarg in self.kwargs else None
        form = self.get_form()
        formset = self.get_certification_formset(bound=True)
        form_is_valid = form.is_valid()
        formset_is_valid = formset.is_valid() if formset is not None else True
        if form_is_valid and formset_is_valid:
            return self.forms_valid(form, formset)
        return self.render_to_response(self.get_context_data(form=form, cert_formset=formset))

    def forms_valid(self, form, formset):
        is_create = self.object is None
        old_data = {}
        try:
            with transaction.atomic():
                lock_workflow_writes()
                if not is_create:
                    old_employee = Employee.objects.select_for_update().get(pk=self.object.pk)
                    old_data = {
                        "employee_id": old_employee.employee_id,
                        "full_name": old_employee.full_name,
                        "employment_status": old_employee.employment_status,
                        "contract_start_date": str(old_employee.contract_start_date) if old_employee.contract_start_date else None,
                        "contract_end_date": str(old_employee.contract_end_date) if old_employee.contract_end_date else None,
                        "automatic_schedule_enabled": old_employee.automatic_schedule_enabled,
                        "automatic_schedule_shift_id": old_employee.automatic_schedule_shift_id,
                    }
                self.object = form.save()
                for transition in form.assignment_transition_audit:
                    old_assignment = transition["closed"]
                    new_assignment = transition["created"]
                    if old_assignment is not None:
                        log_action(
                            actor_user=self.request.user,
                            office=old_assignment.position.office,
                            action=AuditLog.Action.UPDATE,
                            entity_type="EmployeeAssignment",
                            object_id=old_assignment.pk,
                            before_data=transition["before"],
                            after_data={
                                **transition["before"],
                                "end_date": str(old_assignment.end_date),
                            },
                            reason=f"Primary assignment explicitly closed for placement effective {new_assignment.start_date}.",
                            ip_address=self.request.META.get("REMOTE_ADDR"),
                        )
                    log_action(
                        actor_user=self.request.user,
                        office=new_assignment.position.office,
                        action=AuditLog.Action.CREATE,
                        entity_type="EmployeeAssignment",
                        object_id=new_assignment.pk,
                        after_data={
                            "employee_id": new_assignment.employee_id,
                            "position_id": new_assignment.position_id,
                            "assignment_type": new_assignment.assignment_type,
                            "start_date": str(new_assignment.start_date),
                            "end_date": str(new_assignment.end_date) if new_assignment.end_date else None,
                            "is_primary": new_assignment.is_primary,
                        },
                        ip_address=self.request.META.get("REMOTE_ADDR"),
                    )
                if formset is not None:
                    formset.instance = self.object
                    formset.save()
                assignment = (
                    self.object.assignments.filter(is_primary=True, start_date__lte=timezone.localdate())
                    .filter(Q(end_date__isnull=True) | Q(end_date__gte=timezone.localdate()))
                    .select_related("position__office")
                )
                assignments = list(assignment[:2])
                office = assignments[0].position.office if len(assignments) == 1 else None
                new_data = {
                    "employee_id": self.object.employee_id,
                    "full_name": self.object.full_name,
                    "employment_status": self.object.employment_status,
                    "contract_start_date": str(self.object.contract_start_date) if self.object.contract_start_date else None,
                    "contract_end_date": str(self.object.contract_end_date) if self.object.contract_end_date else None,
                    "automatic_schedule_enabled": self.object.automatic_schedule_enabled,
                    "automatic_schedule_shift_id": self.object.automatic_schedule_shift_id,
                }
                log_action(
                    actor_user=self.request.user,
                    office=office,
                    action=AuditLog.Action.CREATE if is_create else AuditLog.Action.UPDATE,
                    entity_type="Employee",
                    object_id=self.object.pk,
                    before_data=old_data,
                    after_data=new_data,
                    ip_address=self.request.META.get("REMOTE_ADDR"),
                )
        except ValidationError as exc:
            add_validation_errors_to_form(
                form, exc, field_aliases={"start_date": "assignment_start_date"}
            )
            return self.forms_invalid(form, formset)
        messages.success(self.request, "Employee record saved successfully.")
        self._report_scheduling(form)
        return HttpResponseRedirect(self.get_success_url())

    def forms_invalid(self, form, formset):
        return self.render_to_response(self.get_context_data(form=form, cert_formset=formset))

    def _report_scheduling(self, form):
        result = getattr(form, "scheduling_result", None)
        if result is None:
            return
        if result.pending_reasons:
            messages.warning(
                self.request,
                "Automatic scheduling is pending: " + result.pending_reason,
            )
        if any((
            result.created_count, result.restored_count, result.skipped_count,
            result.skipped_existing_count, result.conflict_count,
        )):
            retained = getattr(result, "retained_cancelled_count", 0)
            skipped_other = max(result.skipped_count - retained, 0)
            messages.info(
                self.request,
                f"Schedule reconciliation: {result.restored_count} restored, "
                f"{retained} retained cancelled, {result.created_count} generated, "
                f"{skipped_other} skipped/already present, {result.conflict_count} conflicts.",
            )
        if result.cancelled_count:
            messages.info(
                self.request,
                f"Automatic scheduling cancelled {result.cancelled_count} future schedule(s).",
            )
        for reason, count in getattr(result, "retained_cancelled_reasons", {}).items():
            messages.warning(self.request, f"{count} cancelled schedule(s) retained: {reason}")
        blockers = [
            item for item in result.blocking_conflicts
            if not item.startswith("Schedule #")
        ]
        for blocker in blockers[:5]:
            messages.error(self.request, blocker)
        if len(blockers) > 5:
            messages.error(self.request, f"{len(blockers) - 5} additional schedule conflict(s) need review.")

    def get_context_data(self, **kwargs):
        formset = kwargs.pop("cert_formset", None)
        context = super().get_context_data(**kwargs)
        if formset is None and self.request.method != "POST":
            formset = self.get_certification_formset()
        perms = get_certificate_permissions(self.request.user)
        employee = self.object
        assignment = None
        if employee is not None and employee.pk:
            assignment = (
                employee.assignments.filter(is_primary=True, start_date__lte=timezone.localdate())
                .select_related("position__office", "position__department")
                .order_by("-start_date").first()
            )
        error_sections = ("education",) if formset is not None and formset.has_any_errors else ()
        context.update(
            page_title=self.page_title,
            back_url=reverse("employees:employee-list"),
            institution=InstitutionProfile.objects.filter(pk=1).first(),
            sections=context["form"].get_sections(error_sections=error_sections),
            cert_formset=formset,
            cert_perms=perms,
            existing_certifications=(
                list(employee.employee_certifications.all())
                if employee is not None and employee.pk and perms["view"] and formset is None else []
            ),
            id_card=build_id_card(employee if employee is not None and employee.pk else None, assignment),
            today=timezone.localdate(),
            stored_spouse=bool(employee is not None and employee.pk and employee.has_stored_spouse_details),
        )
        return context

    def get_success_url(self):
        return reverse("employees:employee-detail", args=[self.object.pk])


class EmployeeCreateView(EmployeeAccessMixin, EmployeeFormContextMixin, CreateView):
    model = Employee
    form_class = EmployeeForm
    template_name = "employees/employee_form.html"
    permission_required = "employees.add_employee"
    page_title = "Add Employee"


class EmployeeUpdateView(EmployeeAccessMixin, EmployeeFormContextMixin, UpdateView):
    model = Employee
    form_class = EmployeeForm
    template_name = "employees/employee_form.html"
    permission_required = "employees.change_employee"
    page_title = "Edit Employee"


class EmployeeSelfServiceProfileView(LoginRequiredMixin, View):
    template_name = "employees/employee_self_service_form.html"

    def dispatch(self, request, *args, **kwargs):
        from core.permissions import is_employee_group_user

        if not is_employee_group_user(request.user):
            raise PermissionDenied("Only users in the Employee group can use profile self-service.")
        return super().dispatch(request, *args, **kwargs)

    def get_employee(self):
        employee = get_linked_employee(self.request.user)
        if employee is None:
            raise PermissionDenied("Your account is not linked to an employee profile.")
        return employee

    def get_certification_formset(self, employee, **kwargs):
        permissions = get_certificate_permissions(self.request.user)
        formset = EmployeeSelfServiceCertificationFormSet(
            instance=employee, prefix=CERTIFICATION_FORMSET_PREFIX, **kwargs
        )
        formset.can_change_certificates = permissions["change"]
        formset.can_delete_certificates = permissions["delete"]
        return formset

    def get(self, request):
        employee = self.get_employee()
        form = EmployeeSelfServiceForm(instance=employee)
        return self.render(form, self.get_certification_formset(employee))

    def post(self, request):
        employee = self.get_employee()
        form = EmployeeSelfServiceForm(request.POST, request.FILES, instance=employee)
        formset = self.get_certification_formset(employee, data=request.POST, files=request.FILES)
        if form.is_valid() and formset.is_valid():
            with transaction.atomic():
                form.save()
                formset.save()
            messages.success(request, "Your profile was updated successfully.")
            return redirect("dashboard")
        return self.render(form, formset)

    def render(self, form, formset):
        return render(self.request, self.template_name, {
            "form": form,
            "cert_formset": formset,
            "cert_perms": {"view": True},
            "page_title": "Edit My Profile",
            "stored_spouse": bool(form.instance.has_stored_spouse_details),
            "institution": InstitutionProfile.objects.filter(pk=1).first(),
        })


@method_decorator(csrf_protect, name="dispatch")
class EmployeeSelfServiceCertificationDeleteView(LoginRequiredMixin, View):
    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not can_delete_own_certifications(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_certificate(self, pk):
        employee = get_linked_employee(self.request.user)
        if employee is None:
            raise PermissionDenied
        return get_object_or_404(employee.employee_certifications, pk=pk)

    def get(self, request, pk):
        certificate = self.get_certificate(pk)
        return render(request, "core/action_confirm.html", {
            "page_title": "Delete certificate",
            "prompt": "Permanently delete this certificate?",
            "object_label": certificate.certificate_name,
            "warning": "The certificate and any attached document will be removed.",
            "confirm_label": "Delete certificate",
            "back_url": reverse("dashboard") + "#uploaded-certificates",
        })

    def post(self, request, pk):
        self.get_certificate(pk).delete()
        messages.success(request, "Certificate deleted.")
        return redirect(reverse("dashboard") + "#uploaded-certificates")


class EmployeeCertificationDownloadView(EmployeeAccessMixin, View):
    """Serve a certificate document only to users who may view certificates."""

    permission_required = "employees.view_employeecertification"

    def has_permission(self):
        if getattr(self.request.user, "is_authenticated", False):
            from core.permissions import is_employee_group_user

            if is_employee_group_user(self.request.user):
                employee = get_linked_employee(self.request.user)
                certification = EmployeeCertification.objects.filter(pk=self.kwargs.get("pk")).first()
                return bool(employee and certification and certification.employee_id == employee.pk)
        return super().has_permission()

    def get(self, request, pk):
        from core.permissions import scope_employees

        employees = scope_employees(request.user, Employee.objects.all())
        certification = get_object_or_404(EmployeeCertification.objects.filter(employee__in=employees), pk=pk)
        if not certification.document_file:
            raise Http404("This certificate has no document.")
        try:
            handle = certification.document_file.open("rb")
        except (FileNotFoundError, ValueError):
            raise Http404("The stored document could not be found.")
        filename = certification.display_filename or os.path.basename(certification.document_file.name)
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        response = FileResponse(handle, content_type=content_type, as_attachment=False, filename=filename)
        response["X-Content-Type-Options"] = "nosniff"
        return response


class EmployeeDeactivateView(EmployeeAccessMixin, View):
    permission_required = "employees.change_employee"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_office_scoped_admin(request.user)
        return super().dispatch(request, *args, **kwargs)

    def get_object(self):
        return get_object_or_404(Employee, pk=self.kwargs["pk"])

    def get(self, request, *args, **kwargs):
        employee = self.get_object()
        if employee.employment_status != Employee.EmploymentStatus.ACTIVE:
            messages.error(request, "Only an active employee can be deactivated.")
            return redirect("employees:employee-detail", pk=employee.pk)
        return render(
            request,
            "core/action_confirm.html",
            {
                "page_title": "Deactivate employee",
                "prompt": "Deactivate this employee account record while preserving its employment history:",
                "object_label": str(employee),
                "warning": (
                    "Only future, unworked schedules on a uniquely resolved current primary assignment may be cancelled. "
                    "Schedules with attendance evidence, HR requests, another cancellation cause, or a started time are preserved. "
                    "Historical assignments, attendance, requests and biometrics are retained."
                ),
                "confirm_label": "Deactivate employee",
                "back_url": reverse("employees:employee-detail", args=[employee.pk]),
            },
        )

    def post(self, request, *args, **kwargs):
        employee = self.get_object()
        try:
            with transaction.atomic():
                lock_workflow_writes()
                from .services.lifecycle import deactivate_employee

                employee, result = deactivate_employee(
                    employee.pk, actor_user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
                )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            return redirect("employees:employee-detail", pk=employee.pk)
        messages.success(
            request,
            f'"{employee}" was deactivated. {result.cancelled_count} future schedule(s) cancelled; '
            f'{result.skipped_count} protected schedule(s) left unchanged.',
        )
        for conflict in result.blocking_conflicts:
            messages.warning(request, conflict)
        return redirect("employees:employee-detail", pk=employee.pk)

    def get_success_url(self):
        return reverse("employees:employee-detail", args=[self.object.pk])


class EmployeeActivateView(EmployeeAccessMixin, View):
    permission_required = "employees.change_employee"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            require_office_scoped_admin(request.user)
        return super().dispatch(request, *args, **kwargs)

    def get_object(self):
        return get_object_or_404(Employee, pk=self.kwargs["pk"])

    def get(self, request, *args, **kwargs):
        employee = self.get_object()
        if employee.employment_status != Employee.EmploymentStatus.INACTIVE:
            messages.error(request, "Only an inactive employee can be activated.")
            return redirect("employees:employee-detail", pk=employee.pk)
        return render(
            request,
            "core/action_confirm.html",
            {
                "page_title": "Activate employee",
                "prompt": "Reactivate this employee using the one valid primary assignment effective today:",
                "object_label": str(employee),
                "warning": (
                    "Only schedules cancelled by a recorded deactivation on this same assignment can be restored. "
                    "Drafts remain drafts. Elapsed schedules, attendance evidence, holiday cancellations, "
                    "processed requests, and schedules from a former branch are not restored."
                ),
                "confirm_label": "Activate employee",
                "back_url": reverse("employees:employee-detail", args=[employee.pk]),
            },
        )

    def post(self, request, *args, **kwargs):
        employee = self.get_object()
        try:
            with transaction.atomic():
                lock_workflow_writes()
                from .services.lifecycle import activate_employee

                employee, result = activate_employee(
                    employee.pk, actor_user=request.user, ip_address=request.META.get("REMOTE_ADDR"),
                )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            return redirect("employees:employee-detail", pk=employee.pk)
        messages.success(
            request,
            f'"{employee}" was activated. {result.restored_count} schedule(s) restored, '
            f'{result.retained_cancelled_count} left cancelled, '
            f'{result.created_count} new schedule(s) generated, '
            f'{max(result.skipped_count - result.retained_cancelled_count, 0)} skipped/already present, '
            f'and {result.conflict_count} conflict(s).',
        )
        for reason, count in result.retained_cancelled_reasons.items():
            messages.warning(request, f"{count} cancelled schedule(s) retained: {reason}")
        blockers = [
            item for item in result.blocking_conflicts
            if not item.startswith("Schedule #")
        ]
        for conflict in blockers[:5]:
            messages.warning(request, conflict)
        if len(blockers) > 5:
            messages.warning(request, f"{len(blockers) - 5} additional schedule conflict(s) need review.")
        for reason in result.pending_reasons:
            messages.warning(request, reason)
        return redirect("employees:employee-detail", pk=employee.pk)

    def get_success_url(self):
        return reverse("employees:employee-detail", args=[self.object.pk])


@method_decorator([never_cache, csrf_protect], name="dispatch")
class EmployeePermanentDeleteView(View):
    def dispatch(self, request, *args, **kwargs):
        if not can_delete_employee(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def render_preview(self, request, employee, preview, *, error="", status=200):
        return render(request, "employees/employee_permanent_delete.html", {
            "employee": employee,
            "preview": preview,
            "error": error,
        }, status=status)

    def get(self, request, pk):
        employee = get_object_or_404(Employee, pk=pk)
        return self.render_preview(request, employee, deletion_preview(employee, request.user))

    def post(self, request, pk):
        try:
            with transaction.atomic():
                lock_workflow_writes()
                employee = get_object_or_404(Employee.objects.select_for_update(), pk=pk)
                preview = deletion_preview(employee, request.user, lock=True)
                if not constant_time_compare(request.POST.get("preview_token", ""), preview["token"]):
                    error = "The deletion impact changed or the confirmation is missing. Review this preview before submitting again."
                    status = 409
                elif preview["blockers"]:
                    error = "The dependencies shown below prevent permanent deletion."
                    status = 409
                elif request.POST.get("employee_id") != employee.employee_id:
                    error = "Type the exact Employee ID shown above."
                    status = 400
                elif request.POST.get("acknowledge_history") != "yes":
                    error = "Acknowledge the permanent removal of attendance and request history."
                    status = 400
                else:
                    employee_id = employee.employee_id
                    deleted = execute_plan(preview)
                    tasks = queue_file_cleanup(preview["files"])
                    log_action(
                        actor_user=request.user,
                        action=AuditLog.Action.DELETE,
                        entity_type="Employee",
                        object_id=pk,
                        before_data={"employee_id": employee_id},
                        after_data={
                            "deleted": list(deleted.items()),
                            "references_cleared": sum(count for _, count in preview["detach_rows"]),
                            "accounts_retained": len(preview["accounts"]),
                            "uploads_queued": len(tasks),
                        },
                        reason="Employee and explicitly owned operational records permanently deleted.",
                    )
                    error = ""
            if not error:
                messages.success(request, f"Employee {employee_id} and their owned records were permanently deleted.")
                if tasks:
                    self.report_file_cleanup(request, tasks)
                for explanation, count in preview["retained_files"].items():
                    messages.info(request, f"Uploads ({explanation}): {count}.")
                return redirect("employees:employee-list")
            return self.render_preview(request, employee, preview, error=error, status=status)
        except (ProtectedError, RestrictedError):
            error = "A dependency now blocks deletion. Review the updated preview."
            status = 409
        except (DatabaseError, ValidationError):
            logger.warning("Permanent employee deletion failed for employee row %s", pk)
            error = "Permanent deletion could not be completed. Review the current preview before retrying."
            status = 503

        employee = get_object_or_404(Employee, pk=pk)
        preview = deletion_preview(employee, request.user)
        return self.render_preview(request, employee, preview, error=error, status=status)

    def report_file_cleanup(self, request, tasks):
        try:
            statuses = list(EmployeeFileCleanup.objects.filter(pk__in=tasks).values_list("status", flat=True))
        except DatabaseError:
            statuses = []
        removed = statuses.count(EmployeeFileCleanup.Status.REMOVED)
        retained = statuses.count(EmployeeFileCleanup.Status.RETAINED)
        pending = len(tasks) - removed - retained
        if removed:
            messages.info(request, f"Uploads removed or already absent: {removed}.")
        if retained:
            messages.warning(request, f"Uploads retained for safety after rechecking: {retained}.")
        if pending:
            messages.warning(request, f"Upload cleanup pending or unverified: {pending}. An operator can retry it.")


class AssignmentListView(EmployeeAccessMixin, ListView):
    model = EmployeeAssignment
    template_name = "employees/assignment_list.html"
    context_object_name = "assignments"
    permission_required = "employees.view_employeeassignment"
    paginate_by = 20

    def get_queryset(self):
        from core.permissions import parse_record_id

        queryset = super().get_queryset().select_related(
            "employee", "position__office", "position__department", "assigned_by"
        )
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(employee__employee_id__icontains=query)
                | Q(employee__full_name__icontains=query)
                | Q(position__position_title__icontains=query)
                | Q(position__office__office_name__icontains=query)
            )
        for field in ("position__office_id", "position__department_id", "position_id", "assignment_type", "is_primary"):
            value = self.request.GET.get(field)
            if not value:
                continue
            if field.endswith("_id"):
                value = parse_record_id(value)
                if value is None:
                    return queryset.none()
            elif field == "is_primary" and value not in {"True", "False"}:
                return queryset.none()
            queryset = queryset.filter(**{field: value})
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from core.permissions import is_employee_group_user, is_branch_hr_user, scope_organizational_queryset

        user = self.request.user
        can_manage = not is_employee_group_user(user) and has_organizational_scope(user)
        context.update(
            page_title="Employee Assignments & Transfers",
            search_query=self.request.GET.get("q", ""),
            can_add=can_manage and user.has_perm("employees.add_employeeassignment"),
            can_edit=can_manage and user.has_perm("employees.change_employeeassignment"),
            offices=scope_organizational_queryset(user, Office.objects.order_by("office_name"), "pk"),
            departments=scope_organizational_queryset(
                user, Department.objects.order_by("department_name"), "office_id", "pk"
            ),
            positions=scope_organizational_queryset(
                user, Position.objects.order_by("position_title"), "office_id", "department_id"
            ),
            assignment_types=EmployeeAssignment.AssignmentType.choices,
            is_employee=is_employee_group_user(self.request.user),
            is_hr=is_branch_hr_user(self.request.user),
        )
        return context


class AssignmentDetailView(EmployeeAccessMixin, DetailView):
    model = EmployeeAssignment
    template_name = "employees/assignment_detail.html"
    permission_required = "employees.view_employeeassignment"
    
    def get_queryset(self):
        return super().get_queryset().select_related(
            "employee", "position__office", "position__department", "assigned_by"
        )

    def get_context_data(self, **kwargs):
        from core.permissions import is_employee_group_user

        context = super().get_context_data(**kwargs)
        context.update(
            page_title="Assignment Details",
            can_edit=not is_employee_group_user(self.request.user)
            and self.request.user.has_perm("employees.change_employeeassignment"),
        )
        return context


class AssignmentFormContextMixin:
    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        # Cache for form_valid's previous-state snapshot (UpdateView only).
        self.object = obj
        return obj

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        employee_id = self.request.GET.get("employee", "")
        if employee_id.isdecimal():
            from core.permissions import effective_primary_assignments, scope_employees

            employee = scope_employees(
                self.request.user, Employee.objects.filter(pk=int(employee_id))
            ).first()
            if employee is not None:
                initial["employee"] = employee.pk
                assignments = effective_primary_assignments().filter(
                    employee=employee,
                ).select_related("position__office", "position__department")
                if len(assignments) == 1:
                    placement = assignments[0].position
                    initial.update(
                        office=placement.office_id,
                        department=placement.department_id or "",
                        position=placement.pk,
                    )
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            page_title=self.page_title,
            back_url=reverse("employees:assignment-list"),
        )
        return context
        context = super().get_context_data(**kwargs)
        context.update(
            page_title=self.page_title,
            back_url=reverse("employees:assignment-list"),
        )
        return context

    def form_valid(self, form):
        is_create = self.object is None
        if not form.instance.assigned_by_id:
            form.instance.assigned_by = self.request.user
        try:
            with transaction.atomic():
                from .services.lifecycle import save_employee_assignment

                assignment, result, closed_assignments, old_data = save_employee_assignment(
                    form.save(commit=False),
                    transition_assignment_ids=form.primary_transition_assignment_ids,
                    actor_user=self.request.user,
                )
                self.object = assignment
                new_data = {
                    "employee_id": assignment.employee_id,
                    "position_id": assignment.position_id,
                    "assignment_type": assignment.assignment_type,
                    "start_date": str(assignment.start_date),
                    "end_date": str(assignment.end_date) if assignment.end_date else None,
                    "is_primary": assignment.is_primary,
                }
                for closed in closed_assignments:
                    old_assignment = closed["instance"]
                    log_action(
                        actor_user=self.request.user,
                        office=old_assignment.position.office,
                        action=AuditLog.Action.UPDATE,
                        entity_type="EmployeeAssignment",
                        object_id=old_assignment.pk,
                        before_data=closed["before"],
                        after_data={
                            **closed["before"],
                            "end_date": str(old_assignment.end_date),
                        },
                        reason=f"Primary assignment explicitly closed for transfer to assignment effective {assignment.start_date}.",
                        ip_address=self.request.META.get("REMOTE_ADDR"),
                    )
                log_action(
                    actor_user=self.request.user,
                    office=assignment.position.office,
                    action=AuditLog.Action.CREATE if is_create else AuditLog.Action.UPDATE,
                    entity_type="EmployeeAssignment",
                    object_id=assignment.pk,
                    before_data=old_data,
                    after_data=new_data,
                    ip_address=self.request.META.get("REMOTE_ADDR"),
                )
        except ValidationError as exc:
            add_validation_errors_to_form(form, exc)
            return self.render_to_response(self.get_context_data(form=form))

        messages.success(self.request, "Employee assignment saved.")
        if self.object.employee.employment_status != Employee.EmploymentStatus.ACTIVE:
            messages.info(
                self.request,
                "The employee remains inactive. No account was activated and no operational schedule was published.",
            )
        else:
            self._report_assignment_scheduling(result)
        return HttpResponseRedirect(self.get_success_url())

    def _report_assignment_scheduling(self, result):
        if result.pending_reasons:
            messages.warning(self.request, "Automatic scheduling is pending: " + result.pending_reason)
        if any((result.created_count, result.skipped_count, result.conflict_count)):
            messages.info(
                self.request,
                f"Schedule reconciliation: {result.created_count} generated, "
                f"{result.skipped_count} skipped/already present, "
                f"{result.conflict_count} conflicts.",
            )
        if result.cancelled_count:
            messages.info(
                self.request,
                f"Automatic scheduling cancelled {result.cancelled_count} future schedule(s).",
            )
        for blocker in result.blocking_conflicts[:5]:
            messages.error(self.request, blocker)
        if len(result.blocking_conflicts) > 5:
            messages.error(
                self.request,
                f"{len(result.blocking_conflicts) - 5} additional schedule conflict(s) need review.",
            )


class AssignmentCreateView(EmployeeAccessMixin, AssignmentFormContextMixin, CreateView):
    model = EmployeeAssignment
    form_class = EmployeeAssignmentForm
    template_name = "employees/assignment_form.html"
    permission_required = "employees.add_employeeassignment"
    page_title = "Add Assignment or Transfer"
    success_url = reverse_lazy("employees:assignment-list")


class AssignmentUpdateView(EmployeeAccessMixin, AssignmentFormContextMixin, UpdateView):
    model = EmployeeAssignment
    form_class = EmployeeAssignmentForm
    template_name = "employees/assignment_form.html"
    permission_required = "employees.change_employeeassignment"
    page_title = "Edit Assignment"

    def get_success_url(self):
        return reverse("employees:assignment-detail", args=[self.object.pk])


