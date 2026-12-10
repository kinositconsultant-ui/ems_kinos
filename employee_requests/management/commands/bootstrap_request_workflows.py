from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from employee_requests.workflow_configuration import bootstrap


class Command(BaseCommand):
    help = "Create the initial published Leave and Business Trip workflow without changing existing requests."

    def handle(self, *args, **options):
        try:
            created = bootstrap()
        except ValidationError as exc:
            raise CommandError("; ".join(exc.messages)) from exc
        self.stdout.write("Initial workflow published." if created else "Both defaults already exist.")
