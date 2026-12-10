from django.contrib.contenttypes.models import ContentType
from django.db.models import F


def lock_workflow_writes():
    # Use the content type created by post_migrate as the shared row.
    # The update also starts a write transaction on SQLite.
    rows = ContentType.objects.filter(
        app_label="employee_requests", model="workflowdefinition",
    ).update(model=F("model"))
    if rows != 1:
        raise RuntimeError("Workflow content type is missing. Apply Django migrations first.")
