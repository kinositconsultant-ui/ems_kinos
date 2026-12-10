from collections import Counter

from django.core.management.base import BaseCommand

from employee_requests.models import EmployeeRequest, RequestApproval


class Command(BaseCommand):
    help = "Read-only inventory of legacy pending requests that may need a routing decision."

    def handle(self, *args, **options):
        pending = EmployeeRequest.objects.filter(
            workflow_version__isnull=True,
            status__in=(EmployeeRequest.Status.PENDING, EmployeeRequest.Status.UNDER_REVIEW),
        ).only("request_type", "workflow_stage").prefetch_related("approval_steps")
        categories = Counter()
        for record in pending:
            if record.request_type in EmployeeRequest.DIRECT_HR_TYPES:
                if record.workflow_stage == EmployeeRequest.STAFF_HR_REVIEW:
                    continue
                category = "legacy attendance route"
            elif record.workflow_stage in ("xefe_review", "director") and any(
                step.decision == RequestApproval.Decision.PENDING
                and step.step_number == (1 if record.workflow_stage == "xefe_review" else 2)
                for step in record.approval_steps.all()
            ):
                continue
            else:
                category = "unresolved Xefe/Director route"
            categories[(category, record.get_request_type_display(), record.workflow_stage or "unset")] += 1
        for (category, request_type, stage), count in sorted(categories.items()):
            self.stdout.write(f"{category} | {request_type} | {stage} | {count}")
        self.stdout.write(f"Pending requests needing a separate routing decision: {sum(categories.values())}")
