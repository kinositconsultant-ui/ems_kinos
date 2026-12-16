import base64
from copy import copy
from hashlib import sha256
import math
import binascii
import csv
import json
import logging
import uuid
import re
from types import SimpleNamespace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

try:
    import cv2
except ImportError:  # pragma: no cover - optional dependency is validated elsewhere.
    cv2 = None

try:
    import numpy as np
except ImportError:  # pragma: no cover - optional dependency is validated elsewhere.
    np = None

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.signing import BadSignature, Signer
from django.core.paginator import Paginator
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models import Case, Count, Exists, F, OuterRef, Prefetch, Q, Sum, Value, When
from django.db.models.deletion import ProtectedError
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.http import urlencode
from django.views import View
from django.views.generic import CreateView, DetailView, ListView, TemplateView, UpdateView

from audittrail.models import AuditLog
from audittrail.services import log_action
from core.permissions import (
    can_manage_groups,
    effective_primary_assignments,
    offices_for_user,
    parse_record_id,
    require_office_scoped_admin,
)
from employees.models import Employee, EmployeeAssignment
from organization.models import Department, Office

from .forms import (
    ScheduleTimingCorrectionForm,
    AttendanceDeviceForm,
    AttendancePolicyForm,
    AttendanceReportFilterForm,
    DeactivationScheduleRecoveryForm,
    EmployeeScheduleForm,
    HolidayForm,
    LegacyScheduleRecoveryForm,
    ShiftForm,
    eligible_assignments,
    eligible_shifts,
)
from .models import AttendancePolicy, EmployeeSchedule, Holiday, Shift
from .models import (
    AttendanceDevice,
    AttendanceEvent,
    AttendancePersistenceFailure,
    AttendanceRecord,
    FaceTemplate,
    FaceVerificationLog,
)
from .services.face_encryption import encrypt_embedding
from .services.face_enrollment import build_enrollment_embedding
from .services.face_encryption import get_encryption_key
from .services.face_engine import FaceEngine, FaceEngineError, get_face_model_status
from .services.face_attendance import verify_attendance_frame
from .services.face_liveness import get_face_liveness_status
from .services.scheduling import (
    GenerationResult,
    ScheduleTimingChange,
    SCHEDULE_TIMING_FIELDS,
    SHIFT_TIMING_FIELDS,
    apply_shift_timing_plan,
    lock_schedule_scope,
    lock_sqlite_schedule_writer,
    schedule_access,
    schedule_atomic,
    schedule_audit_timing,
    schedule_timing_values,
    shift_schedule_plan,
    snapshot_timing_values,
    ShiftTimingError,
    assignment_position_label,
    build_schedule_snapshot,
    format_local,
    format_attendance_duration,
    format_minutes,
    holiday_exists,
    holiday_today,
    holidays_on,
    overlapping_schedules,
    office_timezone,
    AmbiguousAttendancePolicy,
    policy_for,
    sync_holiday_schedules,
    sync_shift_general_schedule_changes,
)


def schedule_preview_signature(user, payload, token=None):
    signer = Signer(salt="attendance.schedule-preview")
    digest = sha256(json.dumps([user.pk, payload], default=str, sort_keys=True).encode()).hexdigest()
    if token is None:
        return signer.sign(digest)
    try:
        return signer.unsign(token) == digest
    except BadSignature:
        return False


def shift_plan_payload(shift, plan):
    return [shift.pk, shift.updated_at, [
        (row.schedule.pk, row.schedule.status, schedule_timing_values(row.schedule),
         row.disposition, row.reason, snapshot_timing_values(row.snapshot) if row.snapshot else None)
        for row in plan
    ]]
from .services.workflow import (
    BREAK_OUT,
    CHECK_IN,
    LABELS,
    SEQUENCE,
    EventRejected,
    apply_event_to_record,
    attendance_policy_for_schedule,
    decide_next_event,
    attendance_facts,
    HOLIDAY_MESSAGE,
    lock_holiday_calendar,
    attendance_indicator_filter,
    attendance_closing_at,
    next_event_type,
    recalculate_record,
    recorded_events,
    schedule_attendance_eligibility,
    schedule_candidates,
    session_state,
)


logger = logging.getLogger(__name__)


def _sanitized_persistence_summary(exc, limit=500):
    summary = " ".join(str(exc).split())
    summary = re.sub(r"[A-Za-z]:[\\/][^\s]+", "[path]", summary)
    summary = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "[address]", summary)
    return summary[:limit]


def _persist_attendance_failure(*, incident_id, employee, schedule, record, event_type,
                                channel, stage, exc):
    diagnostic = AttendancePersistenceFailure(
        incident_id=incident_id,
        employee=employee,
        schedule=schedule,
        attendance_record=record,
        expected_event_type=event_type or "",
        channel=channel,
        persistence_stage=stage,
        exception_type=type(exc).__name__,
        diagnostic_summary=_sanitized_persistence_summary(exc),
    )
    diagnostic.full_clean()
    diagnostic.save(force_insert=True)


def _face_yaw_measurement(face_row):
    row = np.asarray(face_row, dtype=np.float32).reshape(-1)
    if row.size < 15 or not np.all(np.isfinite(row[4:14])):
        raise ValueError("The detected face landmarks are incomplete for the head-turn challenge.")
    right_eye = row[4:6]
    left_eye = row[6:8]
    nose = row[8:10]
    eye_midpoint = (right_eye + left_eye) / 2
    eye_distance = float(np.linalg.norm(right_eye - left_eye))
    if eye_distance <= 0:
        raise ValueError("The detected eye landmarks are too close to validate the head-turn challenge.")
    return float((nose[0] - eye_midpoint[0]) / eye_distance)


class AttendanceAccessMixin(LoginRequiredMixin, PermissionRequiredMixin):
    raise_exception = True


class KioskAccessMixin(AttendanceAccessMixin):
    def dispatch(self, request, *args, **kwargs):
        from core.permissions import is_branch_hr_user, is_employee_group_user

        if getattr(self, "mobile_mode", False):
            return super().dispatch(request, *args, **kwargs)
        if is_employee_group_user(request.user) or is_branch_hr_user(request.user):
            raise PermissionDenied("Kiosk management and attendance access is not available to this account.")
        return super().dispatch(request, *args, **kwargs)


def scope_attendance_registry(user, queryset, *, include_shared=True):
    from core.permissions import organizational_offices, scope_employees

    if queryset.model is FaceTemplate:
        employees = scope_employees(user, Employee.objects.all())
        return queryset.filter(employee__in=employees)
    if queryset.model in (Shift, Holiday, AttendancePolicy, AttendanceDevice):
        offices = organizational_offices(user)
        if offices is not None:
            scope = Q(office__in=offices)
            if include_shared and queryset.model is Holiday:
                scope |= Q(office__isnull=True) & Q(Exists(offices))
            return queryset.filter(scope)
    return queryset


def attendance_write_error(user, model):
    from core.permissions import (
        has_organizational_scope, is_employee_group_user, is_executive_institution_user,
        is_it_admin_user, is_xefe_user,
    )

    if is_employee_group_user(user):
        return "Employee self-service does not include schedule administration."
    if is_executive_institution_user(user) and not is_it_admin_user(user):
        return "Institution reporting access is read-only."
    if is_xefe_user(user) and model in (Shift, Holiday, AttendancePolicy, AttendanceDevice):
        return "This configuration applies to the entire branch."
    if not has_organizational_scope(user):
        return "Ask an administrator to verify your role group and authorized placement."
    return None


class ModelListView(AttendanceAccessMixin, ListView):
    template_name = "attendance/model_list.html"
    context_object_name = "items"
    paginate_by = 20
    permission_required = ""
    page_title = ""
    page_description = ""
    columns = ()
    detail_route = ""
    create_route = ""
    create_permission = ""
    edit_route = ""
    edit_permission = ""
    filters = ()
    date_filter_fields = {}

    def get_authorized_queryset(self):
        return scope_attendance_registry(self.request.user, super().get_queryset())

    def get_filtered_authorized_queryset(self, queryset):
        from core.permissions import parse_record_id

        query = self.request.GET.get("q", "").strip()
        if query and self.search_fields:
            queryset = queryset.filter(self.get_search_query(query))
        for name, lookup, _label, choices in self.filters:
            value = self.request.GET.get(name)
            if not value:
                continue
            if name.endswith("_id"):
                value = parse_record_id(value)
                if value is None:
                    return queryset.none()
            elif not callable(choices) and not any(str(key) == value for key, _ in choices):
                return queryset.none()
            queryset = queryset.filter(**{lookup: value})
        for name, lookup in self.date_filter_fields.items():
            value = self.request.GET.get(name)
            if value:
                try:
                    date = parse_date(value)
                except ValueError:
                    date = None
                if date is None:
                    return queryset.none()
                comparison = "gte" if name == "start_date" else "lte"
                if queryset.model._meta.get_field(lookup.split("__")[0]).get_internal_type() == "DateTimeField":
                    lookup = f"{lookup}__date"
                queryset = queryset.filter(**{f"{lookup}__{comparison}": date})
        return queryset

    def get_queryset(self):
        return self.get_filtered_authorized_queryset(self.get_authorized_queryset())

    def get_search_query(self, query):
        search = Q()
        for field in self.search_fields:
            search |= Q(**{f"{field}__icontains": query})
        return search

    @staticmethod
    def value_for(obj, field):
        if field == "office" and hasattr(obj, "office_id") and obj.office_id is None:
            return "All Offices"
        value = obj
        for part in field.split("__"):
            value = getattr(value, part, None) if value is not None else None
        if value is None or value == "":
            return "—"
        if "__" not in field and hasattr(obj, f"get_{field}_display"):
            value = getattr(obj, f"get_{field}_display")()
        return value

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from core.permissions import is_branch_hr_user, is_director_user, is_employee_group_user, is_xefe_user

        user = self.request.user
        removed_names = set()
        if is_director_user(user) or is_branch_hr_user(user) or is_xefe_user(user):
            removed_names.add("office_id")
        if is_xefe_user(user):
            removed_names.add("department_id")
        if is_employee_group_user(user):
            removed_names.update(("office_id", "department_id", "employee_id"))

        models = {
            "office_id": (Office, "office_name"),
            "department_id": (Department, "department_name"),
            "employee_id": (Employee, "full_name"),
            "shift_id": (Shift, "name"),
            "device_id": (AttendanceDevice, "device_name"),
        }
        authorized = self.get_authorized_queryset().order_by()
        filter_controls = []
        for name, lookup, label, choices in self.filters:
            if name in removed_names:
                continue
            if name in models:
                model, label_field = models[name]
                choices = model.objects.filter(pk__in=authorized.values(lookup)).order_by(
                    label_field, "pk"
                ).values_list("pk", label_field)
            elif self.model is FaceTemplate and name == "provider":
                choices = authorized.order_by("provider").values_list("provider", "provider").distinct()
            else:
                choices = choices() if callable(choices) else choices
            value = self.request.GET.get(name, "")
            if value and not any(str(pk) == value for pk, _ in choices):
                value = ""
            filter_controls.append({"name": name, "label": label, "value": value, "choices": choices})
        can_write = bool(self.create_permission or self.edit_permission) and attendance_write_error(user, self.model) is None
        context.update(
            page_title=self.page_title,
            page_description=self.page_description,
            search_query=self.request.GET.get("q", ""),
            create_url=reverse(self.create_route) if self.create_route else None,
            can_create=can_write and bool(self.create_permission) and user.has_perm(self.create_permission),
            filter_controls=filter_controls,
            start_date=self.request.GET.get("start_date", ""),
            end_date=self.request.GET.get("end_date", ""),
            show_date_filters=bool(self.date_filter_fields),
            columns=self.columns,
            querystring=self.request.GET.copy(),
        )
        query_params = self.request.GET.copy()
        query_params.pop("page", None)
        for removed in removed_names:
            query_params.pop(removed, None)
        context["querystring"] = urlencode(query_params)
        context["table_rows"] = [
            {
                "cells": [self.value_for(item, field) for _label, field in self.columns],
                "url": reverse(self.detail_route, args=[item.pk]),
                "edit_url": (
                    reverse(self.edit_route, args=[item.pk])
                    if can_write and self.edit_route and user.has_perm(self.edit_permission)
                    else None
                ),
                "actions": self.get_row_actions(item),
            }
            for item in context["items"]
        ]
        return context

    def get_row_actions(self, item):
        return []


class ModelDetailView(AttendanceAccessMixin, DetailView):
    template_name = "attendance/model_detail.html"
    permission_required = ""
    page_title = ""
    detail_fields = ()
    back_route = ""
    def get_queryset(self):
        return scope_attendance_registry(self.request.user, super().get_queryset())


    edit_route = ""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            page_title=self.page_title,
            details=[
                (label, ModelListView.value_for(self.object, field))
                for label, field in self.detail_fields
            ],
            back_url=reverse(self.back_route),
            edit_url=reverse(self.edit_route, args=[self.object.pk]) if self.edit_route else None,
            can_edit=bool(self.edit_route)
            and attendance_write_error(self.request.user, self.model) is None
            and self.request.user.has_perm(self.permission_required.replace("view_", "change_")),
        )
        return context


class AttendanceDeactivateView(AttendanceAccessMixin, View):
    model = None
    state_field = "is_active"
    inactive_value = False
    permission_required = ""
    back_route = ""
    action_label = "Deactivate"
    action_reason = "Record deactivated; historical data retained."

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            from core.permissions import is_branch_hr_user, is_xefe_user

            if is_xefe_user(request.user) or not is_branch_hr_user(request.user):
                require_office_scoped_admin(request.user)
        return super().dispatch(request, *args, **kwargs)

    def get_object(self):
        obj = get_object_or_404(self.model, pk=self.kwargs["pk"])
        from core.permissions import is_branch_hr_user, resolve_branch_hr_office
        if is_branch_hr_user(self.request.user):
            office = resolve_branch_hr_office(self.request.user)
            if office is None:
                raise PermissionDenied("Your branch scope could not be resolved.")
            # Block global/shared records that affect all offices for branch HR.
            obj_office = getattr(obj, "office", None)
            model_name = self.model.__name__
            if model_name in {"Holiday", "AttendancePolicy"}:
                if obj_office is None or obj_office.pk != office.pk:
                    raise PermissionDenied("You may only manage records in your authorized branch.")
            elif obj_office is not None and obj_office.pk != office.pk:
                raise PermissionDenied("You may only manage records in your authorized branch.")
        return obj

    def _is_active(self, item):
        value = getattr(item, self.state_field)
        return value is not False and value != self.inactive_value

    def confirmation_context(self, item):
        return {}

    def save_deactivation(self, item, update_fields):
        item.save(update_fields=update_fields)

    def get(self, request, *args, **kwargs):
        item = self.get_object()
        if not self._is_active(item):
            messages.error(request, f"This {self.model._meta.verbose_name} is already inactive.")
            return redirect(self.back_route)
        return render(
            request,
            "core/action_confirm.html",
            {
                "page_title": f"{self.action_label} {self.model._meta.verbose_name}",
                "prompt": f"{self.action_label} this record while retaining historical references:",
                "object_label": str(item),
                "warning": "This status change is recorded in the audit trail; history will not be deleted.",
                "confirm_label": self.action_label,
                "back_url": reverse(self.back_route),
                **self.confirmation_context(item),
            },
        )

    def post(self, request, *args, **kwargs):
        item = self.get_object()
        with transaction.atomic():
            item = self.model.objects.select_for_update().get(pk=item.pk)
            if not self._is_active(item):
                messages.error(request, f"This {self.model._meta.verbose_name} is already inactive.")
                return redirect(self.back_route)
            previous_value = getattr(item, self.state_field)
            office = getattr(item, "office", None)
            log_action(
                actor_user=request.user,
                office=office,
                action=AuditLog.Action.UPDATE,
                entity_type=self.model.__name__,
                object_id=item.pk,
                before_data={self.state_field: previous_value},
                after_data={self.state_field: self.inactive_value},
                reason=self.action_reason,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
            setattr(item, self.state_field, self.inactive_value)
            update_fields = [self.state_field]
            if any(field.name == "updated_at" for field in item._meta.fields):
                update_fields.append("updated_at")
            self.save_deactivation(item, update_fields)
        messages.success(request, f"{item} was {self.action_label.lower()}d.")
        return redirect(self.back_route)


class AttendanceDeleteView(AttendanceAccessMixin, View):
    model = None
    permission_required = ""
    back_route = ""

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            from core.permissions import is_branch_hr_user, is_xefe_user

            if is_xefe_user(request.user) or not is_branch_hr_user(request.user):
                require_office_scoped_admin(request.user)
        return super().dispatch(request, *args, **kwargs)

    def get_object(self):
        obj = get_object_or_404(self.model, pk=self.kwargs["pk"])
        from core.permissions import is_branch_hr_user, resolve_branch_hr_office
        if is_branch_hr_user(self.request.user):
            office = resolve_branch_hr_office(self.request.user)
            if office is None:
                raise PermissionDenied("Your branch scope could not be resolved.")
            obj_office = getattr(obj, "office", None)
            model_name = self.model.__name__
            if model_name in {"Holiday", "AttendancePolicy"}:
                if obj_office is None or obj_office.pk != office.pk:
                    raise PermissionDenied("You may only manage records in your authorized branch.")
            elif obj_office is not None and obj_office.pk != office.pk:
                raise PermissionDenied("You may only manage records in your authorized branch.")
        return obj

    @staticmethod
    def has_references(item):
        return any(
            relation.related_model.objects.filter(
                **{relation.field.attname: item.pk}
            ).exists()
            for relation in item._meta.related_objects
        )

    def get(self, request, *args, **kwargs):
        item = self.get_object()
        if self.has_references(item):
            messages.error(
                request,
                f"This {self.model._meta.verbose_name} is referenced by historical data and cannot be deleted.",
            )
            return redirect(self.back_route)
        return render(
            request,
            "core/action_confirm.html",
            {
                "page_title": f"Delete {self.model._meta.verbose_name}",
                "prompt": "Permanently delete this unused master record:",
                "object_label": str(item),
                "warning": "This action cannot be undone. Any record with dependent history is protected.",
                "confirm_label": "Delete permanently",
                "back_url": reverse(self.back_route),
            },
        )

    def post(self, request, *args, **kwargs):
        try:
            with transaction.atomic():
                item = self.model.objects.select_for_update().get(
                    pk=self.kwargs["pk"]
                )
                if self.has_references(item):
                    messages.error(
                        request,
                        f"This {self.model._meta.verbose_name} is referenced by historical data and cannot be deleted.",
                    )
                    return redirect(self.back_route)
                log_action(
                    actor_user=request.user,
                    office=getattr(item, "office", None),
                    action=AuditLog.Action.DELETE,
                    entity_type=self.model.__name__,
                    object_id=item.pk,
                    before_data={"label": str(item)},
                    reason="Unused attendance master record deleted from the management interface.",
                    ip_address=request.META.get("REMOTE_ADDR"),
                )
                item.delete()
        except self.model.DoesNotExist:
            raise Http404
        except (ProtectedError, IntegrityError):
            messages.error(
                request,
                "This record is in use and cannot be deleted. Deactivate it instead.",
            )
            return redirect(self.back_route)
        messages.success(request, f'"{item}" was deleted.')
        return redirect(self.back_route)


class ShiftDeactivateView(AttendanceDeactivateView):
    model = Shift
    permission_required = "attendance.change_shift"
    back_route = "attendance:shift-list"

    def confirmation_context(self, item):
        revised = copy(item)
        revised.is_active = False
        plan = shift_schedule_plan(revised, item, None, set(), now=timezone.now())
        payload = ["deactivate", shift_plan_payload(item, plan)]
        return {"schedule_plan": plan, "schedule_preview_token": schedule_preview_signature(self.request.user, payload)}

    def save_deactivation(self, item, update_fields):
        item.deactivated_at = timezone.now()
        item.save(update_fields=[*update_fields, "deactivated_at"], _schedule_sync=True)
        sync_shift_general_schedule_changes(item, actor_user=self.request.user)

    def post(self, request, *args, **kwargs):
        item = self.get_object()
        try:
            with transaction.atomic():
                lock_schedule_scope(item.office_id)
                item = Shift.objects.select_for_update().get(pk=item.pk)
                preview = self.confirmation_context(item)
                if request.POST.get("schedule_preview_token") != preview["schedule_preview_token"]:
                    return self.get(request, *args, **kwargs)
                return super().post(request, *args, **kwargs)
        except (DatabaseError, ValidationError, RuntimeError):
            logger.exception("Shift deactivation and schedule synchronization failed.")
            messages.error(request, "The shift and its schedules could not be deactivated together.")
            return self.get(request, *args, **kwargs)


class HolidayDeactivateView(AttendanceDeactivateView):
    model = Holiday
    permission_required = "attendance.change_holiday"
    back_route = "attendance:holiday-list"

    @schedule_atomic()
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)

    def save_deactivation(self, item, update_fields):
        super().save_deactivation(item, update_fields)
        res = sync_holiday_schedules(item, actor_user=self.request.user)
        if res.restored_count > 0:
            messages.info(self.request, f"{res.restored_count} future schedule(s) restored after holiday deactivation.")



class AttendancePolicyDeactivateView(AttendanceDeactivateView):
    model = AttendancePolicy
    permission_required = "attendance.change_attendancepolicy"
    back_route = "attendance:policy-list"


class AttendanceDeviceDeactivateView(KioskAccessMixin, AttendanceDeactivateView):
    model = AttendanceDevice
    state_field = "status"
    inactive_value = AttendanceDevice.Status.INACTIVE
    permission_required = "attendance.change_attendancedevice"
    back_route = "attendance:device-list"
    action_reason = "Attendance device deactivated; verification history retained."


