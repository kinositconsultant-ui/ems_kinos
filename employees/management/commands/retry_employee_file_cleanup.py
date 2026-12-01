from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from employees.models import EmployeeFileCleanup
from employees.services.deletion_files import clean_file


class Command(BaseCommand):
    help = "Retry committed employee upload cleanup tasks using fresh reference and file identity checks."

    def add_arguments(self, parser):
        parser.add_argument("--task-id", type=int, help="Retry only the specified pending task.")

    def handle(self, *args, **options):
        pending = EmployeeFileCleanup.objects.filter(status=EmployeeFileCleanup.Status.PENDING)
        if options["task_id"] is not None:
            pending = pending.filter(pk=options["task_id"])
        results = Counter()
        for task_id in list(pending.order_by("pk").values_list("pk", flat=True)):
            try:
                results[clean_file(task_id)] += 1
            except DatabaseError:
                results[EmployeeFileCleanup.Status.PENDING] += 1
                self.stderr.write(f"Cleanup status could not be updated for task {task_id}.")
        status = EmployeeFileCleanup.Status
        self.stdout.write(
            f"Removed or already absent: {results[status.REMOVED]}. "
            f"Retained for safety: {results[status.RETAINED]}. "
            f"Still pending: {results[status.PENDING]}."
        )
        if results[status.PENDING]:
            raise CommandError("Some upload cleanup tasks remain pending.")
