from django.urls import path
from django.views.generic import RedirectView

from . import views, workflow_views

app_name = "employee_requests"

urlpatterns = [
    path("workflow-builder/", workflow_views.workflow_list, name="workflow-list"),
    path("workflow-builder/workflows/<int:pk>/edit/", workflow_views.workflow_edit, name="workflow-edit"),
    path("workflow-builder/versions/<int:pk>/archive/", workflow_views.workflow_delete, {"archive": True}, name="workflow-archive"),
    path("workflow-builder/versions/<int:pk>/archive-version/", workflow_views.workflow_version_transition, {"operation": "archive_version"}, name="workflow-archive-version"),
    path("workflow-builder/versions/<int:pk>/restore/", workflow_views.workflow_version_transition, {"operation": "restore_version"}, name="workflow-restore-version"),
    path("workflow-builder/workflows/<int:pk>/restore/", workflow_views.workflow_version_transition, {"operation": "restore_workflow"}, name="workflow-restore"),
    path("workflow-builder/versions/<int:pk>/activate/", workflow_views.workflow_activate_version, name="workflow-activate-version"),
    path("workflow-builder/versions/<int:pk>/delete/", workflow_views.workflow_delete, name="workflow-delete"),
    path("workflow-builder/versions/<int:pk>/", workflow_views.workflow_version, name="workflow-version"),
    path("workflows/", RedirectView.as_view(pattern_name="employee_requests:workflow-list")),
    path("workflows/versions/<int:pk>/", RedirectView.as_view(
        pattern_name="employee_requests:workflow-version", query_string=True,
    )),
    path("workflows/tasks/", workflow_views.workflow_inbox, name="workflow-inbox"),
    path("workflows/tasks/<int:pk>/", workflow_views.workflow_task_detail, name="workflow-task-detail"),
    path("workflows/tasks/<int:pk>/reassign/", workflow_views.workflow_reassign, name="workflow-reassign"),
    path("workflows/tasks/<int:pk>/<str:outcome>/", workflow_views.workflow_action, name="workflow-action"),
    path("requests/mine/", views.MyRequestListView.as_view(), name="request-mine"),
    path("requests/my/", views.MyRequestListView.as_view(), name="request-my"),
    path("requests/pending/", views.PendingRequestListView.as_view(), name="request-pending"),
    path("requests/all/", views.RequestListView.as_view(), name="request-all"),
    path("requests/create/", views.RequestCreateView.as_view(), name="request-create"),
    path("requests/<int:pk>/", views.RequestDetailView.as_view(), name="request-detail"),
    path("requests/<int:pk>/cancel/", views.RequestCancelView.as_view(), name="request-cancel"),
    path("requests/<int:pk>/edit/", views.RequestUpdateView.as_view(), name="request-update"),
    path("requests/approvals/pending/", views.PendingApprovalListView.as_view(), name="approval-pending"),
    path("requests/approvals/", views.ApprovalListView.as_view(), name="approval-history"),
    path(
        "requests/schedule-processing/waiting/",
        views.ScheduleProcessingListView.as_view(processing_state="waiting"),
        name="schedule-processing-waiting",
    ),
    path(
        "requests/schedule-processing/processed/",
        views.ScheduleProcessingListView.as_view(processing_state="processed"),
        name="schedule-processing-processed",
    ),
    path("requests/leave-calendar/", views.LeaveCalendarView.as_view(), name="leave-calendar"),
    path("requests/leave-calendar/events/", views.LeaveCalendarEventsView.as_view(), name="leave-calendar-events"),
    path("requests/leave-calendar/events/<int:pk>/", views.LeaveCalendarEventDetailView.as_view(), name="leave-calendar-event-detail"),
    path("requests/approvals/<int:pk>/", views.ApprovalDetailView.as_view(), name="approval-detail"),
    path(
        "requests/approvals/<int:pk>/forward/",
        views.RequestForwardView.as_view(),
        name="approval-forward",
    ),
    path(
        "requests/approvals/<int:pk>/<str:decision>/",
        views.ApprovalDecisionView.as_view(),
        name="approval-decision",
    ),
    path(
        "requests/<int:pk>/process-preview/",
        views.StaffScheduleProcessPreviewView.as_view(),
        name="request-process-preview",
    ),
    path(
        "requests/<int:pk>/process-result/",
        views.StaffScheduleProcessView.as_view(),
        name="request-process-result",
    ),
    path("requests/leave-types/", views.LeaveTypeListView.as_view(), name="leave-type-list"),
    path("requests/leave-types/create/", views.LeaveTypeCreateView.as_view(), name="leave-type-create"),
    path("requests/leave-types/<int:pk>/", views.LeaveTypeDetailView.as_view(), name="leave-type-detail"),
    path("requests/leave-types/<int:pk>/edit/", views.LeaveTypeUpdateView.as_view(), name="leave-type-update"),
    path("requests/leave-types/<int:pk>/delete/", views.LeaveTypeDeleteView.as_view(), name="leave-type-delete"),
    path("requests/leave-types/<int:pk>/deactivate/", views.LeaveTypeDeactivateView.as_view(), name="leave-type-deactivate"),
    path("notifications/", views.NotificationListView.as_view(), name="notification-list"),
    path("notifications/unread/", views.UnreadNotificationListView.as_view(), name="notification-unread"),
    path("notifications/<int:pk>/", views.NotificationDetailView.as_view(), name="notification-detail"),
    path(
        "notifications/<int:pk>/<str:action>/",
        views.NotificationReadAction.as_view(),
        name="notification-action",
    ),
]