class ShiftDeleteView(AttendanceDeleteView):
    model = Shift
    permission_required = "attendance.delete_shift"
    back_route = "attendance:shift-list"


class AttendanceDeviceDeleteView(KioskAccessMixin, AttendanceDeleteView):
    model = AttendanceDevice
    permission_required = "attendance.delete_attendancedevice"
    back_route = "attendance:device-list"


class ModelFormContextMixin:
    template_name = "attendance/model_form.html"
    page_title = ""
    back_route = ""
    defer_success_message = False

    def dispatch(self, request, *args, **kwargs):
        reason = attendance_write_error(request.user, self.model)
        if reason:
            raise PermissionDenied(reason)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context.get("form")
        context.update(
            page_title=self.page_title,
            back_url=reverse(self.back_route),
            show_preview=hasattr(form, "summary_rows"),
            holiday_notice=getattr(form, "holiday_notice", []),
        )
        return context

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if getattr(self, "form_receives_user", False):
            kwargs["user"] = self.request.user
        return kwargs

    def form_valid(self, form):
        is_create = self.object is None
        old_data = {}
        if not is_create and self.object.pk:
            old_obj = self.model.objects.get(pk=self.object.pk)
            old_data = {"label": str(old_obj)}
        if self.request.POST.get("action") == "preview" and hasattr(form, "summary_rows"):
            # Show the summary first; nothing is saved until HR confirms with Save.
            return self.render_to_response(self.get_context_data(form=form, summary_rows=form.summary_rows()))
        if hasattr(form.instance, "assigned_by_id") and not form.instance.assigned_by_id:
            form.instance.assigned_by = self.request.user
        if hasattr(form.instance, "created_by_id") and not form.instance.created_by_id:
            form.instance.created_by = self.request.user
        if hasattr(form.instance, "updated_by_id"):
            form.instance.updated_by = self.request.user
        for holiday in getattr(form, "holiday_notice", []):
            messages.warning(
                self.request,
                f"Note: {form.instance.work_date} is a holiday ({holiday.name}, {holiday.scope_label}). "
                "The schedule was saved. Holiday attendance is not required.",
            )
        response = super().form_valid(form)
        self.after_form_save(form)
        if not self.defer_success_message:
            messages.success(self.request, f"{self.page_title} saved successfully.")
        office = getattr(self.object, "office", None) or getattr(getattr(self.object, "shift", None), "office", None)
        log_action(
            actor_user=self.request.user,
            office=office,
            action=AuditLog.Action.CREATE if is_create else AuditLog.Action.UPDATE,
            entity_type=self.model.__name__,
            object_id=self.object.pk,
            before_data=old_data,
            after_data={"label": str(self.object)},
            ip_address=self.request.META.get("REMOTE_ADDR"),
        )
        return response

    def after_form_save(self, form):
        return None


class ModelCreateView(AttendanceAccessMixin, ModelFormContextMixin, CreateView):
    permission_required = ""
    list_route = ""
    success_url = ""

    def get_success_url(self):
        return reverse(self.success_url or self.list_route)


class ModelUpdateView(AttendanceAccessMixin, ModelFormContextMixin, UpdateView):
    permission_required = ""
    list_route = ""
    detail_route = ""

    def get_queryset(self):
        return scope_attendance_registry(self.request.user, super().get_queryset(), include_shared=False)

    def get_success_url(self):
        return reverse(self.detail_route, args=[self.object.pk])


class ShiftListView(ModelListView):
    model = Shift
    permission_required = "attendance.view_shift"
    page_title = "Shifts"
    page_description = "Configure work shifts and check-in windows."
    search_fields = ("shift_code", "name", "office__office_name")
    columns = (
        ("Code", "shift_code"), ("Shift", "name"), ("Office", "office__office_name"),
        ("Working time", "time_range"), ("Break", "break_range"),
        ("Scheduled work", "work_duration_display"), ("Grace (min)", "grace_period_minutes"),
        ("Early check-in (min)", "early_checkin_window_minutes"), ("Active", "is_active"),
    )
    detail_route = "attendance:shift-detail"
    create_route = "attendance:shift-create"
    create_permission = "attendance.add_shift"
    filters = (
        ("office_id", "office_id", "Office", lambda: Office.objects.order_by("office_name").values_list("id", "office_name")),
        ("is_active", "is_active", "Status", (("True", "Active"), ("False", "Inactive"))),
    )

    def get_queryset(self):
        return super().get_queryset().select_related("office")

    def get_row_actions(self, item):
        if (
            not AttendanceDeleteView.has_references(item)
            and self.request.user.is_superuser
            and self.request.user.has_perm("attendance.delete_shift")
        ):
            return [{
                "url": reverse("attendance:shift-delete", args=[item.pk]),
                "label": "Delete",
                "icon": "bi-trash",
            }]
        if (
            item.is_active
            and AttendanceDeleteView.has_references(item)
            and self.request.user.is_superuser
            and self.request.user.has_perm("attendance.change_shift")
        ):
            return [{
                "url": reverse("attendance:shift-deactivate", args=[item.pk]),
                "label": "Deactivate",
                "icon": "bi-toggle-off",
            }]
        return []


class ShiftDetailView(ModelDetailView):
    model = Shift
    permission_required = "attendance.view_shift"
    page_title = "Shift Details"
    detail_route = ""
    back_route = "attendance:shift-list"
    edit_route = "attendance:shift-update"
    detail_fields = (
        ("Code", "shift_code"), ("Name", "name"), ("Office", "office"),
        ("Working time", "time_range"), ("Break", "break_range"),
        ("Scheduled work duration", "work_duration_display"),
        ("Grace period (minutes)", "grace_period_minutes"),
        ("Early check-in (minutes before start)", "early_checkin_window_minutes"),
        ("Recurring schedule", "recurring_schedule_display"),
        ("Recurrence period", "recurrence_period_display"),
        ("Working days", "working_days_display"),
        ("Target employees", "target_assignments_display"),
        ("Active", "is_active"), ("Created", "created_at"), ("Updated", "updated_at"),
    )

    def get_queryset(self):
        return super().get_queryset().select_related("office")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            can_delete=(
                not AttendanceDeleteView.has_references(self.object)
                and self.request.user.is_superuser
                and self.request.user.has_perm("attendance.delete_shift")
            ),
            delete_url=reverse(
                "attendance:shift-delete", args=[self.object.pk]
            ),
            can_deactivate=(
                self.object.is_active
                and AttendanceDeleteView.has_references(self.object)
                and self.request.user.is_superuser
                and self.request.user.has_perm("attendance.change_shift")
            ),
            action_url=reverse(
                "attendance:shift-deactivate", args=[self.object.pk]
            ),
            action_label="Deactivate shift",
        )
        return context


class ShiftSaveMixin:
    defer_success_message = True

    def after_form_save(self, form):
        apply_shift_timing_plan(self.schedule_plan, self.request.user)
        if (self.previous_shift and self.object.is_active and not self.object.recurring_schedule_enabled
                and not self.previous_shift.recurring_schedule_enabled):
            self.schedule_sync_result = GenerationResult()
            return
        sync_options = {}
        if self.effective_sync_date is not None:
            sync_options.update(effective_date=self.effective_sync_date, previous_shift=self.previous_shift)
        self.schedule_sync_result = sync_shift_general_schedule_changes(
            self.object, actor_user=self.request.user, **sync_options,
        )

    @schedule_access()
    def post(self, request, *args, **kwargs):
        # ShiftForm reads schedule usage before validation and before the write transaction.
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        self.schedule_plan = []
        self.previous_shift = None
        self.effective_sync_date = None
        try:
            with transaction.atomic():
                if self.object is not None:
                    lock_schedule_scope(self.object.office_id)
                    self.previous_shift = Shift.objects.select_for_update().get(pk=self.object.pk)
                    proposed = form.instance
                    timing_changed = any(getattr(proposed, field) != getattr(self.previous_shift, field)
                                         for field in SHIFT_TIMING_FIELDS)
                    effective = form.cleaned_data.get("effective_work_date") if timing_changed else None
                    if timing_changed:
                        if effective is None:
                            form.add_error("effective_work_date", "Choose the first work date to synchronize.")
                            return self.form_invalid(form)
                        if effective < timezone.localdate(timezone=office_timezone(proposed.office)):
                            form.add_error("effective_work_date", "Choose today or a later work date in the office timezone.")
                            return self.form_invalid(form)
                    self.effective_sync_date = effective
                    active_changed = proposed.is_active != self.previous_shift.is_active
                    if timing_changed or active_changed:
                        targets = {assignment.pk for assignment in form.cleaned_data["target_assignments"]}
                        self.schedule_plan = shift_schedule_plan(
                            proposed, self.previous_shift, effective, targets, now=timezone.now(),
                        )
                        inputs = {key: values for key, values in self.request.POST.lists()
                                  if key not in {"csrfmiddlewaretoken", "action", "schedule_preview_token"}}
                        payload = ["shift-edit", shift_plan_payload(self.previous_shift, self.schedule_plan), inputs]
                        if self.request.POST.get("action") == "preview" or not schedule_preview_signature(
                            self.request.user, payload, self.request.POST.get("schedule_preview_token", ""),
                        ):
                            return self.render_to_response(self.get_context_data(
                                form=form, summary_rows=form.summary_rows(), schedule_plan=self.schedule_plan,
                                schedule_preview_token=schedule_preview_signature(self.request.user, payload),
                            ))
                        if active_changed:
                            proposed.deactivated_at = None if proposed.is_active else timezone.now()
                    elif self.request.POST.get("schedule_preview_token"):
                        form.add_error(None, "The Shift changed after this preview. Review the current Shift before saving.")
                        return self.form_invalid(form)
                form.confirmed_schedule_sync = True
                response = super().form_valid(form)
        except Exception:
            logger.exception("Shift save and schedule synchronization failed.")
            form.add_error(
                None,
                "The shift and its schedules could not be saved consistently. "
                "No changes were saved. Please try again, or contact an administrator if this continues.",
            )
            return self.form_invalid(form)

        if response.status_code == 302:
            messages.success(self.request, f"{self.page_title} saved successfully.")
            self.add_schedule_sync_message(self.schedule_sync_result)
            if self.schedule_plan:
                changed = sum(row.disposition == "Update" for row in self.schedule_plan)
                messages.info(self.request, f"Synchronized timing on {changed} saved schedule(s).")
        return response

    def add_schedule_sync_message(self, result):
        return None


class ShiftCreateView(ShiftSaveMixin, ModelCreateView):
    template_name = "attendance/shift_form.html"
    form_receives_user = True
    model = Shift
    form_class = ShiftForm
    permission_required = "attendance.add_shift"
    page_title = "Add Shift"
    back_route = "attendance:shift-list"
    list_route = "attendance:shift-list"

    def after_form_save(self, form):
        if self.object.recurring_schedule_enabled:
            super().after_form_save(form)
        else:
            self.schedule_sync_result = None

    def add_schedule_sync_message(self, result):
        if self.object.recurring_schedule_enabled:
            messages.info(
                self.request,
                f"General Schedule generated {result.created_count} routine schedule(s) "
                f"({result.skipped_holiday_count} holidays skipped, {result.conflict_count} conflicts reported).",
            )


class ShiftUpdateView(ShiftSaveMixin, ModelUpdateView):
    template_name = "attendance/shift_form.html"
    form_receives_user = True
    model = Shift
    form_class = ShiftForm
    permission_required = "attendance.change_shift"
    page_title = "Edit Shift"
    back_route = "attendance:shift-list"
    detail_route = "attendance:shift-detail"
    queryset = Shift.objects.select_related("office")

    def add_schedule_sync_message(self, result):
        if self.object.recurring_schedule_enabled:
            messages.info(
                self.request,
                f"General Schedule synced: {result.created_count} schedule(s) created, "
                f"{result.cancelled_count} cancelled, {result.restored_count} restored.",
            )
        elif result.cancelled_count > 0:
            messages.info(
                self.request,
                f"General Schedule disabled: {result.cancelled_count} future routine schedule(s) cancelled.",
            )


def scope_schedules(user, queryset):
    from core.permissions import (
        is_employee_group_user, resolve_employee_assignment, scope_organizational_queryset,
    )

    if is_employee_group_user(user):
        assignment = resolve_employee_assignment(user)
        return queryset.filter(employee_assignment__employee=assignment.employee) if assignment else queryset.none()
    queryset = scope_organizational_queryset(
        user, queryset, "employee_assignment__position__office_id",
        "employee_assignment__position__department_id",
    )
    return scope_organizational_queryset(user, queryset, "shift__office_id")


class ScheduleListView(ModelListView):
    model = EmployeeSchedule
    permission_required = "attendance.view_employeeschedule"
    page_title = "Employee Schedules"
    page_description = "Planned shifts per employee and date. These are planned times, not attendance records."
    search_fields = (
        "employee_assignment__employee__employee_id",
        "employee_assignment__employee__full_name",
        "shift__name",
    )
    columns = (
        ("Employee ID / Name", "employee_label"),
        ("Office", "shift__office__office_name"), ("Shift", "shift__name"),
        ("Work date", "work_date"), ("Scheduled start", "scheduled_start_display"),
        ("Break", "break_display"), ("Scheduled end", "scheduled_end_display"),
        ("Source", "get_schedule_source_display"),
        ("Schedule status", "schedule_status_label"),
    )
    detail_route = "attendance:schedule-detail"
    edit_route = "attendance:schedule-update"
    edit_permission = "attendance.change_employeeschedule"
    create_route = "attendance:schedule-create"
    create_permission = "attendance.add_employeeschedule"
    filters = (
        ("office_id", "shift__office_id", "Office", lambda: Office.objects.order_by("office_name").values_list("id", "office_name")),
        ("department_id", "employee_assignment__position__department_id", "Department", lambda: Department.objects.order_by("department_name").values_list("id", "department_name")),
        ("employee_id", "employee_assignment__employee_id", "Employee", lambda: [
            (pk, f"{code} — {name}")
            for pk, code, name in Employee.objects.order_by("employee_id").values_list("id", "employee_id", "full_name")
        ]),
        ("shift_id", "shift_id", "Shift", lambda: Shift.objects.order_by("name").values_list("id", "name")),
        ("schedule_source", "schedule_source", "Source", EmployeeSchedule.ScheduleSource.choices),
        ("status", "effective_status", "Status", (*EmployeeSchedule.Status.choices, ("holiday", "Holiday"))),
        ("duty", "is_business_trip", "Duty", (("True", "Business Trip"),)),
    )
    date_filter_fields = {"start_date": "work_date", "end_date": "work_date"}

    def get_authorized_queryset(self):
        return scope_schedules(self.request.user, EmployeeSchedule.objects.select_related(
            "employee_assignment__employee", "employee_assignment__position__office",
            "employee_assignment__position__department", "shift__office", "attendance_record__leave_request",
        ).annotate(
            is_business_trip=Q(attendance_record__business_trip_request__isnull=False),
            calendar_holiday=holiday_exists(),
            effective_status=Case(
                When(
                    Q(status__in=EmployeeSchedule.LIVE_STATUSES) | EmployeeSchedule.holiday_cancellation(),
                    calendar_holiday=True, then=Value("holiday"),
                ),
                default=F("status"),
            ),
        ))

    def get_row_actions(self, item):
        if (
            item.status in EmployeeSchedule.LIVE_STATUSES
            and item.scheduled_start_at > timezone.now()
            and not AttendanceRecord.objects.filter(schedule_id=item.pk).exists()
            and not item.face_verification_logs.exists()
            and self.request.user.is_superuser
            and self.request.user.has_perm("attendance.change_employeeschedule")
        ):
            return [{
                "url": reverse("attendance:schedule-cancel", args=[item.pk]),
                "label": "Cancel",
                "icon": "bi-x-circle",
            }]
        return []


class ScheduleDetailView(ModelDetailView):
    """Read-only schedule detail: planned times, the expected event order, and (separately) real events."""

    model = EmployeeSchedule
    template_name = "attendance/schedule_detail.html"
    permission_required = "attendance.view_employeeschedule"
    page_title = "Schedule Details"
    back_route = "attendance:schedule-list"
    edit_route = "attendance:schedule-update"

    def get_queryset(self):
        return scope_schedules(self.request.user, EmployeeSchedule.objects.select_related(
            "employee_assignment__employee", "employee_assignment__position__department",
            "employee_assignment__position__office", "shift__office", "assigned_by", "attendance_record__leave_request",
        ))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        schedule = self.object
        employee = schedule.employee
        record = _scope_attendance_record_queryset(
            self.request.user, AttendanceRecord.objects.filter(schedule_id=schedule.pk)
        ).first()
        context["schedule"] = schedule
        plan_rows = [
            ("Employee ID", employee.employee_id),
            ("Employee full name", employee.full_name),
            ("Office / Branch", schedule.office.office_name),
            ("Assignment / Position", schedule.assignment_label),
            ("Shift", f"{schedule.shift.name} ({schedule.shift.shift_code})"),
            ("Work date", schedule.work_date),
            ("Scheduled start", schedule.scheduled_start_display),
            ("Scheduled break start", schedule.scheduled_break_start_display),
            ("Scheduled break end", schedule.scheduled_break_end_display),
            ("Scheduled end", schedule.scheduled_end_display),
            ("Break duration", f"{schedule.break_minutes} minutes" if schedule.break_minutes is not None else "Unavailable"),
            ("Scheduled work duration", f"{schedule.work_duration_display} (break excluded)"),
            ("Grace period (frozen with the schedule)", f"{schedule.effective_grace_minutes} minutes"),
            ("Early check-in window (frozen)", f"{schedule.effective_early_checkin_minutes} minutes"),
            ("Schedule status", schedule.schedule_status_label),
            ("Schedule source", schedule.get_schedule_source_display()),
        ]
        if schedule.cancelled_by_holiday:
            plan_rows.append(("Cancelled by holiday", schedule.cancelled_by_holiday.name))
        plan_rows.extend([
            ("Assigned by", schedule.assigned_by or "\u2014"),
            ("Notes", schedule.notes or "\u2014"),
        ])
        context["plan_rows"] = plan_rows

        context["expected_sequence"] = [
            {"label": "Check In", "planned": schedule.scheduled_start_display},
            {"label": "Break Out", "planned": schedule.scheduled_break_start_display},
            {"label": "Break In", "planned": schedule.scheduled_break_end_display},
            {"label": "Check Out", "planned": schedule.scheduled_end_display},
        ]
        context["attendance_record"] = record
        context["actual_events"] = (
            list(record.events.select_related("verification_log").order_by("occurred_at")) if record else []
        )
        context["can_cancel"] = (
            schedule.status in EmployeeSchedule.LIVE_STATUSES
            and schedule.scheduled_start_at > timezone.now()
            and record is None
            and not schedule.face_verification_logs.exists()
            and self.request.user.is_superuser
            and self.request.user.has_perm("attendance.change_employeeschedule")
        )
        context["action_url"] = reverse("attendance:schedule-cancel", args=[schedule.pk])
        context["action_label"] = "Cancel schedule"
        context["can_correct_timing"] = self.request.user.has_perms(ScheduleTimingCorrectionView.permission_required)
        context["can_recover_legacy_schedule"] = (
            schedule.status == EmployeeSchedule.Status.CANCELLED
            and not schedule.cancellation_reason
            and not schedule.deactivation_records.exists()
            and self.request.user.is_superuser
            and self.request.user.has_perm("attendance.change_employeeschedule")
        )
        context["can_review_deactivation_recovery"] = (
            schedule.status == EmployeeSchedule.Status.CANCELLED
            and schedule.deactivation_records.filter(restored_at__isnull=True).exists()
            and self.request.user.is_superuser
            and self.request.user.has_perm("attendance.change_employeeschedule")
        )
        context["deactivation_recovery_url"] = reverse(
            "attendance:schedule-recover-deactivation", args=[schedule.pk]
        )
        context["legacy_recovery_url"] = reverse(
            "attendance:schedule-recover-legacy", args=[schedule.pk]
        )
        return context


class ScheduleFormMixin:
    template_name = "attendance/schedule_form.html"
    form_receives_user = True
    model = EmployeeSchedule
    form_class = EmployeeScheduleForm
    back_route = "attendance:schedule-list"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context["form"]
        context.update(
            preview_url=reverse("attendance:schedule-preview"),
            schedule_pk=self.object.pk if getattr(self, "object", None) and self.object.pk else "",
            historical_notes=getattr(form, "historical_notes", []),
            shift_timing_out_of_sync=getattr(form, "shift_timing_out_of_sync", False),
        )
        return context


class ScheduleCreateView(ScheduleFormMixin, ModelCreateView):
    permission_required = "attendance.add_employeeschedule"
    page_title = "Add Employee Schedule"
    list_route = "attendance:schedule-list"

    def form_valid(self, form):
        if self.request.POST.get("action") == "preview":
            return super().form_valid(form)
        schedule = form.instance
        with transaction.atomic():
            lock_schedule_scope(schedule.shift.office_id)
            shift = Shift.objects.select_for_update().get(pk=schedule.shift_id)
            if not shift.is_active:
                form.add_error("shift", "The Shift was deactivated. Select an active Shift.")
                return self.form_invalid(form)
            schedule.shift = shift
            try:
                schedule.take_snapshot()
                schedule.full_clean()
            except (ShiftTimingError, ValidationError) as exc:
                form.add_error(None, exc.messages if isinstance(exc, ValidationError) else exc.message)
                return self.form_invalid(form)
            return super().form_valid(form)


class ScheduleUpdateView(ScheduleFormMixin, ModelUpdateView):
    def get_queryset(self):
        return scope_schedules(self.request.user, super().get_queryset())

    permission_required = "attendance.change_employeeschedule"
    page_title = "Edit Employee Schedule"
    detail_route = "attendance:schedule-detail"
    queryset = EmployeeSchedule.objects.select_related(
        "employee_assignment__employee", "employee_assignment__position", "shift__office"
    )

    @schedule_access()
    def post(self, request, *args, **kwargs):
        schedule = self.get_object()
        source_office_id = schedule.shift.office_id
        office_ids = {source_office_id}
        destination_id = parse_record_id(request.POST.get("office"))
        if destination_id and offices_for_user(request.user).filter(pk=destination_id).exists():
            office_ids.add(destination_id)
        with transaction.atomic():
            for office_id in sorted(office_ids):
                lock_schedule_scope(office_id)
            if self.get_object().shift.office_id != source_office_id:
                messages.error(request, "The schedule moved to another office. Review its current details before editing.")
                return redirect("attendance:schedule-detail", pk=schedule.pk)
            return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        refresh_requested = form.cleaned_data.get("refresh_shift_timing", False)
        before = None
        if refresh_requested and self.request.POST.get("action") != "preview":
            saved_schedule = EmployeeSchedule.objects.select_related("shift__office").get(pk=self.object.pk)
            before = {
                **schedule_audit_timing(saved_schedule),
                "timing_override": saved_schedule.timing_override,
                "grace_period_minutes": saved_schedule.grace_period_minutes,
                "early_checkin_window_minutes": saved_schedule.early_checkin_window_minutes,
            }
        response = super().form_valid(form)
        if before is not None and response.status_code == 302:
            schedule = self.object
            after = {
                **schedule_audit_timing(schedule),
                "timing_override": schedule.timing_override,
                "grace_period_minutes": schedule.grace_period_minutes,
                "early_checkin_window_minutes": schedule.early_checkin_window_minutes,
            }
            log_action(
                actor_user=self.request.user,
                office=schedule.shift.office,
                action=AuditLog.Action.UPDATE,
                entity_type="EmployeeSchedule",
                object_id=schedule.pk,
                before_data=before,
                after_data=after,
                reason="Employee schedule refreshed from the current Shift timing.",
                ip_address=self.request.META.get("REMOTE_ADDR"),
            )
        return response


class ScheduleTimingCorrectionView(AttendanceAccessMixin, View):
    permission_required = (
        "attendance.view_employeeschedule", "attendance.change_employeeschedule", "attendance.correct_schedule_timing",
    )
    template_name = "attendance/schedule_timing_correction.html"

    def get_schedule(self, pk):
        return get_object_or_404(scope_schedules(self.request.user, EmployeeSchedule.objects.all()), pk=pk)

    def render_form(self, schedule, form, plan=None, token=""):
        return render(self.request, self.template_name, {
            "schedule": schedule, "form": form, "schedule_plan": plan,
            "schedule_preview_token": token, "attendance_record": getattr(schedule, "attendance_record", None),
        })

    def get(self, request, pk):
        schedule = self.get_schedule(pk)
        tz = office_timezone(schedule.office)
        initial = {field: timezone.localtime(value, tz).strftime("%H:%M:%S")
                   for field, value in zip(SHIFT_TIMING_FIELDS, schedule_timing_values(schedule)) if value is not None}
        return self.render_form(schedule, ScheduleTimingCorrectionForm(initial=initial))

    def post(self, request, pk):
        schedule = self.get_schedule(pk)
        form = ScheduleTimingCorrectionForm(request.POST)
        if not form.is_valid():
            return self.render_form(schedule, form)

        with transaction.atomic():
            lock_schedule_scope(schedule.office.pk)
            schedule = self.get_schedule(pk)
            record = AttendanceRecord.objects.select_for_update().filter(schedule=schedule).first()
            proposed = SimpleNamespace(
                office=schedule.office, grace_period_minutes=schedule.effective_grace_minutes,
                early_checkin_window_minutes=schedule.effective_early_checkin_minutes,
                **{field: form.cleaned_data[field] for field in SHIFT_TIMING_FIELDS},
            )
            try:
                snapshot = build_schedule_snapshot(proposed, schedule.work_date)
            except ShiftTimingError as exc:
                form.add_error(exc.field, exc.message)
                return self.render_form(schedule, form)
            times = snapshot_timing_values(snapshot)
            if overlapping_schedules(schedule.employee.pk, snapshot.start, snapshot.end, exclude_pk=schedule.pk).exists():
                form.add_error(None, "The corrected interval overlaps another saved schedule.")
                return self.render_form(schedule, form)

            reason = form.cleaned_data["reason"]
            payload = ["correction", schedule.pk, schedule.updated_at, record.updated_at if record else None, times, reason]
            if request.POST.get("action") != "save" or not schedule_preview_signature(
                request.user, payload, request.POST.get("schedule_preview_token", ""),
            ):
                return self.render_form(
                    schedule, form, [ScheduleTimingChange(schedule, "Correct", reason, snapshot)],
                    schedule_preview_signature(request.user, payload),
                )

            before = schedule_audit_timing(schedule)
            before["timing_override"] = schedule.timing_override
            before["expected_minutes"] = schedule.scheduled_work_minutes
            for field, value in zip(SCHEDULE_TIMING_FIELDS, times):
                setattr(schedule, field, value)
            schedule.timing_override = True
            schedule.save(update_fields=[*SCHEDULE_TIMING_FIELDS, "timing_override", "updated_at"])
            after = schedule_audit_timing(schedule)
            after.update(timing_override=True, expected_minutes=schedule.scheduled_work_minutes,
                         attendance_record_id=record.pk if record else None)
            log_action(actor_user=request.user, office=schedule.office, action=AuditLog.Action.UPDATE,
                       entity_type="EmployeeSchedule", object_id=schedule.pk, before_data=before,
                       after_data=after, reason=reason, ip_address=request.META.get("REMOTE_ADDR"))
        messages.success(request, "Saved schedule timing corrected.")
        return redirect("attendance:schedule-detail", pk=schedule.pk)


class SchedulePreviewView(AttendanceAccessMixin, View):
    """JSON preview of the planned times for the chosen office/employee/shift/date. Saves nothing.

    It applies the same eligibility rules as the form, so it never reveals employees or shifts the
    user could not schedule.
    """

    def has_permission(self):
        user = self.request.user
        return user.is_authenticated and (
            user.has_perm("attendance.add_employeeschedule") or user.has_perm("attendance.change_employeeschedule")
        )

    def get(self, request):
        params = request.GET
        office_id = parse_record_id(params.get("office"))
        assignment_id = parse_record_id(params.get("employee_assignment"))
        shift_id = parse_record_id(params.get("shift"))
        schedule_id = parse_record_id(params.get("schedule"))
        try:
            work_date = parse_date(params.get("work_date", ""))
        except ValueError:
            work_date = None
        if params.get("schedule") and schedule_id is None:
            return JsonResponse({"ok": False, "errors": ["Select a valid schedule."]}, status=400)
        if not (office_id and assignment_id and shift_id and work_date):
            return JsonResponse({
                "ok": False, "incomplete": True,
                "message": "Choose office, employee, shift and work date to see the planned times.",
            })

        existing = None
        if schedule_id:
            existing = scope_schedules(
                request.user, EmployeeSchedule.objects.select_related("shift__office", "attendance_record__attendance_policy")
            ).filter(pk=schedule_id).first()
            if existing is None:
                raise PermissionDenied("This schedule is outside your authorized scope.")
        offices = offices_for_user(request.user)
        office = offices.filter(pk=office_id).first()
        if office is None and existing is not None and existing.shift.office_id == office_id:
            office = existing.shift.office  # saved office stays visible on Edit
        if office is None:
            return JsonResponse({"ok": False, "errors": ["You cannot schedule employees for this office."]})

        assignments = eligible_assignments(offices, user=request.user)
        shifts = eligible_shifts(offices)
        if existing is not None:
            assignments = EmployeeAssignment.objects.filter(
                Q(pk__in=assignments.values("pk")) | Q(pk=existing.employee_assignment_id)
            )
            shifts = Shift.objects.filter(Q(pk__in=shifts.values("pk")) | Q(pk=existing.shift_id))
        assignment = assignments.select_related(
            "employee", "position__office", "position__department"
        ).filter(pk=assignment_id).first()
        shift = shifts.select_related("office").filter(pk=shift_id).first()
        errors = []
        if assignment is None:
            errors.append("This employee cannot be scheduled (not active, or not available to you).")
        elif assignment.position.office_id != office.pk:
            errors.append("This employee is not assigned to the selected office.")
        if shift is None:
            errors.append("This shift is not available (inactive or not available to you).")
        elif shift.office_id != office.pk:
            errors.append("This shift belongs to a different office.")
        if errors:
            return JsonResponse({"ok": False, "errors": errors})

        same_as_saved = (
            existing is not None
            and existing.employee_assignment_id == assignment.pk
            and existing.shift_id == shift.pk
            and existing.work_date == work_date
            and params.get("refresh_shift_timing") != "true"
        )
        if same_as_saved:  # show the frozen snapshot, not the (possibly edited) shift template
            start, break_start, break_end, end = (
                existing.scheduled_start_at, existing.scheduled_break_start_at,
                existing.scheduled_break_end_at, existing.scheduled_end_at,
            )
            source = "saved"
            break_minutes = existing.break_minutes
            work_minutes = existing.scheduled_work_minutes
        else:
            try:
                snapshot = build_schedule_snapshot(shift, work_date)
            except ShiftTimingError as exc:
                return JsonResponse({"ok": False, "errors": [exc.message + " Edit the shift first."]})
            start, break_start, break_end, end = snapshot.start, snapshot.break_start, snapshot.break_end, snapshot.end
            source = "shift"
            break_minutes = int((break_end - break_start).total_seconds() // 60)
            work_minutes = int((end - start).total_seconds() // 60) - break_minutes

        warnings = []
        holidays = [
            {"name": h.name, "scope": h.scope_label} for h in holidays_on(shift.office, work_date)
        ]
        if not same_as_saved:
            clash = overlapping_schedules(assignment.employee_id, start, end, exclude_pk=schedule_id).first()
            if clash is not None:
                warnings.append(
                    f"This employee already has an overlapping schedule on {clash.work_date} "
                    f"({clash.scheduled_start_display} to {clash.scheduled_end_display}). Saving will be refused."
                )
        try:
            if same_as_saved:
                policy = attendance_policy_for_schedule(existing, getattr(existing, "attendance_record", None))
            else:
                policy = policy_for(shift.office, work_date, shift=shift)
        except AmbiguousAttendancePolicy as exc:
            return JsonResponse({"ok": False, "errors": [str(exc)]})
        closes = attendance_closing_at(end, shift.office, policy)
        if closes is None:
            warnings.append("No configured attendance closing policy applies to this shift and work date.")
        closing_label = (
            timezone.localtime(closes, timezone=office_timezone(shift.office)).strftime("%Y-%m-%d %H:%M:%S %Z")
            if closes is not None else "No closing deadline configured"
        )
        local = lambda value: format_local(value, work_date)  # noqa: E731
        return JsonResponse({
            "ok": True,
            "source": source,
            "warnings": warnings,
            "holidays": holidays,
            "preview": {
                "employee_id": assignment.employee.employee_id,
                "employee_name": assignment.employee.full_name,
                "office": office.office_name,
                "position": assignment_position_label(assignment),
                "shift": f"{shift.name} ({shift.shift_code})",
                "work_date": work_date.isoformat(),
                "scheduled_start": local(start),
                "scheduled_break_start": local(break_start),
                "scheduled_break_end": local(break_end),
                "scheduled_end": local(end),
                "attendance_closes_at": closing_label,
                "break_duration": f"{break_minutes} minutes" if break_minutes is not None else "Unavailable",
                "work_duration": f"{format_minutes(work_minutes)} (break excluded)" if work_minutes is not None else "Unavailable",
                "sequence": ["CHECK_IN", "BREAK_OUT", "BREAK_IN", "CHECK_OUT"],
            },
        })


class ScheduleCancelView(AttendanceAccessMixin, View):
    permission_required = "attendance.change_employeeschedule"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            from core.permissions import is_branch_hr_user
            if not is_branch_hr_user(request.user):
                require_office_scoped_admin(request.user)
        return super().dispatch(request, *args, **kwargs)

    def _get_schedule(self, pk, *, lock=False):
        queryset = EmployeeSchedule.objects.all()
        if lock:
            authorized = scope_schedules(self.request.user, queryset)
            return get_object_or_404(queryset.select_for_update(), pk__in=authorized.values("pk"), pk=pk)
        return get_object_or_404(scope_schedules(self.request.user, queryset), pk=pk)

    def get(self, request, pk):
        schedule = self._get_schedule(pk)
        if schedule.status not in EmployeeSchedule.LIVE_STATUSES:
            messages.error(request, "Only a planned or published schedule can be cancelled.")
            return redirect("attendance:schedule-detail", pk=schedule.pk)
        if (schedule.scheduled_start_at <= timezone.now() or hasattr(schedule, "attendance_record")
                or schedule.face_verification_logs.exists()):
            messages.error(request, "A started schedule or a schedule with attendance evidence cannot be cancelled.")
            return redirect("attendance:schedule-detail", pk=schedule.pk)
        return render(
            request,
            "core/action_confirm.html",
            {
                "page_title": "Cancel employee schedule",
                "prompt": "Cancel this scheduled shift while retaining its schedule record:",
                "object_label": str(schedule),
                "warning": "A schedule linked to attendance history cannot be cancelled. This cancellation is recorded in the audit trail.",
                "confirm_label": "Cancel schedule",
                "back_url": reverse("attendance:schedule-detail", args=[schedule.pk]),
            },
        )

    def post(self, request, pk):
        with transaction.atomic():
            lock_sqlite_schedule_writer()
            lock_schedule_scope(self._get_schedule(pk).shift.office_id)
            schedule = self._get_schedule(pk, lock=True)
            if schedule.status not in EmployeeSchedule.LIVE_STATUSES:
                messages.error(request, "Only a planned or published schedule can be cancelled.")
                return redirect("attendance:schedule-detail", pk=schedule.pk)
            if (schedule.scheduled_start_at <= timezone.now() or hasattr(schedule, "attendance_record")
                    or schedule.face_verification_logs.exists()):
                messages.error(request, "A started schedule or a schedule with attendance evidence cannot be cancelled.")
                return redirect("attendance:schedule-detail", pk=schedule.pk)
            previous_status = schedule.status
            schedule.status = EmployeeSchedule.Status.CANCELLED
            schedule.cancellation_reason = EmployeeSchedule.CancellationReason.MANUAL
            schedule.full_clean()
            log_action(
                actor_user=request.user,
                office=schedule.shift.office,
                action=AuditLog.Action.UPDATE,
                entity_type="EmployeeSchedule",
                object_id=schedule.pk,
                before_data={"status": previous_status},
                after_data={"status": schedule.status},
                reason="Scheduled shift cancelled; schedule record retained.",
                ip_address=request.META.get("REMOTE_ADDR"),
            )
            schedule.save(update_fields=["status", "cancellation_reason", "updated_at"])
        messages.success(request, "Schedule cancelled.")
        return redirect("attendance:schedule-detail", pk=schedule.pk)


class LegacyScheduleRecoveryView(ScheduleCancelView):
    """Explicit, one-schedule recovery for cancelled rows without reliable provenance."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied("Only a superuser may review legacy schedule recovery.")
        return super().dispatch(request, *args, **kwargs)

    def _render_preview(self, request, schedule, form=None, check=None):
        if check is None:
            from attendance.services.schedule_recovery import check_legacy_schedule_recovery

            check = check_legacy_schedule_recovery(schedule)
        if form is None and check.allowed:
            form = LegacyScheduleRecoveryForm(
                initial={"target_status": EmployeeSchedule.Status.SCHEDULED}
            )
        timing_rows = []
        timing_basis = ""
        if check.allowed:
            snapshot = check.snapshot
            timing_basis = (
                "Current Shift timing will be used."
                if snapshot is not None
                else "Saved individual timing will be preserved."
            )
            timing_rows = [
                (
                    "Start",
                    format_local(snapshot.start, schedule.work_date)
                    if snapshot is not None else schedule.scheduled_start_display,
                ),
                (
                    "Break start",
                    format_local(snapshot.break_start, schedule.work_date)
                    if snapshot is not None and snapshot.break_start
                    else schedule.scheduled_break_start_display,
                ),
                (
                    "Break end",
                    format_local(snapshot.break_end, schedule.work_date)
                    if snapshot is not None and snapshot.break_end
                    else schedule.scheduled_break_end_display,
                ),
                (
                    "End",
                    format_local(snapshot.end, schedule.work_date)
                    if snapshot is not None else schedule.scheduled_end_display,
                ),
            ]
        return render(
            request,
            "attendance/schedule_recovery.html",
            {
                "page_title": "Review legacy schedule recovery",
                "schedule": schedule,
                "form": form,
                "eligible": check.allowed,
                "blocked_reason": check.reason,
                "timing_rows": timing_rows,
                "timing_basis": timing_basis,
                "back_url": reverse("attendance:schedule-detail", args=[schedule.pk]),
            },
        )

    def get(self, request, pk):
        schedule = self._get_schedule(pk)
        return self._render_preview(request, schedule)

    def post(self, request, pk):
        schedule = self._get_schedule(pk)
        form = LegacyScheduleRecoveryForm(request.POST)
        if not form.is_valid():
            return self._render_preview(request, schedule, form=form)
        try:
            from attendance.services.schedule_recovery import recover_legacy_cancelled_schedule

            schedule = recover_legacy_cancelled_schedule(
                schedule.pk,
                target_status=form.cleaned_data["target_status"],
                reason=form.cleaned_data["reason"],
                actor_user=request.user,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self._render_preview(request, self._get_schedule(pk), form=form)
        messages.success(
            request,
            f"Schedule #{schedule.pk} was explicitly recovered as {schedule.get_status_display()}.",
        )
        return redirect("attendance:schedule-detail", pk=schedule.pk)


class DeactivationScheduleRecoveryView(ScheduleCancelView):
    """Explicit, one-schedule recovery using recorded deactivation provenance."""

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied("Only a superuser may review deactivation schedule recovery.")
        return super().dispatch(request, *args, **kwargs)

    def _render_preview(self, request, schedule, form=None, check=None):
        from attendance.services.schedule_recovery import check_deactivation_schedule_recovery

        if check is None:
            check = check_deactivation_schedule_recovery(schedule)
        provenance = schedule.deactivation_records.filter(
            restored_at__isnull=True,
        ).select_related("operation").order_by(
            "-operation__deactivated_at", "-operation_id", "-pk",
        ).first()
        if form is None and check.allowed:
            form = DeactivationScheduleRecoveryForm()
        timing_rows = []
        timing_basis = ""
        if check.allowed:
            snapshot = check.snapshot
            timing_basis = (
                "Current Shift timing will be used."
                if snapshot is not None
                else "Saved individual timing will be preserved."
            )
            timing_rows = [
                (
                    "Start",
                    format_local(snapshot.start, schedule.work_date)
                    if snapshot is not None else schedule.scheduled_start_display,
                ),
                (
                    "Break start",
                    format_local(snapshot.break_start, schedule.work_date)
                    if snapshot is not None and snapshot.break_start
                    else schedule.scheduled_break_start_display,
                ),
                (
                    "Break end",
                    format_local(snapshot.break_end, schedule.work_date)
                    if snapshot is not None and snapshot.break_end
                    else schedule.scheduled_break_end_display,
                ),
                (
                    "End",
                    format_local(snapshot.end, schedule.work_date)
                    if snapshot is not None else schedule.scheduled_end_display,
                ),
            ]
        return render(
            request,
            "attendance/schedule_recovery.html",
            {
                "page_title": "Review deactivation schedule recovery",
                "recovery_type": "deactivation",
                "schedule": schedule,
                "form": form,
                "eligible": check.allowed,
                "blocked_reason": check.reason,
                "timing_rows": timing_rows,
                "timing_basis": timing_basis,
                "previous_status_display": (
                    dict(EmployeeSchedule.Status.choices).get(provenance.previous_status, "")
                    if provenance else ""
                ),
                "back_url": reverse("attendance:schedule-detail", args=[schedule.pk]),
            },
        )

    def get(self, request, pk):
        schedule = self._get_schedule(pk)
        return self._render_preview(request, schedule)

    def post(self, request, pk):
        schedule = self._get_schedule(pk)
        form = DeactivationScheduleRecoveryForm(request.POST)
        if not form.is_valid():
            return self._render_preview(request, schedule, form=form)
        try:
            from attendance.services.schedule_recovery import recover_deactivation_cancelled_schedule

            schedule = recover_deactivation_cancelled_schedule(
                schedule.pk,
                reason=form.cleaned_data["reason"],
                actor_user=request.user,
                ip_address=request.META.get("REMOTE_ADDR"),
            )
        except ValidationError as exc:
            form.add_error(None, ValidationError(exc.messages))
            return self._render_preview(request, self._get_schedule(pk), form=form)
        messages.success(
            request,
            f"Schedule #{schedule.pk} was explicitly recovered as {schedule.get_status_display()}.",
        )
        return redirect("attendance:schedule-detail", pk=schedule.pk)


class HolidayListView(ModelListView):
    model = Holiday
    permission_required = "attendance.view_holiday"
    page_title = "Holidays"
    page_description = "Institution-wide and office-specific holidays."
    search_fields = ("name", "description", "office__office_name")
    columns = (
        ("Holiday", "name"), ("Coverage", "scope_label"), ("Type", "holiday_type"),
        ("Start", "start_date"), ("End", "end_date"), ("Active", "is_active"),
    )
    detail_route = "attendance:holiday-detail"
    create_route = "attendance:holiday-create"
    create_permission = "attendance.add_holiday"
    filters = (
        ("office_id", "office_id", "Office", lambda: Office.objects.order_by(
            "office_name"
        ).values_list("id", "office_name")),
        ("is_active", "is_active", "Status", (("True", "Active"), ("False", "Inactive"))),
    )
    date_filter_fields = {"start_date": "start_date", "end_date": "end_date"}

    def get_queryset(self):
        return super().get_queryset().select_related("office", "created_by")

    def get_row_actions(self, item):
        if (
            item.is_active
            and self.request.user.is_superuser
            and self.request.user.has_perm("attendance.change_holiday")
        ):
            return [{
                "url": reverse("attendance:holiday-deactivate", args=[item.pk]),
                "label": "Deactivate",
                "icon": "bi-toggle-off",
            }]
        return []


class HolidayDetailView(ModelDetailView):
    model = Holiday
    permission_required = "attendance.view_holiday"
    page_title = "Holiday Details"
    back_route = "attendance:holiday-list"
    edit_route = "attendance:holiday-update"
    detail_fields = (
        ("Name", "name"), ("Coverage", "scope_label"), ("Type", "holiday_type"),
        ("Start date", "start_date"), ("End date", "end_date"),
        ("Description", "description"), ("Active", "is_active"),
        ("Created by", "created_by"), ("Created", "created_at"),
    )

    def get_queryset(self):
        return super().get_queryset().select_related("office", "created_by")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            can_deactivate=(
                self.object.is_active
                and self.request.user.is_superuser
                and self.request.user.has_perm("attendance.change_holiday")
            ),
            action_url=reverse(
                "attendance:holiday-deactivate", args=[self.object.pk]
            ),
            action_label="Deactivate holiday",
        )
        return context


class HolidaySaveMixin:
    @schedule_atomic()
    def form_valid(self, form):
        response = super().form_valid(form)
        res = sync_holiday_schedules(self.object, actor_user=self.request.user)
        if self.object.is_active:
            evidence = AttendanceRecord.objects.filter(
                schedule__work_date__range=(self.object.start_date, self.object.end_date),
            )
            if self.object.office_id:
                evidence = evidence.filter(schedule__shift__office_id=self.object.office_id)
            if (self.request.user.has_perm("attendance.view_attendancerecord")
                    and _scope_attendance_record_queryset(self.request.user, evidence).exists()):
                messages.warning(self.request, "Existing attendance overlaps this holiday. Records were preserved for review.")
        if res.cancelled_count > 0 or res.restored_count > 0:
            messages.info(
                self.request,
                f"Schedules synchronized for holiday '{self.object.name}': "
                f"{res.cancelled_count} future schedule(s) cancelled, {res.restored_count} restored.",
            )
        return response


class HolidayCreateView(HolidaySaveMixin, ModelCreateView):
    form_receives_user = True
    model = Holiday
    form_class = HolidayForm
    permission_required = "attendance.add_holiday"
    page_title = "Add Holiday"
    back_route = "attendance:holiday-list"
    list_route = "attendance:holiday-list"


class HolidayUpdateView(HolidaySaveMixin, ModelUpdateView):
    form_receives_user = True
    model = Holiday
    form_class = HolidayForm
    permission_required = "attendance.change_holiday"
    page_title = "Edit Holiday"
    back_route = "attendance:holiday-list"
    detail_route = "attendance:holiday-detail"
    queryset = Holiday.objects.select_related("office", "created_by")

    def get_queryset(self):
        qs = super().get_queryset()
        from core.permissions import is_branch_hr_user, resolve_branch_hr_office
        if is_branch_hr_user(self.request.user):
            office = resolve_branch_hr_office(self.request.user)
            if office is None:
                return qs.none()
            # Branch HR may only edit office-specific holidays in their branch.
            return qs.filter(office=office)
        return qs


class AttendancePolicyListView(ModelListView):
    model = AttendancePolicy
    permission_required = "attendance.view_attendancepolicy"
    page_title = "Attendance Policies"
    page_description = "Review policy effective periods and verification rules."
    search_fields = ("policy_name", "office__office_name")
    columns = (
        ("Policy", "policy_name"), ("Office", "office"), ("Shift", "shift"), ("Effective from", "effective_from"),
        ("Effective until", "effective_until"), ("Liveness required", "require_liveness"),
        ("Attendance closing", "closing_rule"), ("Active", "is_active"),
    )
    detail_route = "attendance:policy-detail"
    create_route = "attendance:policy-create"
    create_permission = "attendance.add_attendancepolicy"
    filters = (
        ("office_id", "office_id", "Office", lambda: Office.objects.order_by("office_name").values_list("id", "office_name")),
        ("is_active", "is_active", "Status", (("True", "Active"), ("False", "Inactive"))),
    )
    date_filter_fields = {"start_date": "effective_from", "end_date": "effective_until"}

    def get_queryset(self):
        return super().get_queryset().select_related("office", "shift", "updated_by")

    def get_row_actions(self, item):
        if (
            item.is_active
            and self.request.user.is_superuser
            and self.request.user.has_perm("attendance.change_attendancepolicy")
        ):
            return [{
                "url": reverse("attendance:policy-deactivate", args=[item.pk]),
                "label": "Deactivate",
                "icon": "bi-toggle-off",
            }]
        return []


class AttendancePolicyDetailView(ModelDetailView):
    model = AttendancePolicy
    permission_required = "attendance.view_attendancepolicy"
    page_title = "Attendance Policy Details"
    back_route = "attendance:policy-list"
    edit_route = "attendance:policy-update"
    detail_fields = (
        ("Policy name", "policy_name"), ("Office", "office"), ("Shift", "shift"),
        ("Attendance closing", "closing_rule"),
        ("Liveness required", "require_liveness"),
        ("Maximum failed attempts", "max_failed_attempts"),
        ("Lockout (minutes)", "failed_attempt_lockout_minutes"),
        ("Effective from", "effective_from"), ("Effective until", "effective_until"),
        ("Active", "is_active"), ("Updated by", "updated_by"), ("Updated", "updated_at"),
    )

    def get_queryset(self):
        return super().get_queryset().select_related("office", "shift", "updated_by")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            can_deactivate=(
                self.object.is_active
                and self.request.user.is_superuser
                and self.request.user.has_perm("attendance.change_attendancepolicy")
            ),
            action_url=reverse(
                "attendance:policy-deactivate", args=[self.object.pk]
            ),
            action_label="Deactivate policy",
        )
        return context


class AttendancePolicySaveMixin:
    def form_valid(self, form):
        try:
            return super().form_valid(form)
        except ValidationError as exc:
            if hasattr(exc, "error_dict"):
                for field, errors in exc.error_dict.items():
                    form.add_error(field if field in form.fields else None, errors)
            else:
                form.add_error(None, exc)
            return self.form_invalid(form)


class AttendancePolicyCreateView(AttendancePolicySaveMixin, ModelCreateView):
    form_receives_user = True
    model = AttendancePolicy
    form_class = AttendancePolicyForm
    permission_required = "attendance.add_attendancepolicy"
    page_title = "Add Attendance Policy"
    back_route = "attendance:policy-list"
    list_route = "attendance:policy-list"


class AttendancePolicyUpdateView(AttendancePolicySaveMixin, ModelUpdateView):
    form_receives_user = True
    model = AttendancePolicy
    form_class = AttendancePolicyForm
    permission_required = "attendance.change_attendancepolicy"
    page_title = "Edit Attendance Policy"
    back_route = "attendance:policy-list"
    detail_route = "attendance:policy-detail"
    queryset = AttendancePolicy.objects.select_related("office", "shift", "updated_by")

    def get_queryset(self):
        qs = super().get_queryset()
        from core.permissions import is_branch_hr_user, resolve_branch_hr_office
        if is_branch_hr_user(self.request.user):
            office = resolve_branch_hr_office(self.request.user)
            if office is None:
                return qs.none()
            return qs.filter(office=office)
        return qs


class AttendanceDeviceListView(KioskAccessMixin, ModelListView):
    model = AttendanceDevice
    permission_required = "attendance.view_attendancedevice"
    page_title = "Registered Attendance Devices"
    page_description = "Device status is shown from stored records; no live connection is implied."
    search_fields = ("device_code", "device_name", "office__office_name", "location_description")
    columns = (
        ("Code", "device_code"), ("Device", "device_name"), ("Office", "office__office_name"),
        ("Type", "device_type"), ("Location", "location_description"), ("Status", "status"),
        ("Last seen", "last_seen_at"), ("Last authenticated", "last_authenticated_at"),
    )
    detail_route = "attendance:device-detail"
    create_route = "attendance:device-create"
    create_permission = "attendance.add_attendancedevice"
    filters = (
        ("office_id", "office_id", "Office", lambda: Office.objects.order_by("office_name").values_list("id", "office_name")),
        ("device_type", "device_type", "Type", AttendanceDevice.DeviceType.choices),
        ("status", "status", "Status", AttendanceDevice.Status.choices),
    )

    def get_queryset(self):
        return super().get_queryset().select_related("office")

    def get_row_actions(self, item):
        if (
            not AttendanceDeleteView.has_references(item)
            and self.request.user.is_superuser
            and self.request.user.has_perm("attendance.delete_attendancedevice")
        ):
            return [{
                "url": reverse("attendance:device-delete", args=[item.pk]),
                "label": "Delete",
                "icon": "bi-trash",
            }]
        if (
            item.status != AttendanceDevice.Status.INACTIVE
            and AttendanceDeleteView.has_references(item)
            and self.request.user.is_superuser
            and self.request.user.has_perm("attendance.change_attendancedevice")
        ):
            return [{
                "url": reverse("attendance:device-deactivate", args=[item.pk]),
                "label": "Deactivate",
                "icon": "bi-toggle-off",
            }]
        return []


class AttendanceDeviceDetailView(KioskAccessMixin, ModelDetailView):
    model = AttendanceDevice
    permission_required = "attendance.view_attendancedevice"
    page_title = "Attendance Device Details"
    back_route = "attendance:device-list"
    edit_route = "attendance:device-update"
    detail_fields = (
        ("Device code", "device_code"), ("Device name", "device_name"),
        ("Office", "office"), ("Device type", "device_type"),
        ("Location", "location_description"), ("Status", "status"),
        ("Last seen (recorded)", "last_seen_at"),
        ("Last authenticated (recorded)", "last_authenticated_at"),
        ("Created", "created_at"), ("Updated", "updated_at"),
    )

    def get_queryset(self):
        return super().get_queryset().select_related("office")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            can_delete=(
                not AttendanceDeleteView.has_references(self.object)
                and self.request.user.is_superuser
                and self.request.user.has_perm("attendance.delete_attendancedevice")
            ),
            delete_url=reverse(
                "attendance:device-delete", args=[self.object.pk]
            ),
            can_deactivate=(
                self.object.status != AttendanceDevice.Status.INACTIVE
                and AttendanceDeleteView.has_references(self.object)
                and self.request.user.is_superuser
                and self.request.user.has_perm("attendance.change_attendancedevice")
            ),
            action_url=reverse(
                "attendance:device-deactivate", args=[self.object.pk]
            ),
            action_label="Deactivate device",
        )
        return context


class AttendanceDeviceCreateView(KioskAccessMixin, ModelCreateView):
    model = AttendanceDevice
    form_class = AttendanceDeviceForm
    permission_required = "attendance.add_attendancedevice"
    page_title = "Register Attendance Device"
    back_route = "attendance:device-list"
    list_route = "attendance:device-list"


class AttendanceDeviceUpdateView(KioskAccessMixin, ModelUpdateView):
    model = AttendanceDevice
    form_class = AttendanceDeviceForm
    permission_required = "attendance.change_attendancedevice"
    page_title = "Edit Attendance Device"
    back_route = "attendance:device-list"
    detail_route = "attendance:device-detail"
    queryset = AttendanceDevice.objects.select_related("office")


class FaceTemplateListView(ModelListView):
    model = FaceTemplate
    permission_required = "attendance.view_facetemplate"
    page_title = "Face Enrollment Records"
    page_description = "Enrollment is not enabled until a trusted provider is integrated."
    search_fields = ("employee__employee_id", "employee__full_name", "provider")
    columns = (
        ("Employee", "employee"), ("Provider", "provider"),
        ("Provider reference", "provider_reference"), ("Model version", "model_version"),
        ("Enrolled", "enrolled_at"), ("Status", "status"),
        ("Revoked", "revoked_at"), ("Retention until", "retention_until"),
    )
    detail_route = "attendance:face-template-detail"
    filters = (
        ("status", "status", "Status", FaceTemplate.Status.choices),
        ("provider", "provider", "Provider", lambda: FaceTemplate.objects.order_by(
            "provider").values_list("provider", "provider").distinct()),
    )

    def get_queryset(self):
        return super().get_queryset().select_related("employee")

    def get_row_actions(self, item):
        if (
            item.status == FaceTemplate.Status.ACTIVE
            and self.request.user.is_superuser
            and self.request.user.has_perm("attendance.change_facetemplate")
        ):
            return [{
                "url": reverse("attendance:face-revoke", args=[item.pk]),
                "label": "Revoke",
                "icon": "bi-shield-x",
            }]
        return []


class FaceTemplateDetailView(ModelDetailView):
    model = FaceTemplate
    permission_required = "attendance.view_facetemplate"
    page_title = "Face Enrollment Details"
    back_route = "attendance:face-template-list"
    detail_fields = (
        ("Employee", "employee"), ("Provider", "provider"),
        ("Provider reference", "provider_reference"), ("Model version", "model_version"),
        ("Consent recorded", "consent_recorded_at"), ("Enrolled by", "enrolled_by"),
        ("Enrolled at", "enrolled_at"), ("Status", "status"),
        ("Revoked at", "revoked_at"), ("Retention until", "retention_until"),
    )

    def get_queryset(self):
        return super().get_queryset().select_related("employee", "enrolled_by")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["can_revoke"] = (
            self.object.status == FaceTemplate.Status.ACTIVE
            and self.request.user.is_superuser
            and self.request.user.has_perm("attendance.change_facetemplate")
        )
        context["revoke_url"] = reverse(
            "attendance:face-revoke", args=[self.object.pk]
        )
        return context


class FaceTemplateRevokeView(AttendanceAccessMixin, View):
    permission_required = "attendance.change_facetemplate"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            from core.permissions import is_branch_hr_user
            if not is_branch_hr_user(request.user):
                require_office_scoped_admin(request.user)
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, pk):
        template = get_object_or_404(scope_attendance_registry(request.user, FaceTemplate.objects.select_related("employee")), pk=pk)
        if template.status != FaceTemplate.Status.ACTIVE:
            messages.error(request, "Only an active enrollment can be revoked.")
            return redirect("attendance:face-template-detail", pk=template.pk)
        return render(
            request,
            "core/action_confirm.html",
            {
                "page_title": "Revoke face enrollment",
                "prompt": "Revoke the active encrypted face template for this employee:",
                "object_label": str(template),
                "warning": "The encrypted biometric data will be retained for its audit/retention lifecycle but cannot be used for matching after revocation.",
                "confirm_label": "Revoke enrollment",
                "back_url": reverse(
                    "attendance:face-template-detail", args=[template.pk]
                ),
            },
        )

    def post(self, request, pk):
        with transaction.atomic():
            template = get_object_or_404(
                scope_attendance_registry(
                    request.user, FaceTemplate.objects.select_for_update().select_related("employee")
                ),
                pk=pk,
            )
            if template.status != FaceTemplate.Status.ACTIVE:
                messages.error(request, "Only an active enrollment can be revoked.")
                return redirect("attendance:face-template-detail", pk=template.pk)
            assignment = template.employee.assignments.select_related(
                "position__office"
            ).order_by("-start_date").first()
            office = assignment.position.office if assignment else None
            previous_status = template.status
            template.status = FaceTemplate.Status.REVOKED
            template.revoked_at = timezone.now()
            log_action(
                actor_user=request.user,
                office=office,
                action=AuditLog.Action.REVOKE_FACE,
                entity_type="FaceTemplate",
                object_id=template.pk,
                before_data={"status": previous_status},
                after_data={"status": template.status, "revoked_at": template.revoked_at.isoformat()},
                reason="Face template revoked; encrypted biometric data retained.",
                ip_address=request.META.get("REMOTE_ADDR"),
            )
            template.save(update_fields=["status", "revoked_at"])
        messages.success(request, "Face enrollment record revoked.")
        return redirect("attendance:face-template-detail", pk=template.pk)


class FaceEnrollmentAccessMixin(AttendanceAccessMixin):
    def dispatch(self, request, *args, **kwargs):
        if not can_manage_groups(request.user):
            return self.handle_no_permission()
        return super().dispatch(request, *args, **kwargs)


def _enrollment_id(value, label):
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        value = int(value)
    if type(value) is not int or not 0 < value <= 2**63 - 1:
        raise ValueError(f"Select a valid {label}.")
    return value


def _enrollment_device(value, *, lock=False):
    device_id = _enrollment_id(value, "attendance device")
    devices = AttendanceDevice.objects.select_related("office")
    if lock:
        devices = devices.select_for_update()
    device = devices.filter(pk=device_id, status=AttendanceDevice.Status.ACTIVE).first()
    if device is None:
        raise ValueError("The selected attendance device does not exist or is no longer active.")
    if not device.office.is_active:
        raise ValueError("The selected attendance device is not associated with an active branch.")
    return device


def _enrollment_employees(device):
    assignments = (
        effective_primary_assignments().order_by().values("employee_id")
        .annotate(total=Count("pk"), in_branch=Count("pk", filter=Q(position__office_id=device.office_id)))
        .filter(total=1, in_branch=1)
    )
    return Employee.objects.filter(pk__in=assignments.values("employee_id"))


def _validate_enrollment_pair(device_id, employee_id, *, office_id=None, lock=False):
    device = _enrollment_device(device_id, lock=lock)
    if office_id is not None and device.office_id != office_id:
        raise ValueError("The attendance device changed branches. Start a new challenge.")
    employees = _enrollment_employees(device)
    if lock:
        employees = employees.select_for_update()
    if employees.only("pk").filter(pk=employee_id).first() is None:
        raise ValueError("The employee must have one current primary assignment in this device's branch.")
    return device


class FaceEnrollmentChallengeView(FaceEnrollmentAccessMixin, View):
    permission_required = "attendance.add_facetemplate"

    def post(self, request):
        try:
            payload = json.loads(request.body.decode("utf-8")) if request.body else {}
            if not isinstance(payload, dict):
                raise ValueError
        except (TypeError, ValueError):
            return JsonResponse({"ok": False, "error": "Malformed enrollment challenge request."}, status=400)
        try:
            employee_id = _enrollment_id(payload.get("employee_id"), "employee")
            device = _validate_enrollment_pair(payload.get("device_id"), employee_id)
        except ValueError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)

        challenge = {
            "id": uuid.uuid4().hex,
            "employee_id": employee_id,
            "device_id": device.pk,
            "office_id": device.office_id,
            "user_id": request.user.pk,
            "sequence": ["center", "left", "right"],
            "expires_at": (timezone.now() + timedelta(minutes=2)).isoformat(),
            "used": False,
            "accepted_steps": [],
        }
        request.session["face_enrollment_challenge"] = challenge
        request.session.modified = True
        return JsonResponse(
            {
                "ok": True,
                "challenge_id": challenge["id"],
                "employee_id": employee_id,
                "device_id": device.pk,
                "sequence": challenge["sequence"],
                "next_step": challenge["sequence"][0],
                "expires_in_seconds": 120,
                "message": "Capture and validate each step in order. A single face must remain visible.",
            }
        )


class FaceEnrollmentSubmitView(FaceEnrollmentAccessMixin, View):
    permission_required = "attendance.add_facetemplate"
    max_request_size = 12 * 1024 * 1024
    max_capture_size = 4 * 1024 * 1024
    max_image_width = 1920
    max_image_height = 1080

    def post(self, request):
        content_length = request.META.get("CONTENT_LENGTH")
        try:
            content_length = int(content_length) if content_length else 0
        except ValueError:
            return JsonResponse({"ok": False, "error": "The enrollment request has an invalid content length."}, status=400)
        if content_length > self.max_request_size:
            return JsonResponse({"ok": False, "error": "The enrollment request is too large. Capture lower-resolution frames and try again."}, status=413)
        if len(request.body) > self.max_request_size:
            return JsonResponse({"ok": False, "error": "The enrollment request is too large. Capture lower-resolution frames and try again."}, status=413)

        try:
            payload = json.loads(request.body.decode("utf-8")) if request.body else {}
            if not isinstance(payload, dict):
                raise ValueError
        except (TypeError, ValueError):
            return JsonResponse({"ok": False, "error": "Malformed enrollment payload."}, status=400)

        employee_id = payload.get("employee_id")
        challenge_id = payload.get("challenge_id")
        capture = payload.get("capture")

        if not employee_id or not challenge_id or not isinstance(capture, dict):
            return JsonResponse({"ok": False, "error": "The current challenge frame was missing from the request."}, status=400)

        challenge = request.session.get("face_enrollment_challenge")
        if not challenge or challenge.get("id") != challenge_id:
            return JsonResponse({"ok": False, "error": "The liveness challenge is missing or expired."}, status=400)
        challenge = dict(challenge)
        try:
            employee_id = _enrollment_id(employee_id, "employee")
            device_id = _enrollment_id(payload.get("device_id"), "attendance device")
        except ValueError as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=400)
        if challenge.get("employee_id") != employee_id:
            return JsonResponse({"ok": False, "error": "The challenge is for a different employee."}, status=400)
        if challenge.get("device_id") != device_id:
            return JsonResponse({"ok": False, "error": "The challenge is for a different attendance device."}, status=400)
        if challenge.get("user_id") != request.user.pk:
            return JsonResponse({"ok": False, "error": "The challenge belongs to a different signed-in user."}, status=400)
        if challenge.get("used"):
            return JsonResponse({"ok": False, "error": "This liveness challenge has already been used."}, status=400)

        expires_at = challenge.get("expires_at")
        if not expires_at:
            return JsonResponse({"ok": False, "error": "The challenge does not include an expiration time."}, status=400)
        try:
            expires_dt = datetime.fromisoformat(expires_at)
        except (TypeError, ValueError):
            return JsonResponse({"ok": False, "error": "The challenge expiration value is invalid."}, status=400)
        if timezone.now() > expires_dt:
            return JsonResponse({"ok": False, "error": "The liveness challenge has expired."}, status=400)

        expected_sequence = challenge.get("sequence", ["center", "left", "right"])
        accepted_steps = list(challenge.get("accepted_steps", []))
        if len(accepted_steps) >= len(expected_sequence):
            return JsonResponse({"ok": False, "error": "The challenge has already accepted all required frames."}, status=400)
        expected_step = expected_sequence[len(accepted_steps)]
        if capture.get("step") != expected_step:
            return JsonResponse({"ok": False, "error": f"The next required challenge frame is {expected_step}."}, status=400)

        if not request.user.is_authenticated:
            return JsonResponse({"ok": False, "error": "You must be signed in to enroll a face."}, status=403)
        if cv2 is None or np is None:
            return JsonResponse({"ok": False, "error": "OpenCV and NumPy are required for face enrollment."}, status=400)

        try:
            _validate_enrollment_pair(device_id, employee_id, office_id=challenge["office_id"])
            expected = expected_step
            data_url = capture.get("image")
            if not isinstance(data_url, str) or "," not in data_url:
                raise ValueError(f"The {expected} capture is not a valid image data URL.")
            header, encoded = data_url.split(",", 1)
            if header not in ("data:image/jpeg;base64", "data:image/png;base64") or not encoded:
                raise ValueError(f"The {expected} capture must be a base64 JPEG or PNG image.")
            try:
                image_bytes = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError(f"The {expected} capture contains malformed base64 image data.") from exc
            if not image_bytes or len(image_bytes) > self.max_capture_size:
                raise ValueError(f"The {expected} capture is empty or exceeds the image size limit.")
            image_array = np.frombuffer(image_bytes, dtype=np.uint8)
            frame = cv2.imdecode(image_array, cv2.IMREAD_COLOR)
            if frame is None or frame.size == 0:
                raise ValueError(f"The {expected} capture could not be decoded as an image.")
            height, width = frame.shape[:2]
            if width <= 0 or height <= 0 or width > self.max_image_width or height > self.max_image_height:
                raise ValueError(f"The {expected} image dimensions exceed the {self.max_image_width}x{self.max_image_height} limit.")

            detections = FaceEngine().detect_faces(frame)
            if not detections:
                raise ValueError(f"No face was detected in the {expected} challenge frame.")
            if len(detections) > 1:
                raise ValueError(f"Multiple faces were detected in the {expected} challenge frame; exactly one is required.")
            face = detections[0]
            x, y, w, h = face["bbox"]
            face_center_x = (x + (w / 2)) / max(frame.shape[1], 1)
            if expected == "center" and not (0.3 <= face_center_x <= 0.7):
                raise ValueError("Keep your face centered in the frame during the challenge.")

            yaw = _face_yaw_measurement(face.get("face_row"))
            center_yaw = challenge.get("center_yaw")
            if expected == "left" and (center_yaw is None or yaw - center_yaw > -0.12):
                raise ValueError("Turn your face until the nose shifts toward the left edge of the preview.")
            if expected == "right" and (center_yaw is None or yaw - center_yaw < 0.12):
                raise ValueError("Turn your face until the nose shifts toward the right edge of the preview.")

            if expected == "center":
                challenge["center_yaw"] = yaw
            accepted_steps.append(expected)
            challenge["accepted_steps"] = accepted_steps

            if expected == "right":
                embedding = build_enrollment_embedding(frame)
                with transaction.atomic():
                    device = _validate_enrollment_pair(
                        device_id, employee_id, office_id=challenge["office_id"], lock=True
                    )
                    FaceTemplate.objects.filter(employee_id=employee_id, status=FaceTemplate.Status.ACTIVE).update(
                        status=FaceTemplate.Status.REVOKED,
                        revoked_at=timezone.now(),
                    )
                    template = FaceTemplate.objects.create(
                        employee_id=employee_id,
                        provider="YuNet+SFace",
                        provider_reference="",
                        encrypted_template=encrypt_embedding(embedding),
                        model_version="YuNet/SFace-2021dec",
                        consent_recorded_at=timezone.now(),
                        enrolled_by=request.user,
                        status=FaceTemplate.Status.ACTIVE,
                    )
                    log_action(
                        actor_user=request.user,
                        office=device.office,
                        action=AuditLog.Action.ENROLL_FACE,
                        entity_type="FaceTemplate",
                        object_id=template.pk,
                        after_data={
                            "employee_id": employee_id,
                            "device_id": device.pk,
                            "device_code": device.device_code,
                            "office_id": device.office_id,
                            "provider": template.provider,
                            "model_version": template.model_version,
                        },
                        reason="Face template enrolled via liveness challenge.",
                        ip_address=request.META.get("REMOTE_ADDR"),
                    )
                challenge["used"] = True

            request.session["face_enrollment_challenge"] = challenge
            request.session.modified = True
            complete = expected == "right"
            return JsonResponse(
                {
                    "ok": True,
                    "accepted": True,
                    "complete": complete,
                    "step": expected,
                    "progress": len(accepted_steps),
                    "next_step": None if complete else expected_sequence[len(accepted_steps)],
                    "message": "Enrollment completed successfully." if complete else f"{expected.title()} challenge frame accepted.",
                    "employee_id": employee_id,
                }
            )
        except (TypeError, ValueError, RuntimeError) as exc:
            return JsonResponse({"ok": False, "accepted": False, "step": expected_step, "error": str(exc)}, status=400)


class FaceEnrollmentView(FaceEnrollmentAccessMixin, TemplateView):
    template_name = "attendance/face_enrollment.html"
    permission_required = "attendance.view_facetemplate"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        engine_status = get_face_model_status()
        context["page_title"] = "Face Enrollment"
        context["engine_status"] = engine_status
        context["provider_configured"] = bool(engine_status.get("available", False))
        context["liveness_available"] = bool(engine_status.get("available", False))
        context["enrollment_disabled_reason"] = "" if context["liveness_available"] else (
            engine_status.get("error") or "No face-recognition provider or liveness engine is configured."
        )
        context["devices"] = AttendanceDevice.objects.filter(
            status=AttendanceDevice.Status.ACTIVE
        ).select_related("office").defer("credential_hash")
        device_id = self.request.GET.get("device_id")
        if device_id:
            try:
                device = _enrollment_device(device_id)
            except ValueError as exc:
                context["device_error"] = str(exc)
            else:
                context["selected_device"] = device
                context["employees"] = _enrollment_employees(device).order_by("employee_id").prefetch_related(
                    Prefetch("face_templates", queryset=FaceTemplate.objects.defer("encrypted_template"))
                )
        return context


class FaceAttendanceKioskView(KioskAccessMixin, TemplateView):
    template_name = "attendance/face_kiosk.html"
    permission_required = "attendance.view_attendancerecord"

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not request.user.is_superuser:
            raise PermissionDenied(
                "The Face Attendance Kiosk interface is restricted to superusers."
            )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        engine_status = get_face_model_status()
        try:
            get_encryption_key()
            encryption_configured = True
            encryption_error = ""
        except RuntimeError as exc:
            encryption_configured = False
            encryption_error = str(exc)

        liveness_status = get_face_liveness_status()
        context.update(
            page_title="Face Attendance Kiosk",
            engine_status=engine_status,
            model_version="YuNet/SFace-2021dec",
            encryption_configured=encryption_configured,
            encryption_error=encryption_error,
            liveness_available=bool(liveness_status.get("available")),
            liveness_status=liveness_status,
            devices=AttendanceDevice.objects.filter(
                status=AttendanceDevice.Status.ACTIVE
            ).select_related("office"),
            server_time=timezone.localtime(timezone.now()),
        )
        return context


class FaceAttendanceVerifyView(KioskAccessMixin, View):
    attempt_attribution = None
    permission_required = (
        "attendance.add_attendanceevent",
        "attendance.add_attendancerecord",
        "attendance.change_attendancerecord",
        "attendance.add_faceverificationlog",
    )
    max_request_size = 5 * 1024 * 1024
    max_capture_size = 4 * 1024 * 1024
    max_image_width = 1920
    max_image_height = 1080
    match_threshold = 0.65
    ambiguous_margin = 0.05
    model_version = "YuNet/SFace-2021dec"

    def dispatch(self, request, *args, **kwargs):
        # The interactive kiosk path (/attendance/kiosk/verify/) is restricted to
        # superusers. The mobile path (MobileFaceAttendanceVerifyView, mobile_mode=True)
        # is intentionally excluded here so independently authenticated device/mobile
        # workflows are not affected.
        if not getattr(self, "mobile_mode", False):
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            if not request.user.is_superuser:
                return self._json_error(
                    "The Face Attendance Kiosk interface is restricted to superusers.",
                    403,
                    stage="authorization",
                )
        return super().dispatch(request, *args, **kwargs)

    @staticmethod
    def _json_error(message, status, *, stage="attendance", **extra):
        return JsonResponse(
            {
                "ok": False,
                "stage": stage,
                "message": message,
                "server_time": timezone.localtime(timezone.now()).isoformat(),
                **extra,
            },
            status=status,
        )

    def _save_verification(
        self,
        *,
        device,
        occurred_at,
        event_type,
        match_result,
        liveness_result=FaceVerificationLog.LivenessResult.NOT_CHECKED,
        liveness_score=None,
        match_score=None,
        employee=None,
        schedule=None,
        failure_reason="",
    ):
        valid_score = (
            Decimal(str(round(match_score, 6)))
            if match_score is not None and 0 <= match_score <= 1
            else None
        )
        valid_liveness_score = (
            Decimal(str(round(liveness_score, 6)))
            if liveness_score is not None and 0 <= liveness_score <= 1
            else None
        )
        log = FaceVerificationLog(
            employee=employee,
            device=device,
            schedule=schedule,
            event_type=event_type,
            match_result=match_result,
            liveness_result=liveness_result,
            liveness_score=valid_liveness_score,
            match_score=valid_score,
            failure_reason=failure_reason[:255],
            model_version=self.model_version,
            occurred_at=occurred_at,
            **(self.attempt_attribution or {}),
        )
        log.full_clean()
        log.save(force_insert=True)
        return log

    def _diagnose_no_schedule(self, employee, device, now, today):
        """Provide detailed context when no open schedule candidate matches.

        Distinguishes rejection reasons so the kiosk can show an accurate,
        user-friendly message without leaking internal details.
        """
        # Schedules published for this employee today, regardless of device office.
        schedules_today = (
            EmployeeSchedule.objects.filter(
                employee_assignment__employee=employee,
                work_date=today,
            )
            .select_related("shift__office", "cancelled_by_holiday", "employee_assignment__position__office",
                            "attendance_record__attendance_policy")
        )

        if schedules_today.exists():
            for sched in schedules_today:
                if not sched.shift.is_active:
                    return f"Shift '{sched.shift.name}' is inactive and cannot be used for attendance."
                if sched.status == EmployeeSchedule.Status.CANCELLED:
                    if sched.cancelled_by_holiday:
                        return f"Schedule for today was cancelled due to holiday '{sched.cancelled_by_holiday.name}'."
                    return "Schedule for today was cancelled."
                if sched.status != EmployeeSchedule.Status.SCHEDULED:
                    return f"Schedule for today is in '{sched.get_status_display()}' status."
                if sched.shift.office_id != device.office_id:
                    return (
                        f"Schedule for today is assigned to {sched.shift.office.office_name}, "
                        f"not this device's office ({device.office.office_name})."
                    )
                opens = sched.scheduled_start_at - timedelta(minutes=sched.effective_early_checkin_minutes)
                try:
                    policy = attendance_policy_for_schedule(sched, getattr(sched, "attendance_record", None))
                except AmbiguousAttendancePolicy as exc:
                    return str(exc)
                closes = attendance_closing_at(sched.scheduled_end_at, sched.shift.office, policy)
                tz = office_timezone(sched.shift.office)
                if now < opens:
                    local_start = timezone.localtime(sched.scheduled_start_at, timezone=tz).strftime("%H:%M")
                    local_open = timezone.localtime(opens, timezone=tz).strftime("%H:%M")
                    return f"Shift starts at {local_start}. Check-in window opens at {local_open}."
                if closes is None:
                    return "No configured attendance closing policy applies to this shift and work date."
                if now >= closes:
                    last_scan = timezone.localtime(closes, timezone=tz).strftime("%Y-%m-%d %H:%M:%S %Z")
                    return f"Attendance closed at {last_scan}."

        # No usable published schedule for today. Check whether the employee has
        # an active assignment at this device's office at all.
        active_assignment = EmployeeAssignment.objects.filter(
            employee=employee,
            position__office=device.office,
            start_date__lte=today,
        ).filter(Q(end_date__isnull=True) | Q(end_date__gte=today)).filter(
            Q(employee__contract_end_date__isnull=True) | Q(employee__contract_end_date__gte=today)
        ).first()
        if not active_assignment:
            return "No active assignment found for this employee at this office."
        if schedules_today.exists():
            return "No work schedule is published for today."
        return "No active assignment found for this employee at this office."

    def post(self, request):
        now = timezone.now()
        today = timezone.localdate(now)

        if getattr(self, "mobile_mode", False):
            location, location_error = self._parse_location(request)
            if location_error:
                return self._json_error(location_error, 400, stage="location")
            self._mobile_location = location

        if getattr(self, "mobile_mode", False):
            from employees.models import get_linked_employee
            logged_employee = get_linked_employee(request.user)
            if logged_employee is None:
                return self._json_error("An employee profile is required for mobile attendance.", 403, stage="employee")
            assignment = (
                EmployeeAssignment.objects.filter(
                    employee=logged_employee,
                    is_primary=True,
                    start_date__lte=today,
                )
                .filter(Q(end_date__isnull=True) | Q(end_date__gte=today))
                .filter(Q(employee__contract_end_date__isnull=True) | Q(employee__contract_end_date__gte=today))
                .select_related("position__office")
                .first()
            )
            if assignment is None or assignment.position is None or assignment.position.office is None:
                return self._json_error("No active organizational office assignment was found.", 409, stage="employee")
            self.attempt_attribution = {
                "actor_account": request.user,
                "attempted_employee": logged_employee,
                "attempt_office_id": assignment.position.office_id,
                "attempt_department_id": assignment.position.department_id,
            }
            device = None
            attendance_scope = SimpleNamespace(
                office=assignment.position.office,
                office_id=assignment.position.office_id,
            )

        try:
            content_length = int(request.META.get("CONTENT_LENGTH") or 0)
        except (TypeError, ValueError):
            return self._json_error("The request has an invalid content length.", 400, stage="image")
        if content_length > self.max_request_size:
            return self._json_error("The captured image is too large.", 413, stage="image")

        if not getattr(self, "mobile_mode", False):
            try:
                device_id = int(request.POST.get("device_id", ""))
            except (TypeError, ValueError):
                return self._json_error("Select an active attendance device.", 400, stage="device")
            device = AttendanceDevice.objects.filter(pk=device_id).select_related("office").first()
            if device is None:
                return self._json_error("The selected attendance device does not exist.", 404, stage="device")
            attendance_scope = device

        uploaded_image = request.FILES.get("image")
        if uploaded_image is None:
            return self._json_error("Capture an image before submitting attendance.", 400, stage="image")
        if uploaded_image.content_type not in ("image/jpeg", "image/png"):
            return self._json_error("Capture a JPEG or PNG image.", 400, stage="image")
        if uploaded_image.size <= 0 or uploaded_image.size > self.max_capture_size:
            return self._json_error("The captured image is empty or exceeds the size limit.", 413, stage="image")

        image_bytes = uploaded_image.read(self.max_capture_size + 1)
        if not image_bytes or len(image_bytes) > self.max_capture_size:
            return self._json_error("The captured image is empty or exceeds the size limit.", 413, stage="image")
        try:
            frame = cv2.imdecode(
                np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR
            )
        except cv2.error:
            return self._json_error(
                "The uploaded file could not be decoded as a supported image.",
                400,
                stage="image",
            )
        if frame is None or frame.size == 0:
            return self._json_error("The uploaded file could not be decoded as an image.", 400, stage="image")
        height, width = frame.shape[:2]
        if width <= 0 or height <= 0 or width > self.max_image_width or height > self.max_image_height:
            return self._json_error(
                f"Image dimensions must not exceed {self.max_image_width}x{self.max_image_height}.",
                400,
                stage="image",
            )

        if device is not None and device.status != AttendanceDevice.Status.ACTIVE:
            self._save_verification(
                device=device,
                occurred_at=now,
                event_type=FaceVerificationLog.EventType.OTHER,
                match_result=FaceVerificationLog.MatchResult.ERROR,
                failure_reason="The selected attendance device is inactive.",
            )
            return self._json_error("This attendance device is inactive.", 409, stage="device")

        templates = FaceTemplate.objects.filter(
            status=FaceTemplate.Status.ACTIVE,
            encrypted_template__isnull=False,
        ).select_related("employee")
        try:
            result = verify_attendance_frame(
                frame,
                templates=templates,
                threshold=self.match_threshold,
                top_two_margin=self.ambiguous_margin,
                # PAD is mandatory for every face-based attendance attempt. The effective
                # policy governs scheduling rules; it must never allow a face match to
                # substitute for a passed liveness check.
                require_liveness=True,
            )
        except (FaceEngineError, ValueError, RuntimeError, cv2.error) as exc:
            self._save_verification(
                device=device,
                occurred_at=now,
                event_type=FaceVerificationLog.EventType.OTHER,
                match_result=FaceVerificationLog.MatchResult.ERROR,
                failure_reason=str(exc),
            )
            return self._json_error(
                "Face recognition could not safely complete. No attendance was recorded.",
                503,
                stage="engine",
                detail=str(exc),
            )

        match_result = result.get("match_result", FaceVerificationLog.MatchResult.ERROR)
        score = result.get("match_score")
        if match_result != FaceVerificationLog.MatchResult.MATCHED:
            known_results = {
                FaceVerificationLog.MatchResult.NOT_MATCHED,
                FaceVerificationLog.MatchResult.AMBIGUOUS,
                FaceVerificationLog.MatchResult.ERROR,
            }
            if match_result not in known_results:
                match_result = FaceVerificationLog.MatchResult.ERROR
            self._save_verification(
                device=device,
                occurred_at=now,
                event_type=FaceVerificationLog.EventType.OTHER,
                match_result=match_result,
                liveness_result=result.get("liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED),
                liveness_score=result.get("liveness_score"),
                match_score=score,
                failure_reason=result.get("failure_reason", "Face was not recognized."),
            )
            message = (
                "The face match is ambiguous. Move closer and try again."
                if match_result == FaceVerificationLog.MatchResult.AMBIGUOUS
                else "No enrolled employee matched this face."
                if match_result == FaceVerificationLog.MatchResult.NOT_MATCHED
                else "Face verification failed. No attendance was recorded."
            )
            failure_reason = result.get("failure_reason", "")
            if "No face was detected" in failure_reason:
                message = "No face was detected. Position one face in the camera and try again."
            elif "Multiple faces were detected" in failure_reason:
                message = "More than one face was detected. Make sure only one person is in the frame."
            return self._json_error(message, 422, stage="verification", match_result=match_result)

        employee = Employee.objects.filter(pk=result.get("employee_id")).first()
        if employee is None:
            self._save_verification(
                device=device,
                occurred_at=now,
                event_type=FaceVerificationLog.EventType.OTHER,
                match_result=FaceVerificationLog.MatchResult.ERROR,
                match_score=score,
                liveness_result=result.get("liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED),
                liveness_score=result.get("liveness_score"),
                failure_reason="The matched employee record is unavailable.",
            )
            return self._json_error(
                "The matched employee record is unavailable. No attendance was recorded.",
                409,
                stage="employee",
            )
        if getattr(self, "mobile_mode", False):
            from employees.models import get_linked_employee
            if employee.pk != logged_employee.pk or get_linked_employee(request.user) != logged_employee:
                self._save_verification(
                    device=device,
                    occurred_at=now,
                    event_type=FaceVerificationLog.EventType.OTHER,
                    match_result=FaceVerificationLog.MatchResult.MATCHED,
                    liveness_result=result.get("liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED),
                    liveness_score=result.get("liveness_score"),
                    match_score=score,
                    employee=employee,
                    failure_reason="Matched employee does not match the logged-in employee.",
                )
                return self._json_error(
                    "The matched face does not belong to the logged-in employee.",
                    409,
                    stage="employee",
                )

        if employee.employment_status != Employee.EmploymentStatus.ACTIVE:
            self._save_verification(
                device=device,
                occurred_at=now,
                event_type=FaceVerificationLog.EventType.OTHER,
                match_result=FaceVerificationLog.MatchResult.MATCHED,
                liveness_result=result.get("liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED),
                liveness_score=result.get("liveness_score"),
                match_score=score,
                employee=employee,
                failure_reason="The matched employee is inactive.",
            )
            return self._json_error(
                "This employee is inactive and cannot record attendance.",
                409,
                stage="employee",
            )

        today = timezone.localdate(now, timezone=office_timezone(attendance_scope.office))

        if getattr(self, "mobile_mode", False):
            liveness_result = result.get("liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED)
            if liveness_result != FaceVerificationLog.LivenessResult.PASSED:
                self._save_verification(
                    device=device,
                    occurred_at=now,
                    event_type=FaceVerificationLog.EventType.OTHER,
                    match_result=FaceVerificationLog.MatchResult.MATCHED,
                    liveness_result=liveness_result,
                    liveness_score=result.get("liveness_score"),
                    match_score=score,
                    employee=employee,
                    failure_reason=result.get("liveness_failure_reason", "Liveness check did not pass."),
                )
                return self._json_error(
                    "Liveness check failed. No attendance was recorded.",
                    422,
                    stage="verification",
                )
            location = getattr(self, "_mobile_location", None)
            accuracy = location.get("accuracy")
            self._mobile_location_status = AttendanceEvent.LocationStatus.DYNAMIC
            self._mobile_location_distance = None
            self._mobile_location_reason = (
                "Dynamic field location recorded; GPS accuracy exceeds 100 metres."
                if accuracy is not None and accuracy > 100
                else "Dynamic field location recorded."
            )

        try:
            open_sessions, completed_schedules = schedule_candidates(employee, attendance_scope, now)
        except EventRejected as exc:
            log = self._save_verification(
                device=device,
                occurred_at=now,
                event_type=FaceVerificationLog.EventType.OTHER,
                match_result=FaceVerificationLog.MatchResult.MATCHED,
                liveness_result=result.get("liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED),
                liveness_score=result.get("liveness_score"),
                match_score=score,
                employee=employee,
                failure_reason=exc.message,
            )
            return self._json_error(exc.message, exc.status, stage=exc.stage, verification_id=log.pk)
        if not open_sessions:
            if completed_schedules:
                duplicate_log = self._save_verification(
                    device=device,
                    occurred_at=now,
                    event_type=FaceVerificationLog.EventType.CHECK_OUT,
                    match_result=FaceVerificationLog.MatchResult.MATCHED,
                    liveness_result=result.get("liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED),
                    liveness_score=result.get("liveness_score"),
                    match_score=score,
                    employee=employee,
                    schedule=completed_schedules[0][0],
                    failure_reason="All four attendance events are already recorded.",
                )
                return self._json_error(
                    "All four attendance events are already recorded for this schedule. The work session is finished.",
                    409,
                    stage="duplicate",
                    verification_id=duplicate_log.pk,
                    next_action=None,
                    next_action_label="Session complete",
                )
            # Check if today is a holiday for this device's office
            active_holidays = holidays_on(attendance_scope.office, today)
            if active_holidays.exists():
                holiday = active_holidays.first()
                failure_reason = f"Today is a holiday ({holiday.name}). Routine attendance is not required."
                self._save_verification(
                    device=device,
                    occurred_at=now,
                    event_type=FaceVerificationLog.EventType.OTHER,
                    match_result=FaceVerificationLog.MatchResult.MATCHED,
                    liveness_result=result.get("liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED),
                    liveness_score=result.get("liveness_score"),
                    match_score=score,
                    employee=employee,
                    failure_reason=failure_reason,
                )
                return self._json_error(
                    HOLIDAY_MESSAGE,
                    409,
                    stage="holiday",
                    holiday=holiday.name,
                )

            diagnosis = self._diagnose_no_schedule(employee, attendance_scope, now, today)
            failure_reason = (
                f"No valid published schedule is available for this employee, device, and server time. {diagnosis}"
                if diagnosis
                else "No valid published schedule is available for this employee, device, and server time."
            )
            self._save_verification(
                device=device,
                occurred_at=now,
                event_type=FaceVerificationLog.EventType.OTHER,
                match_result=FaceVerificationLog.MatchResult.MATCHED,
                liveness_result=result.get("liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED),
                liveness_score=result.get("liveness_score"),
                match_score=score,
                employee=employee,
                failure_reason=failure_reason,
            )
            message = (
                f"No valid schedule is available for this employee at this device and server time. {diagnosis} "
                "Attendance is only accepted against a published schedule."
                if diagnosis
                else "No valid schedule is available for this employee at this device and server time. "
                "Attendance is only accepted against a published schedule."
            )
            return self._json_error(
                message,
                409,
                stage="schedule",
                diagnosis=diagnosis,
            )
        if len(open_sessions) > 1:
            self._save_verification(
                device=device,
                occurred_at=now,
                event_type=FaceVerificationLog.EventType.OTHER,
                match_result=FaceVerificationLog.MatchResult.MATCHED,
                liveness_result=result.get("liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED),
                liveness_score=result.get("liveness_score"),
                match_score=score,
                employee=employee,
                failure_reason="More than one valid schedule matched; manual schedule review is required.",
            )
            return self._json_error(
                "More than one valid schedule matches this employee and device. Ask an administrator to review the schedule.",
                409,
                stage="schedule",
            )

        schedule, record = open_sessions[0]
        log_type = next_event_type(record) if record is not None else CHECK_IN
        log_type = log_type if log_type in FaceVerificationLog.EventType.values else FaceVerificationLog.EventType.OTHER

        def reject(rejection, *, locked_record=None):
            reject_log = self._save_verification(
                device=device,
                occurred_at=now,
                event_type=log_type,
                match_result=FaceVerificationLog.MatchResult.MATCHED,
                liveness_result=result.get("liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED),
                liveness_score=result.get("liveness_score"),
                match_score=score,
                employee=employee,
                schedule=schedule,
                failure_reason=rejection.message,
            )
            state = session_state(locked_record or record) if (locked_record or record) is not None else None
            return self._json_error(
                rejection.message,
                rejection.status,
                stage=rejection.stage,
                verification_id=reject_log.pk,
                next_action=state.next_type if state else CHECK_IN,
                next_action_label=state.next_label if state else LABELS[CHECK_IN],
            )

        try:
            # Pre-flight check so policy/window rejections never wait on a lock.
            policy = attendance_policy_for_schedule(schedule, record)
            requested_action = request.POST.get("attendance_action")
            preflight_event = decide_next_event(schedule, record, now, policy, requested_action=requested_action)
            log_type = preflight_event
        except AmbiguousAttendancePolicy as exc:
            return reject(EventRejected("policy", str(exc)))
        except EventRejected as rejection:
            return reject(rejection)

        # PAD is mandatory for every face-based attendance attempt. A face match
        # alone never authorizes an attendance event; the liveness result decides.
        live_result = result.get(
            "liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED
        )
        if live_result not in (
            FaceVerificationLog.LivenessResult.PASSED,
            FaceVerificationLog.LivenessResult.FAILED,
            FaceVerificationLog.LivenessResult.INCONCLUSIVE,
            FaceVerificationLog.LivenessResult.NOT_CHECKED,
        ):
            live_result = FaceVerificationLog.LivenessResult.INCONCLUSIVE

        if live_result != FaceVerificationLog.LivenessResult.PASSED:
            live_score = result.get("liveness_score")
            live_reason = result.get("liveness_failure_reason") or {
                FaceVerificationLog.LivenessResult.FAILED: (
                    "PAD did not pass; no attendance event was recorded."
                ),
                FaceVerificationLog.LivenessResult.INCONCLUSIVE: (
                    "Liveness is unavailable or inconclusive. No attendance was recorded."
                ),
                FaceVerificationLog.LivenessResult.NOT_CHECKED: (
                    "Liveness was not checked; face attendance requires a passed liveness check. "
                    "No attendance event was recorded."
                ),
            }.get(
                live_result,
                "Liveness verification did not pass; no attendance event was recorded.",
            )
            self._save_verification(
                device=device,
                occurred_at=now,
                event_type=log_type,
                match_result=FaceVerificationLog.MatchResult.MATCHED,
                liveness_result=live_result,
                liveness_score=live_score,
                match_score=score,
                employee=employee,
                schedule=schedule,
                failure_reason=live_reason,
            )
            if live_result == FaceVerificationLog.LivenessResult.FAILED:
                message = "The face anti-spoofing check did not pass. No attendance was recorded."
            elif live_result == FaceVerificationLog.LivenessResult.NOT_CHECKED:
                message = (
                    "Liveness was not checked. Face attendance requires a passed liveness check. "
                    "No attendance was recorded."
                )
            else:
                message = "Face liveness is unavailable or inconclusive. No attendance was recorded."
            return self._json_error(
                message,
                409,
                stage="liveness",
                liveness_result=live_result,
                liveness_score=live_score,
            )

        rejection = None
        persistence_stage = "persistence_start"
        verification_log_id = None
        schedule_id = schedule.pk
        incident_id = uuid.uuid4()
        existing_record_id = record.pk if record is not None else None
        expected_event_type = ""
        try:
            with schedule_atomic():
                lock_sqlite_schedule_writer()
                lock_holiday_calendar()
                employee_lock = {"no_key": True} if connection.vendor == "postgresql" else {}
                Employee.objects.select_for_update(**employee_lock).get(pk=employee.pk)
                locked_schedule = EmployeeSchedule.objects.select_for_update().get(pk=schedule.pk)
                record = AttendanceRecord.objects.select_for_update().filter(schedule=locked_schedule).first()
                try:
                    if locked_schedule.is_holiday:
                        raise EventRejected("holiday", HOLIDAY_MESSAGE)
                    # Authoritative decision under the lock: a concurrent request may have
                    # stored an event after the pre-flight check above.
                    if not EmployeeSchedule.objects.filter(
                        schedule_attendance_eligibility(),
                        pk=locked_schedule.pk,
                        status=EmployeeSchedule.Status.SCHEDULED,
                        employee_assignment__employee=employee,
                        shift__office_id=attendance_scope.office_id,
                    ).exists():
                        raise EventRejected("schedule", "This schedule is no longer eligible for attendance at this office.")
                    # Final Check Out can mark a session incomplete. Recognize the
                    # exact punch before the generic finalized-session rejection.
                    if record and record.events.filter(event_type=preflight_event).exists():
                        raise EventRejected("duplicate", f"{LABELS[preflight_event]} is already recorded.")
                    policy = attendance_policy_for_schedule(locked_schedule, record)
                    event_type = decide_next_event(
                        locked_schedule, record, now, policy, requested_action=requested_action,
                    )
                    closes = attendance_closing_at(locked_schedule.scheduled_end_at, locked_schedule.shift.office, policy)
                    if timezone.now() >= closes:
                        raise EventRejected("schedule", "The operational window for this schedule has ended.")
                    if event_type != preflight_event:
                        raise EventRejected("schedule", "Attendance changed during verification. Scan again.")
                    expected_event_type = event_type
                except AmbiguousAttendancePolicy as exc:
                    rejection = EventRejected("policy", str(exc))
                except EventRejected as exc:
                    rejection = exc
                else:
                    persistence_stage = "verification_log_creation"
                    log = self._save_verification(
                        device=device,
                        occurred_at=now,
                        event_type=event_type,
                        match_result=FaceVerificationLog.MatchResult.MATCHED,
                        liveness_result=FaceVerificationLog.LivenessResult(
                            result.get("liveness_result", "not_checked")
                        ),
                    liveness_score=result.get("liveness_score"),
                        match_score=score,
                        employee=employee,
                        schedule=locked_schedule,
                    )
                    verification_log_id = log.pk
                    if record is None:
                        persistence_stage = "attendance_record_creation"
                        record = AttendanceRecord(schedule=locked_schedule)
                        record.full_clean(exclude=["schedule"])
                        record.save()
                    persistence_stage = "attendance_event_construction"
                    event = AttendanceEvent(
                        attendance_record=record,
                        verification_log=log,
                        event_type=event_type,
                        occurred_at=now,
                        source=AttendanceEvent.Source.FACE_RECOGNITION,
                        created_by_user=request.user,
                        latitude=(
                            self._mobile_location["latitude"]
                            if getattr(self, "mobile_mode", False) and getattr(self, "_mobile_location", None)
                            else None
                        ),
                        longitude=(
                            self._mobile_location["longitude"]
                            if getattr(self, "mobile_mode", False) and getattr(self, "_mobile_location", None)
                            else None
                        ),
                        location_accuracy_meters=(
                            Decimal(str(self._mobile_location["accuracy"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                            if getattr(self, "mobile_mode", False) and getattr(self, "_mobile_location", None) and self._mobile_location.get("accuracy") is not None
                            else None
                        ),
                        location_source=(
                            self._mobile_location.get("source", "mobile")
                            if getattr(self, "mobile_mode", False) and getattr(self, "_mobile_location", None)
                            else ""
                        ),
                        location_status=(
                            getattr(self, "_mobile_location_status", "")
                            if getattr(self, "mobile_mode", False)
                            else ""
                        ),
                        location_distance_meters=(
                            Decimal(str(self._mobile_location_distance))
                            if getattr(self, "mobile_mode", False) and getattr(self, "_mobile_location_distance", None) is not None
                            else None
                        ),
                        location_received_at=(
                            timezone.now() if getattr(self, "mobile_mode", False) else None
                        ),
                        location_validation_reason=(
                            getattr(self, "_mobile_location_reason", "") or ""
                            if getattr(self, "mobile_mode", False)
                            else ""
                        ),
                    )  # closes event = AttendanceEvent
                    liveness_result_for_event = result.get(
                        "liveness_result", FaceVerificationLog.LivenessResult.NOT_CHECKED
                    )
                    # Always treat missing/invalid liveness as unverified.
                    # The view always requires PAD for face attendance (require_liveness=True
                    # is passed to verify_attendance_frame), so if we reach this point with
                    # a non-PASSED result, it means PAD either failed, was inconclusive,
                    # or was somehow not properly executed.
                    live_reason_map = {
                        FaceVerificationLog.LivenessResult.PASSED: (
                            "Face matched by the kiosk and liveness (PAD) verification passed; "
                            "attendance event recorded."
                        ),
                        FaceVerificationLog.LivenessResult.FAILED: (
                            "The face anti-spoofing check did not pass. No attendance was recorded."
                        ),
                        FaceVerificationLog.LivenessResult.INCONCLUSIVE: (
                            "Liveness is unavailable or inconclusive. No attendance was recorded."
                        ),
                        FaceVerificationLog.LivenessResult.NOT_CHECKED: (
                            "Liveness was not checked. Face attendance requires a passed liveness check. "
                            "No attendance event was recorded."
                        ),
                    }
                    live_result_key = live_reason_map.get(
                        liveness_result_for_event,
                        "Liveness verification did not pass; no attendance event was recorded.",
                    )
                    reason = live_result_key
                    persistence_stage = "attendance_event_validation"
                    event.full_clean()
                    persistence_stage = "attendance_event_save"
                    event.save(force_insert=True)
                    persistence_stage = "workflow_application"
                    apply_event_to_record(record, locked_schedule, event_type, now, policy)
                    persistence_stage = "record_recalculation"
                    recalculate_record(record, locked_schedule)
                    persistence_stage = "record_validation"
                    record.full_clean()
                    persistence_stage = "record_save"
                    record.save()
                    persistence_stage = "transaction_completion"
                    actor = request.user
                    log_action(
                        actor_user=actor,
                        office=locked_schedule.shift.office,
                        action=AuditLog.Action.CREATE,
                        entity_type="AttendanceEvent",
                        object_id=event.pk,
                        after_data={
                            "event_type": event_type,
                            "occurred_at": event.occurred_at.isoformat(),
                            "employee_id": employee.employee_id,
                            "schedule_id": locked_schedule.pk,
                            "record_id": record.pk,
                            "source": event.source,
                        },
                        reason=f"{LABELS[event_type]} recorded via {'mobile' if getattr(self, 'mobile_mode', False) else 'kiosk'}.",
                        ip_address=request.META.get("REMOTE_ADDR"),
                    )
        except (DatabaseError, ValidationError, InvalidOperation) as exc:
            logger.exception(
                "Attendance persistence failure incident %s at stage %s for employee %s schedule %s verification_log %s channel %s",
                incident_id,
                persistence_stage,
                employee.pk,
                schedule_id,
                verification_log_id,
                "mobile" if getattr(self, "mobile_mode", False) else "kiosk",
            )
            try:
                existing_record = (
                    AttendanceRecord.objects.filter(pk=existing_record_id).first()
                    if existing_record_id is not None
                    else None
                )
                _persist_attendance_failure(
                    incident_id=incident_id,
                    employee=employee,
                    schedule=EmployeeSchedule.objects.filter(pk=schedule_id).first(),
                    record=existing_record,
                    event_type=expected_event_type,
                    channel="mobile" if getattr(self, "mobile_mode", False) else "kiosk",
                    stage=persistence_stage,
                    exc=exc,
                )
            except (DatabaseError, ValidationError, InvalidOperation) as diagnostic_error:
                logger.exception(
                    "Could not persist attendance failure incident %s: %s",
                    incident_id,
                    _sanitized_persistence_summary(diagnostic_error),
                )
            return self._json_error(
                "Attendance could not be saved consistently. No attendance event was recorded.",
                500,
                stage="attendance",
            )
        if rejection is not None:
            return reject(rejection, locked_record=record)

        # Warn if Break Out is recorded after the scheduled break end time.
        break_warning = ""
        if event_type == BREAK_OUT and locked_schedule.scheduled_break_end_at is not None and now >= locked_schedule.scheduled_break_end_at:
            break_warning = " (Break time is over)"

        state = session_state(record)
        facts = attendance_facts(record)
        missing_warning = (
            " Missing required events: " + ", ".join(facts.missing) + "."
            if record.is_incomplete and facts.missing else ""
        )
        return JsonResponse(
            {
                "ok": True,
                "stage": "attendance",
                "message": f"{LABELS[event_type]} recorded successfully.{break_warning}{missing_warning}"
                + ("" if state.next_type is None else f" Next action: {state.next_label}."),
                "action": event_type,
                "action_label": LABELS[event_type],
                "next_action": state.next_type,
                "next_action_label": state.next_label,
                "session_complete": state.complete,
                "last_event_at": timezone.localtime(now).isoformat(),
                "employee_id": employee.employee_id,
                "employee_name": employee.full_name,
                "attendance_status": record.completeness_label,
                "check_in": (
                    timezone.localtime(record.first_check_in_at).isoformat() if record.first_check_in_at else None
                ),
                "check_out": (
                    timezone.localtime(record.last_check_out_at).isoformat() if record.last_check_out_at else None
                ),
                "total_work_minutes": facts.final_minutes,
                "server_time": timezone.localtime(now).isoformat(),
                "verification_id": log.pk,
            },
        )


def _verification_office_scope(offices):
    kiosk_employee_assignment = EmployeeAssignment.objects.filter(
        employee_id=OuterRef("employee_id"),
        position__office_id=OuterRef("device__office_id"),
        is_primary=True,
        start_date__lte=OuterRef("occurred_at__date"),
    ).filter(Q(end_date__isnull=True) | Q(end_date__gte=OuterRef("occurred_at__date")))
    return (
        Q(attempted_employee__isnull=False, attempt_office__in=offices)
        | Q(
            attempted_employee__isnull=True,
            schedule__employee_assignment__position__office__in=offices,
            schedule__shift__office__in=offices,
        )
        | (
            Q(attempted_employee__isnull=True, schedule__isnull=True, device__office__in=offices)
            & (Q(employee__isnull=True) | Q(Exists(kiosk_employee_assignment)))
        )
    )


def _verification_department_scope(department_id):
    return (
        Q(attempted_employee__isnull=False, attempt_department_id=department_id)
        | Q(attempted_employee__isnull=True, schedule__employee_assignment__position__department_id=department_id)
    )


def _scope_verification_history(user, queryset):
    from core.permissions import (
        is_branch_hr_user, is_director_user, is_employee_group_user,
        is_executive_institution_user, is_it_admin_user, is_xefe_user,
        resolve_branch_hr_office, resolve_director_office, resolve_employee_assignment,
        resolve_executive_institution_scope, resolve_xefe_assignment,
    )

    if user.is_superuser or is_it_admin_user(user):
        return queryset
    if is_executive_institution_user(user):
        scope, _error = resolve_executive_institution_scope(user)
        return (
            queryset.filter(_verification_office_scope(scope["offices_qs"]))
            if scope else queryset.none()
        )
    if is_employee_group_user(user):
        assignment = resolve_employee_assignment(user)
        if assignment is None:
            return queryset.none()
        employee = assignment.employee
        office = assignment.position.office
        return queryset.filter(
            Q(attempted_employee=employee, attempt_office=office)
            | Q(
                attempted_employee__isnull=True,
                employee=employee,
                schedule__employee_assignment__employee=employee,
                schedule__employee_assignment__position__office=office,
                schedule__shift__office=office,
            )
        )
    if is_xefe_user(user):
        assignment = resolve_xefe_assignment(user)
        if assignment is None:
            return queryset.none()
        return queryset.filter(
            _verification_office_scope([assignment.position.office]),
            _verification_department_scope(assignment.position.department_id),
        )
    if is_director_user(user):
        office = resolve_director_office(user)
    elif is_branch_hr_user(user):
        office = resolve_branch_hr_office(user)
    else:
        return queryset.none()
    return queryset.filter(_verification_office_scope([office])) if office else queryset.none()


class VerificationScopeMixin:
    def scope_verifications(self, queryset):
        return _scope_verification_history(self.request.user, queryset.select_related(
            "attempted_employee", "actor_account", "employee", "device", "schedule",
        ))


class FaceVerificationListView(VerificationScopeMixin, ModelListView):
    def get_authorized_queryset(self):
        return self.scope_verifications(super().get_authorized_queryset())

    model = FaceVerificationLog
    permission_required = "attendance.view_faceverificationlog"
    page_title = "Face Verification History"
    page_description = "Read-only verification outcomes; failures do not create attendance."
    search_fields = ("attempted_employee__employee_id", "device__device_code", "failure_reason")

    columns = (
        ("Employee (signed-in account)", "attempted_employee"),
        ("Other verification subject", "legacy_verification_subject"), ("Device", "device"),
        ("Event", "event_type"), ("Match", "match_result"),
        ("Liveness", "liveness_result"), ("Liveness score", "liveness_score"), ("Match score", "match_score"),
        ("Failure reason", "failure_reason"), ("Occurred", "occurred_at"),
    )
    detail_route = "attendance:verification-detail"
    filters = (
        ("event_type", "event_type", "Event", FaceVerificationLog.EventType.choices),
        ("match_result", "match_result", "Match result", FaceVerificationLog.MatchResult.choices),
        ("liveness_result", "liveness_result", "Liveness", FaceVerificationLog.LivenessResult.choices),
        ("device_id", "device_id", "Device", lambda: AttendanceDevice.objects.order_by(
            "device_name").values_list("id", "device_name")),
    )
    date_filter_fields = {"start_date": "occurred_at", "end_date": "occurred_at"}

    def get_search_query(self, query):
        return super().get_search_query(query) | Q(
            attempted_employee__isnull=True, employee__employee_id__icontains=query,
        )


class FaceVerificationDetailView(VerificationScopeMixin, ModelDetailView):
    def get_queryset(self):
        return self.scope_verifications(super().get_queryset())

    model = FaceVerificationLog
    permission_required = "attendance.view_faceverificationlog"
    page_title = "Face Verification Details"
    back_route = "attendance:verification-list"
    detail_fields = (
        ("Employee (signed-in account)", "attempted_employee"),
        ("Signed-in account", "actor_account"),
        ("Biometrically matched employee", "biometric_identity"),
        ("Device", "device"), ("Schedule", "schedule"),
        ("Event type", "event_type"), ("Match result", "match_result"),
        ("Liveness result", "liveness_result"), ("Liveness score", "liveness_score"), ("Match score", "match_score"),
        ("Failure reason", "failure_reason"), ("Model version", "model_version"),
        ("Occurred", "occurred_at"),
    )

    def get_context_data(self, **kwargs):
        from core.permissions import is_it_admin_user

        context = super().get_context_data(**kwargs)
        log = self.object
        user = self.request.user
        if (
            log.attempted_employee_id and log.employee_id
            and log.attempted_employee_id != log.employee_id
            and not (user.is_superuser or is_it_admin_user(user))
        ):
            context["details"] = [
                (label, "Different employee" if field == "biometric_identity" else value)
                for (label, value), (_, field) in zip(context["details"], self.detail_fields)
            ]
        return context


class AttendanceRecordListView(ModelListView):
    model = AttendanceRecord
    permission_required = "attendance.view_attendancerecord"
    page_title = "Attendance History"
    page_description = "Attendance summaries are read-only and based on recorded schedules and events."
    search_fields = (
        "schedule__employee_assignment__employee__employee_id",
        "schedule__employee_assignment__employee__full_name",
        "schedule__shift__office__office_name",
    )
    columns = (
        ("Employee", "schedule__employee_assignment__employee"),
        ("Office", "schedule__shift__office"), ("Department", "schedule__employee_assignment__position__department"),
        ("Position", "schedule__employee_assignment__position"), ("Work date", "schedule__work_date"),
        ("Scheduled start", "schedule__scheduled_start_at"), ("Scheduled end", "schedule__scheduled_end_at"),
        ("Check-in", "first_check_in_at"), ("Check-out", "last_check_out_at"),
        ("Late Duration", "late_duration_label"), ("Status", "completeness_label"),
        ("Missing events / evidence", "missing_event_details"), ("Work duration", "work_duration_label"),
    )
    detail_route = "attendance:record-detail"
    filters = (
        ("office_id", "schedule__shift__office_id", "Office", lambda: Office.objects.order_by("office_name").values_list("id", "office_name")),
        ("department_id", "schedule__employee_assignment__position__department_id", "Department", lambda: Department.objects.order_by("department_name").values_list("id", "department_name")),
        ("employee_id", "schedule__employee_assignment__employee_id", "Employee", lambda: Employee.objects.order_by("employee_id").values_list("id", "employee_id")),
    )
    date_filter_fields = {"start_date": "schedule__work_date", "end_date": "schedule__work_date"}

    def get_authorized_queryset(self):
        queryset = AttendanceRecord.objects.select_related(
            "schedule__employee_assignment__employee",
            "schedule__employee_assignment__position__office",
            "schedule__employee_assignment__position__department",
            "schedule__shift__office",
        )
        return _scope_attendance_record_queryset(self.request.user, queryset).annotate(
            calendar_holiday=holiday_exists("schedule__"),
        )

    def get_queryset(self):
        queryset = super().get_queryset()
        # Custom status filter: "Present" means first_check_in_at IS NOT NULL
        status_value = self.request.GET.get("status", "")
        if status_value == AttendanceRecord.Status.PRESENT:
            queryset = queryset.filter(first_check_in_at__isnull=False).exclude(status=AttendanceRecord.Status.ON_LEAVE)
        elif status_value == AttendanceRecord.BUSINESS_TRIP:
            queryset = queryset.filter(business_trip_request__isnull=False)
        elif status_value:
            queryset = queryset.filter(attendance_indicator_filter(status_value)) if status_value in dict(AttendanceRecord.REPORT_STATUS_CHOICES) else queryset.none()
        incomplete = self.request.GET.get("incomplete")
        if incomplete == "True":
            queryset = queryset.filter(status=AttendanceRecord.Status.INCOMPLETE)
        elif incomplete == "False":
            queryset = queryset.exclude(status=AttendanceRecord.Status.INCOMPLETE)
        return queryset


    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from core.permissions import parse_record_id

        params = self.request.GET
        filters = {key: params.get(key) for key in ("status", "incomplete")}
        for field in ("employee", "office", "department"):
            if params.get(field + "_id"):
                filters[field] = parse_record_id(params[field + "_id"]) or -1
        for field in ("start_date", "end_date"):
            if params.get(field):
                try:
                    filters[field] = parse_date(params[field])
                except ValueError:
                    pass
        if isinstance(self, TodayAttendanceListView) and "start_date" not in params and "end_date" not in params:
            filters.update(start_date=timezone.localdate(), end_date=timezone.localdate())
        holidays = _holiday_schedules(self.request.user, filters)
        if query := params.get("q", "").strip():
            holidays = holidays.filter(
                Q(employee_assignment__employee__employee_id__icontains=query)
                | Q(employee_assignment__employee__full_name__icontains=query)
                | Q(shift__office__office_name__icontains=query)
            )
        context["holiday_page"] = Paginator(holidays, 25).get_page(params.get("holiday_page"))
        context["filter_controls"].insert(0, {
            "name": "status",
            "label": "Status",
            "value": self.request.GET.get("status", ""),
            "choices": AttendanceRecord.REPORT_STATUS_CHOICES,
        })
        context["filter_controls"].append({
            "name": "incomplete",
            "label": "Completeness",
            "value": self.request.GET.get("incomplete", ""),
            "choices": (("True", "Incomplete only"), ("False", "Exclude incomplete")),
        })
        return context


class TodayAttendanceListView(AttendanceRecordListView):
    page_title = "Today's Attendance"
    columns = (
        ("Employee Code", "employee_id"),
        ("Employee Name", "employee_name"),
        ("Office", "office"),
        ("Shift", "shift"),
        ("Scheduled Time", "scheduled_time"),
        ("Check-in Time", "check_in"),
        ("Check-out Time", "check_out"),
        ("Late Duration", "late_duration_label"),
        ("Attendance Status", "completeness_label"),
        ("Missing events / evidence", "missing_event_details"),
        ("Work duration", "work_duration_label"),
    )

    def get_queryset(self):
        queryset = super().get_queryset()
        if "start_date" not in self.request.GET and "end_date" not in self.request.GET:
            queryset = queryset.filter(schedule__work_date=timezone.localdate())
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        def display_time(value):
            return timezone.localtime(value).strftime("%Y-%m-%d %H:%M") if value else "—"

        context["table_rows"] = []
        for record in context["items"]:
            schedule = record.schedule
            employee = schedule.employee_assignment.employee
            context["table_rows"].append(
                {
                    "cells": [
                        employee.employee_id,
                        employee.full_name,
                        schedule.shift.office.office_name,
                        schedule.shift.name,
                        f"{display_time(schedule.scheduled_start_at)} – {display_time(schedule.scheduled_end_at)}",
                        display_time(record.first_check_in_at),
                        display_time(record.last_check_out_at),
                        record.late_duration_label,
                        record.completeness_label,
                        record.missing_event_details,
                        record.work_duration_label,
                    ],
                    "url": reverse("attendance:record-detail", args=[record.pk]),
                }
            )
        return context


class AttendanceReportView(AttendanceAccessMixin, TemplateView):
    template_name = "attendance/report.html"
    permission_required = "attendance.view_attendancerecord"
    report_type = "daily"
    duration_headers = {"Work Hours", "Late Duration", "Early Departure Duration", "Expected Hours", "Total Work Hours"}
    report_titles = {
        "daily": "Daily Attendance Report",
        "monthly": "Monthly Attendance Report",
        "offices": "Office Attendance Report",
        "employees": "Employee Attendance Report",
    }

    def get_form(self):
        data = self.request.GET.copy()
        today = timezone.localdate()
        if self.report_type == "daily":
            default_start = default_end = today
        elif self.report_type == "monthly":
            default_start = today.replace(day=1)
            default_end = today
        else:
            default_start = default_end = None
        if "start_date" not in data and default_start:
            data["start_date"] = default_start.isoformat()
        if "end_date" not in data and default_end:
            data["end_date"] = default_end.isoformat()
        if not data.get("status") and data.get("present") == "true":
            data["status"] = AttendanceReportFilterForm.CHECKED_IN
        form = AttendanceReportFilterForm(data, user=self.request.user)
        if "employee" in form.fields:
            historical_ids = _scope_attendance_record_queryset(
                self.request.user, AttendanceRecord.objects.order_by()
            ).values("schedule__employee_assignment__employee_id")
            current_choices = form.fields["employee"].queryset.order_by()
            form.fields["employee"].queryset = Employee.objects.filter(
                Q(pk__in=current_choices.values("pk")) | Q(pk__in=historical_ids)
            ).order_by("employee_id")
        return form

    def get_records(self, form):
        records = _scope_attendance_record_queryset(
            self.request.user,
            AttendanceRecord.objects.select_related(
                "schedule__employee_assignment__employee",
                "schedule__employee_assignment__position__office",
                "schedule__shift__office",
            ),
        ).order_by(
            "schedule__work_date",
            "schedule__shift__office__office_name",
            "schedule__employee_assignment__employee__employee_id",
        )
        records = records.annotate(calendar_holiday=holiday_exists("schedule__"))
        filters = form.cleaned_data
        if filters.get("start_date"):
            records = records.filter(schedule__work_date__gte=filters["start_date"])
        if filters.get("end_date"):
            records = records.filter(schedule__work_date__lte=filters["end_date"])
        if filters.get("office"):
            records = records.filter(schedule__shift__office=filters["office"])
        if filters.get("department"):
            records = records.filter(
                schedule__employee_assignment__position__department=filters["department"]
            )
        if filters.get("employee"):
            records = records.filter(
                schedule__employee_assignment__employee=filters["employee"]
            )
        if filters.get("status") == AttendanceRecord.BUSINESS_TRIP:
            records = records.filter(business_trip_request__isnull=False)
        elif filters.get("status") in (AttendanceReportFilterForm.CHECKED_IN, AttendanceRecord.Status.PRESENT):
            records = records.filter(first_check_in_at__isnull=False).exclude(status=AttendanceRecord.Status.ON_LEAVE)
        elif filters.get("status"):
            records = records.filter(attendance_indicator_filter(filters["status"]))
        return records

    @staticmethod
    def detail_row(record):
        employee = record.schedule.employee_assignment.employee
        office = record.schedule.shift.office
        event_times = {kind: event.occurred_at for kind, event in recorded_events(record).items()}
        return (
            record.schedule.work_date,
            employee.employee_id,
            employee.full_name,
            office.office_code,
            office.office_name,
            event_times.get(AttendanceEvent.EventType.CHECK_IN, record.first_check_in_at),
            event_times.get(AttendanceEvent.EventType.BREAK_START),
            event_times.get(AttendanceEvent.EventType.BREAK_END),
            event_times.get(AttendanceEvent.EventType.CHECK_OUT, record.last_check_out_at),
            record.punch_facts.final_minutes,
            record.late_minutes,
            record.completeness_label,
            record.early_leave_minutes,
            record.event_completeness_label,
            record.missing_event_details,
            record.work_duration_label,
            (record.schedule.scheduled_work_minutes
             if record.schedule.scheduled_work_minutes is not None else "Unavailable"),
            record.duration_difference_label,
        )

    def get_aggregate_rows(self, records):
        holiday = attendance_indicator_filter(AttendanceRecord.Status.HOLIDAY)
        worked = ~Q(status=AttendanceRecord.Status.ON_LEAVE)
        present = worked & Q(first_check_in_at__isnull=False)
        if self.report_type == "offices":
            aggregates = records.values(
                "schedule__shift__office__office_code",
                "schedule__shift__office__office_name",
            ).annotate(
                holiday_count=Count("pk", filter=holiday),
                record_count=Count("pk"),
                present_count=Count("pk", filter=present),
                late_count=Count("pk", filter=attendance_indicator_filter(AttendanceRecord.Status.LATE)),
                early_count=Count("pk", filter=attendance_indicator_filter(AttendanceRecord.EARLY_DEPARTURE)),
                absent_count=Count("pk", filter=Q(status=AttendanceRecord.Status.ABSENT)),
                leave_count=Count("pk", filter=Q(status=AttendanceRecord.Status.ON_LEAVE)),
                incomplete_count=Count("pk", filter=Q(status=AttendanceRecord.Status.INCOMPLETE)),
                total_work_minutes=Sum("total_work_minutes", filter=worked),
                trip_count=Count("pk", filter=Q(business_trip_request__isnull=False)),
            ).order_by("schedule__shift__office__office_name")
            return (
                ("Office code", "Office", "Records", "Present", "Late", "Absent", "On leave", "Incomplete", "Total Work Hours", "Business Trip", "Early Departure", "Holiday records"),
                [
                    (
                        item["schedule__shift__office__office_code"],
                        item["schedule__shift__office__office_name"],
                        item["record_count"],
                        item["present_count"],
                        item["late_count"],
                        item["absent_count"],
                        item["leave_count"],
                        item["incomplete_count"],
                        item["total_work_minutes"],
                        item["trip_count"],
                        item["early_count"],
                        item["holiday_count"],
                    )
                    for item in aggregates
                ],
            )
        aggregates = records.values(
            "schedule__employee_assignment__employee__employee_id",
            "schedule__employee_assignment__employee__full_name",
            "schedule__shift__office__office_name",
        ).annotate(
            holiday_count=Count("pk", filter=holiday),
            record_count=Count("pk"),
            present_count=Count("pk", filter=present),
            late_count=Count("pk", filter=attendance_indicator_filter(AttendanceRecord.Status.LATE)),
            early_count=Count("pk", filter=attendance_indicator_filter(AttendanceRecord.EARLY_DEPARTURE)),
            absent_count=Count("pk", filter=Q(status=AttendanceRecord.Status.ABSENT)),
            leave_count=Count("pk", filter=Q(status=AttendanceRecord.Status.ON_LEAVE)),
            incomplete_count=Count("pk", filter=Q(status=AttendanceRecord.Status.INCOMPLETE)),
            total_work_minutes=Sum("total_work_minutes", filter=worked),
            trip_count=Count("pk", filter=Q(business_trip_request__isnull=False)),
        ).order_by(
            "schedule__employee_assignment__employee__employee_id"
        )
        return (
            ("Employee code", "Employee", "Office", "Records", "Present", "Late", "Absent", "On leave", "Incomplete", "Total Work Hours", "Business Trip", "Early Departure", "Holiday records"),
            [
                (
                    item["schedule__employee_assignment__employee__employee_id"],
                    item["schedule__employee_assignment__employee__full_name"],
                    item["schedule__shift__office__office_name"],
                    item["record_count"],
                    item["present_count"],
                    item["late_count"],
                    item["absent_count"],
                    item["leave_count"],
                    item["incomplete_count"],
                    item["total_work_minutes"],
                    item["trip_count"],
                    item["early_count"],
                    item["holiday_count"],
                )
                for item in aggregates
            ],
        )

    @staticmethod
    def csv_value(value):
        value = "" if value is None else str(value)
        if value.startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + value
        return value

    @staticmethod
    def xlsx_cell_value(value):
        if value is None or value == "":
            return ""
        if hasattr(value, "tzinfo") and hasattr(value, "strftime"):
            try:
                if timezone.is_aware(value):
                    value = timezone.localtime(value)
                return value.replace(tzinfo=None)
            except Exception:
                pass
        if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day") and not hasattr(value, "hour"):
            return value
        if isinstance(value, (int, float, Decimal)):
            return value
        text = str(value)
        if text.startswith(("=", "+", "-", "@", "\t", "\r")):
            return "'" + text
        return text

    def export_metadata_lines(self, form):
        cleaned = getattr(form, "cleaned_data", {}) or {}
        parts = []
        start = cleaned.get("start_date")
        end = cleaned.get("end_date")
        if start or end:
            parts.append(f"Period: {start or '—'} to {end or '—'}")
        for key, label in (("office", "Office"), ("department", "Department"), ("employee", "Employee"), ("status", "Status")):
            value = cleaned.get(key)
            if value:
                if key == "status":
                    value = dict(form.fields["status"].choices).get(value, value)
                parts.append(f"{label}: {value}")
        parts.append(f"Authorized scope applied: yes")
        return parts

    def display_rows(self, headers, rows):
        return [
            tuple(
                format_attendance_duration(value) if self.is_duration(header, value) else value
                for header, value in zip(headers, row)
            )
            for row in rows
        ]

    def is_duration(self, header, value):
        return header in self.duration_headers and isinstance(value, int)

    def csv_response(self, headers, rows, form):
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = (
            f'attachment; filename="{self.report_type}-attendance-report.csv"'
        )
        response.write("\ufeff")
        writer = csv.writer(response)
        writer.writerow([self.report_titles[self.report_type]])
        for line in self.export_metadata_lines(form):
            writer.writerow([self.csv_value(line)])
        writer.writerow([])
        writer.writerow(headers)
        writer.writerows(
            [[self.csv_value(value) for value in row] for row in self.display_rows(headers, rows)]
        )
        return response

    def xlsx_response(self, headers, rows, form):
        from io import BytesIO
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        wb = Workbook()
        ws = wb.active
        ws.title = self.report_type[:31] or "Report"
        row_num = 1
        ws.cell(row=row_num, column=1, value=self.report_titles[self.report_type]).font = Font(bold=True, size=13)
        row_num += 1
        for line in self.export_metadata_lines(form):
            ws.cell(row=row_num, column=1, value=line)
            row_num += 1
        row_num += 1
        header_row = row_num
        header_fill = PatternFill("solid", fgColor="E9ECEF")
        for col, header in enumerate(headers, start=1):
            cell = ws.cell(row=row_num, column=col, value=header)
            cell.font = Font(bold=True)
            cell.fill = header_fill
            cell.alignment = Alignment(vertical="top", wrap_text=True)
        row_num += 1
        for row in rows:
            for col, value in enumerate(row, start=1):
                cell = ws.cell(row=row_num, column=col)
                if self.is_duration(headers[col - 1], value):
                    cell.value = value / 1440
                    cell.number_format = "[h]:mm"
                else:
                    cell.value = self.xlsx_cell_value(value)
                if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day") and not hasattr(value, "hour"):
                    cell.number_format = "yyyy-mm-dd"
                elif hasattr(value, "hour") and hasattr(value, "year"):
                    cell.number_format = "yyyy-mm-dd hh:mm"
                cell.alignment = Alignment(vertical="top", wrap_text=True)
            row_num += 1
        ws.freeze_panes = f"A{header_row + 1}"
        if headers and rows:
            ws.auto_filter.ref = f"A{header_row}:{get_column_letter(len(headers))}{header_row + len(rows)}"
        for col, header in enumerate(headers, start=1):
            max_len = len(str(header))
            sample_rows = rows[:50]
            for row in sample_rows:
                if col - 1 < len(row):
                    val = row[col - 1]
                    if hasattr(val, "strftime"):
                        max_len = max(max_len, 16)
                    else:
                        max_len = max(max_len, min(len(str(val or "")), 40))
            ws.column_dimensions[get_column_letter(col)].width = min(max(max_len + 2, 10), 42)
        output = BytesIO()
        wb.save(output)
        output.seek(0)
        response = HttpResponse(
            output.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = (
            f'attachment; filename="{self.report_type}-attendance-report.xlsx"'
        )
        return response

    def get(self, request, *args, **kwargs):
        self.report_type = kwargs.get("report_type", self.report_type)
        if self.report_type not in self.report_titles:
            return HttpResponse(status=404)
        form = self.get_form()
        if not form.is_valid():
            context = self.get_context_data(
                report_form=form,
                rows=[],
                headers=[],
                report_title=self.report_titles[self.report_type],
                report_type=self.report_type,
                result_count=0,
                csv_export_url="?",
                xlsx_export_url="?",
            )
            return self.render_to_response(context, status=400)
        records = self.get_records(form)
        holidays = _holiday_schedules(request.user, form.cleaned_data)
        if self.report_type in ("offices", "employees"):
            headers, rows = self.get_aggregate_rows(records)
            # Keep Records and attendance totals evidence-only.
            fields = ("shift__office__office_code", "shift__office__office_name")
            if self.report_type == "employees":
                fields = ("employee_assignment__employee__employee_id",
                          "employee_assignment__employee__full_name", "shift__office__office_name")
            counts = {
                tuple(item[key] for key in fields): item["total"]
                for item in holidays.order_by().values(*fields).annotate(total=Count("pk"))
            }
            if counts or any(row[-1] for row in rows) or form.cleaned_data.get("status") == "holiday":
                headers = (*headers, "Holiday schedules without records")
                rows = [(*row, counts.pop(row[:len(fields)], 0)) for row in rows]
                rows.extend((*key, 0, 0, 0, 0, 0, 0, None, 0, 0, 0, total) for key, total in counts.items())
            else:
                # Keep the established export schema when there are no holiday results.
                headers = headers[:-1]
                rows = [row[:-1] for row in rows]
        else:
            headers = (
                "Work date", "Employee code", "Employee", "Office code", "Office",
                "Check-in", "Break Out", "Break In", "Check-out",
                "Work Hours", "Late Duration", "Status", "Early Departure Duration", "Required Events", "Missing Events / Evidence",
                "Duration Calculation", "Expected Hours", "Duration Difference",
            )
            records = records.prefetch_related(Prefetch(
                "events",
                queryset=AttendanceEvent.objects.filter(event_type__in=SEQUENCE).order_by("occurred_at", "pk"),
                to_attr="report_punches",
            ))
            rows = [self.detail_row(record) for record in records]
            for schedule in holidays:
                employee = schedule.employee
                office = schedule.shift.office
                rows.append((
                    schedule.work_date, employee.employee_id, employee.full_name, office.office_code,
                    office.office_name, None, None, None, None, None, None, "Holiday", None,
                    "Not required", "", "", None, "",
                ))
            rows.sort(key=lambda row: (row[0], row[4], row[1]))
        export = request.GET.get("export")
        if export == "csv":
            return self.csv_response(headers, rows, form)
        if export == "xlsx":
            return self.xlsx_response(headers, rows, form)
        csv_params = {key: val[0] for key, val in request.GET.lists()}
        csv_params["export"] = "csv"
        xlsx_params = {key: val[0] for key, val in request.GET.lists()}
        xlsx_params["export"] = "xlsx"
        context = self.get_context_data(
            report_form=form,
            headers=headers,
            rows=self.display_rows(headers, rows),
            report_title=self.report_titles[self.report_type],
            report_type=self.report_type,
            result_count=len(rows),
            csv_export_url=f"?{urlencode(csv_params)}",
            xlsx_export_url=f"?{urlencode(xlsx_params)}",
        )
        return self.render_to_response(context)


class AttendanceRecordDetailView(ModelDetailView):
    model = AttendanceRecord
    permission_required = "attendance.view_attendancerecord"
    page_title = "Attendance Details"
    back_route = "attendance:history"
    detail_fields = (
        ("Employee", "schedule__employee_assignment__employee"),
        ("Office", "schedule__shift__office"),
        ("Department", "schedule__employee_assignment__position__department"),
        ("Position", "schedule__employee_assignment__position"),
        ("Work date", "schedule__work_date"), ("Shift", "schedule__shift"),
        ("Scheduled start", "schedule__scheduled_start_at"),
        ("Scheduled end", "schedule__scheduled_end_at"),
        ("First check-in", "first_check_in_at"), ("Last check-out", "last_check_out_at"),
        ("Working duration", "work_duration_label"), ("Late Duration", "late_duration_label"),
        ("Early Departure Duration", "early_departure_duration_label"),
        ("Approved Overtime Duration", "overtime_duration_label"),
        ("Status", "completeness_label"), ("Required events", "event_completeness_label"),
        ("Missing events / evidence", "missing_event_details"), ("Review", "get_review_status_display"),
        ("Duration difference", "duration_difference_label"), ("Leave type code", "leave_type_code"), ("Remarks", "remarks"),
    )

    def get_queryset(self):
        queryset = AttendanceRecord.objects.select_related(
            "schedule__employee_assignment__employee",
            "schedule__employee_assignment__position__office",
            "schedule__employee_assignment__position__department",
            "schedule__shift",
        )
        return _scope_attendance_record_queryset(self.request.user, queryset)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["events"] = self.object.events.select_related("created_by_user", "verification_log")
        if self.request.user.has_perm("attendance.view_faceverificationlog"):
            context["verification_logs"] = _scope_verification_history(
                self.request.user, self.object.schedule.face_verification_logs.select_related("device")
            )
        if self.request.user.has_perm("employee_requests.view_employeerequest"):
            from employee_requests.views import RequestDetailView

            detail_view = RequestDetailView()
            detail_view.setup(self.request)
            context["requests"] = detail_view.get_queryset().filter(attendance_record=self.object)
        return context


class AttendanceEventListView(ModelListView):
    model = AttendanceEvent
    permission_required = "attendance.view_attendanceevent"
    page_title = "Attendance Events"
    page_description = "Immutable attendance event history."
    search_fields = (
        "attendance_record__schedule__employee_assignment__employee__employee_id",
        "attendance_record__schedule__employee_assignment__employee__full_name",
        "reason",
    )
    columns = (
        ("Record", "attendance_record_id"), ("Employee", "attendance_record__employee"),
        ("Office", "attendance_record__office"), ("Event", "event_type"),
        ("Occurred", "occurred_at"), ("Source", "source"), ("Created by", "created_by_user"),
        ("Latitude", "latitude"), ("Longitude", "longitude"), ("GPS accuracy (m)", "location_accuracy_meters"),
    )
    detail_route = "attendance:event-detail"
    filters = (
        ("event_type", "event_type", "Event type", AttendanceEvent.EventType.choices),
        ("source", "source", "Source", AttendanceEvent.Source.choices),
        ("office_id", "attendance_record__schedule__shift__office_id", "Office", lambda: Office.objects.order_by("office_name").values_list("id", "office_name")),
    )
    date_filter_fields = {"start_date": "occurred_at", "end_date": "occurred_at"}

    def get_authorized_queryset(self):
        queryset = AttendanceEvent.objects.select_related(
            "attendance_record__schedule__employee_assignment__employee",
            "attendance_record__schedule__employee_assignment__position__office",
            "attendance_record__schedule__employee_assignment__position__department",
            "attendance_record__schedule__shift__office", "created_by_user",
        )
        records = _scope_attendance_record_queryset(self.request.user, AttendanceRecord.objects.all())
        return queryset.filter(attendance_record__in=records)


class AttendanceEventDetailView(ModelDetailView):
    model = AttendanceEvent
    permission_required = "attendance.view_attendanceevent"
    page_title = "Attendance Event Details"
    back_route = "attendance:event-list"
    detail_fields = (
        ("Attendance record", "attendance_record_id"),
        ("Employee", "attendance_record__employee"), ("Office", "attendance_record__office"),
        ("Verification log", "verification_log"), ("Event type", "event_type"),
        ("Occurred at", "occurred_at"), ("Source", "source"),
        ("Created by", "created_by_user"), ("Reason", "reason"), ("Created", "created_at"),
        ("Latitude", "latitude"), ("Longitude", "longitude"),
        ("GPS accuracy (metres)", "location_accuracy_meters"), ("Location source", "location_source"),
        ("Location received at", "location_received_at"), ("Location status", "location_status"),
        ("Location validation reason", "location_validation_reason"),
    )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.object.latitude is not None and self.object.longitude is not None:
            context["map_url"] = (
                "https://www.google.com/maps?q="
                f"{format(Decimal(str(self.object.latitude)), 'f')},"
                f"{format(Decimal(str(self.object.longitude)), 'f')}"
            )
        return context

    def get_queryset(self):
        queryset = super().get_queryset().select_related(
            "attendance_record__schedule__employee_assignment__employee",
            "attendance_record__schedule__shift__office", "verification_log", "created_by_user",
        )
        # Scope direct event URLs by the authorized attendance records so a
        # user cannot reach another department's event by guessing its ID.
        records = _scope_attendance_record_queryset(self.request.user, AttendanceRecord.objects.all())
        return queryset.filter(attendance_record__in=records)


def _scope_attendance_record_queryset(user, queryset):
    """Scope attendance records for reporting/list/detail/review access.

    Uses established role resolvers/assignments. Does not infer attendance
    authority from EmployeeRequest approval-task assignment. Executive
    (Ministro/Vice) scope is institution-wide read reporting only when explicitly
    configured; it never grants unrestricted cross-institution access or mutations.
    """
    from core.permissions import (
        is_employee_group_user, is_executive_institution_user, is_it_admin_user,
        organizational_offices, resolve_employee_assignment, scope_assignments,
    )

    if user.is_superuser or is_it_admin_user(user):
        return queryset
    offices = organizational_offices(user)
    if offices is None:
        return queryset.none()
    schedules = EmployeeSchedule.objects.filter(shift__office__in=offices)
    if is_employee_group_user(user) and not is_executive_institution_user(user):
        assignment = resolve_employee_assignment(user)
        if assignment is None:
            return queryset.none()
        schedules = schedules.filter(
            employee_assignment__employee=assignment.employee,
            employee_assignment__position__office__in=offices,
        )
    elif not is_executive_institution_user(user):
        schedules = schedules.filter(employee_assignment__in=scope_assignments(
            user, EmployeeAssignment.objects.all()
        ))
    key = "pk__in" if queryset.model is EmployeeSchedule else "schedule_id__in"
    return queryset.filter(**{key: schedules.order_by().values("pk")})


def _holiday_schedules(user, filters):
    """Recordless holidays within the exact attendance reporting scope."""
    schedules = _scope_attendance_record_queryset(user, EmployeeSchedule.objects.all())
    if filters.get("status") not in (None, "", "holiday") or filters.get("incomplete") == "True":
        return schedules.none()
    schedules = schedules.filter(
        holiday_exists(), Q(status=EmployeeSchedule.Status.SCHEDULED) | EmployeeSchedule.holiday_cancellation(),
        attendance_record__isnull=True,
    )
    for field, lookup in (
        ("office", "shift__office"), ("department", "employee_assignment__position__department"),
        ("employee", "employee_assignment__employee"), ("start_date", "work_date__gte"),
        ("end_date", "work_date__lte"),
    ):
        if filters.get(field):
            schedules = schedules.filter(**{lookup: filters[field]})
    return schedules.select_related("shift__office", "employee_assignment__employee")


def _scope_diagnostic_querysets(user, failed_verifications, persistence_failures):
    """Apply organizational scope for the diagnostic sections of the Attendance
    Exceptions page.

    Intended audience: Staff HR (own branch), superusers, and IT Admin. Xefe,
    Director, HR Office, Employee and any other role are not in the intended
    audience and fail closed; they retain their existing reports and record
    details.
    """
    from core.permissions import (
        is_it_admin_user,
        is_staff_hr_user,
        resolve_staff_hr_office,
    )

    if getattr(user, "is_superuser", False) or is_it_admin_user(user):
        return failed_verifications, persistence_failures

    if is_staff_hr_user(user):
        from core.permissions import is_xefe_user, resolve_xefe_assignment

        office = resolve_staff_hr_office(user)
        if office is None:
            return (
                FaceVerificationLog.objects.none(),
                AttendancePersistenceFailure.objects.none(),
            )
        office_scope = (
            Q(schedule__employee_assignment__position__office=office)
            & Q(schedule__shift__office=office)
        )
        if is_xefe_user(user):
            assignment = resolve_xefe_assignment(user)
            if assignment is None:
                return failed_verifications.none(), persistence_failures.none()
            department_id = assignment.position.department_id
            failed_verifications = failed_verifications.filter(_verification_department_scope(department_id))
            office_scope &= Q(schedule__employee_assignment__position__department_id=department_id)
        return (
            failed_verifications.filter(_verification_office_scope([office])),
            persistence_failures.filter(office_scope),
        )

    # Xefe, Director, HR Office, Employee and any other role are not in the
    # intended audience for this page. Fail closed rather than inferring data
    # scope from the group name or is_staff.
    return (
        FaceVerificationLog.objects.none(),
        AttendancePersistenceFailure.objects.none(),
    )


class AttendanceExceptionsView(AttendanceAccessMixin, TemplateView):
    """Read-only Attendance Exceptions page.

    Access gate: dedicated ``attendance.view_attendance_exceptions``
    permission (superusers pass through established Django behavior). This is
    not gated on ``view_attendancerecord`` alone, since other roles need that
    permission for ordinary attendance reports.

    Underlying data permissions still apply per section:
    verification logs (view_faceverificationlog), persistence failures
    (view_attendancepersistencefailure).
    """

    template_name = "attendance/exceptions.html"
    permission_required = "attendance.view_attendance_exceptions"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        form_data = self.request.GET.copy()

        from core.permissions import parse_record_id

        dates = {}
        invalid_filter = False
        for field in ("start_date", "end_date"):
            value = form_data.get(field, "")
            try:
                dates[field] = parse_date(value) if value else None
            except ValueError:
                dates[field] = None
            invalid_filter |= bool(value and dates[field] is None)
        start_date, end_date = dates["start_date"], dates["end_date"]
        employee_id = parse_record_id(form_data.get("employee"))
        department_id = parse_record_id(form_data.get("department"))
        invalid_filter |= bool(
            (form_data.get("employee") and employee_id is None)
            or (form_data.get("department") and department_id is None)
        )

        failed_verifications = FaceVerificationLog.objects.select_related(
            "attempted_employee", "employee", "device"
        ).all()
        persistence_failures = AttendancePersistenceFailure.objects.select_related(
            "employee", "schedule"
        ).all()

        failed_verifications, persistence_failures = _scope_diagnostic_querysets(
            user, failed_verifications, persistence_failures
        )

        failed_verifications = failed_verifications.filter(
            ~Q(match_result=FaceVerificationLog.MatchResult.MATCHED)
            | ~Q(liveness_result=FaceVerificationLog.LivenessResult.PASSED)
            | ~Q(failure_reason="")
        )
        scoped_logs = failed_verifications.order_by()
        scoped_incidents = persistence_failures.order_by()

        if invalid_filter:
            failed_verifications = failed_verifications.none()
            persistence_failures = persistence_failures.none()

        # Read-only filters shared by both diagnostic sections. Opening or
        # filtering the page changes no data.
        if start_date:
            failed_verifications = failed_verifications.filter(occurred_at__date__gte=start_date)
            persistence_failures = persistence_failures.filter(occurred_at__date__gte=start_date)
        if end_date:
            failed_verifications = failed_verifications.filter(occurred_at__date__lte=end_date)
            persistence_failures = persistence_failures.filter(occurred_at__date__lte=end_date)
        if employee_id:
            failed_verifications = failed_verifications.filter(
                Q(attempted_employee_id=employee_id)
                | Q(attempted_employee__isnull=True, employee_id=employee_id)
            )
            persistence_failures = persistence_failures.filter(employee_id=employee_id)
        if department_id:
            failed_verifications = failed_verifications.filter(
                _verification_department_scope(department_id)
            )
            persistence_failures = persistence_failures.filter(
                schedule__employee_assignment__position__department_id=department_id
            )

        failed_verifications = failed_verifications.order_by("-occurred_at", "-pk")[:100]

        persistence_failures = persistence_failures.order_by("-occurred_at", "-pk")[:100]

        can_view_verification_logs = user.has_perm("attendance.view_faceverificationlog")
        can_view_persistence_failures = user.has_perm("attendance.view_attendancepersistencefailure")

        # Build choices from the same scoped records used by the two sections.
        employee_scope = Q(pk__in=[])
        department_scope = Q(pk__in=[])
        if can_view_verification_logs:
            legacy_logs = scoped_logs.filter(attempted_employee__isnull=True)
            employee_scope |= Q(pk__in=scoped_logs.values("attempted_employee_id"))
            employee_scope |= Q(pk__in=legacy_logs.values("employee_id"))
            department_scope |= Q(pk__in=scoped_logs.values("attempt_department_id"))
            department_scope |= Q(pk__in=legacy_logs.values("schedule__employee_assignment__position__department_id"))
        if can_view_persistence_failures:
            employee_scope |= Q(pk__in=scoped_incidents.values("employee_id"))
            department_scope |= Q(pk__in=scoped_incidents.values("schedule__employee_assignment__position__department_id"))
        employee_choices = list(
            Employee.objects.filter(employee_scope).order_by("employee_id")
            .values("id", "employee_id", "full_name")[:200]
        )
        department_choices = list(
            Department.objects.filter(department_scope).order_by("department_name")
            .values("id", "department_name")
        )

        context.update(
            page_title="Attendance Exceptions",
            start_date=form_data.get("start_date", ""),
            end_date=form_data.get("end_date", ""),
            employee_filter=str(employee_id or ""),
            department_filter=str(department_id or ""),
            employee_choices=employee_choices,
            department_choices=department_choices,
            failed_verifications=failed_verifications if can_view_verification_logs else [],
            persistence_failures=(
                persistence_failures if can_view_persistence_failures else []
            ),
            can_view_verification_logs=can_view_verification_logs,
            can_view_persistence_failures=can_view_persistence_failures,
        )
        return context

class MobileFaceAttendanceView(AttendanceAccessMixin, TemplateView):
    template_name = "attendance/mobile_attendance.html"
    permission_required = "attendance.use_mobile_face_attendance"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        engine_status = get_face_model_status()
        try:
            get_encryption_key()
            encryption_configured = True
            encryption_error = ""
        except RuntimeError as exc:
            encryption_configured = False
            encryption_error = str(exc)
        liveness_status = get_face_liveness_status()
        from core.permissions import resolve_employee_assignment

        context.update(
            holiday_message=HOLIDAY_MESSAGE if holiday_today(resolve_employee_assignment(self.request.user)) else "",
            page_title="Mobile Face Attendance",
            mobile_device_free=True,
            engine_status=engine_status,
            model_version="YuNet/SFace-2021dec",
            encryption_configured=encryption_configured,
            encryption_error=encryption_error,
            liveness_available=bool(liveness_status.get("available")),
            liveness_status=liveness_status,
            server_time=timezone.localtime(timezone.now()),
        )
        return context


class MobileFaceAttendanceVerifyView(FaceAttendanceVerifyView):
    mobile_mode = True
    permission_required = ("attendance.use_mobile_face_attendance",)

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self._json_error(
                "Authentication is required for mobile face attendance.",
                401,
                stage="authentication",
            )
        if getattr(request.user, "employee_profile", None) is None:
            return self._json_error(
                "An employee profile is required for mobile face attendance.",
                403,
                stage="employee",
            )
        permissions = self.get_permission_required()
        if permissions and not request.user.has_perms(permissions):
            return self._json_error(
                "You do not have permission to use mobile face attendance.",
                403,
                stage="authorization",
            )
        return super().dispatch(request, *args, **kwargs)

    def _parse_location(self, request):
        raw_lat = (request.POST.get("latitude") or "").strip()
        raw_lon = (request.POST.get("longitude") or "").strip()
        raw_accuracy = (request.POST.get("accuracy") or request.POST.get("gps_accuracy") or "").strip()
        source = "mobile_browser"
        if raw_lat == "" or raw_lon == "":
            return None, "Location coordinates are required for mobile attendance."
        latitude, latitude_error = self._normalize_coordinate(raw_lat, "Latitude", -90, 90)
        if latitude_error:
            return None, latitude_error
        longitude, longitude_error = self._normalize_coordinate(raw_lon, "Longitude", -180, 180)
        if longitude_error:
            return None, longitude_error
        accuracy = None
        if raw_accuracy:
            if raw_accuracy.lower() in {"true", "false", "none", "null", "nan", "inf", "infinity"}:
                return None, "GPS accuracy must be numeric."
            try:
                accuracy = float(raw_accuracy)
            except (TypeError, ValueError):
                return None, "GPS accuracy must be numeric."
            if not math.isfinite(accuracy):
                return None, "GPS accuracy must be a finite numeric value."
            if accuracy < 0:
                return None, "GPS accuracy cannot be negative."
            if accuracy > 99999999.99:
                return None, "GPS accuracy exceeds the maximum supported value."
        return {
            "latitude": latitude,
            "longitude": longitude,
            "accuracy": accuracy,
            "source": source,
        }, None

    @staticmethod
    def _normalize_coordinate(raw_value, label, minimum, maximum):
        if raw_value is None or not str(raw_value).strip():
            return None, "Location coordinates are required for mobile attendance."
        try:
            coordinate = Decimal(str(raw_value).strip())
        except (InvalidOperation, TypeError, ValueError):
            return None, f"{label} coordinates must be numeric."
        if not coordinate.is_finite():
            return None, f"{label} coordinates must be finite numeric values."
        if coordinate < minimum or coordinate > maximum:
            return None, f"{label} must be between {minimum} and {maximum}."
        try:
            return coordinate.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP), None
        except InvalidOperation:
            return None, f"{label} coordinates must be numeric."

    def _location_status(self, location, office):
        if location is None:
            return "not_provided", None, "Location was not provided."
        return (
            AttendanceEvent.LocationStatus.DYNAMIC,
            None,
            "Dynamic field location recorded independently of the organizational office.",
        )

    @staticmethod
    def _haversine_meters(lat1, lon1, lat2, lon2):
        import math
        radius = 6371000.0
        phi1 = math.radians(lat1)
        phi2 = math.radians(lat2)
        delta_phi = math.radians(lat2 - lat1)
        delta_lambda = math.radians(lon2 - lon1)
        a = math.sin(delta_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        return radius * c

    def post(self, request, *args, **kwargs):
        location, location_error = self._parse_location(request)
        if location_error:
            return self._json_error(location_error, 400, stage="location")
        request._mobile_location = location
        # Force PAD for mobile self-attendance.
        original_require = None
        response = super().post(request, *args, **kwargs)
        return response
