from datetime import date
from time import monotonic

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from attendance.services.workflow import mark_incomplete_sessions


class Command(BaseCommand):
    help = (
        "Reconcile attendance sessions whose schedule window has ended: sessions that checked "
        "in but missed required events are flagged Incomplete with informational reasons; published "
        "schedules with no check-in at all are marked Absent. Never creates events, never "
        "invents timestamps, and never overrides an approved leave, holiday or rest day."
    )

    def add_arguments(self, parser: CommandParser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview how many sessions would be flagged without writing to the database.",
        )
        parser.add_argument(
            "--date",
            help="Reconcile one work date (YYYY-MM-DD). With no date bounds, all eligible work dates are considered.",
        )
        parser.add_argument(
            "--start-date",
            help="First work date (inclusive) for catch-up reconciliation (YYYY-MM-DD).",
        )
        parser.add_argument(
            "--end-date",
            help="Last work date (inclusive) for catch-up reconciliation (YYYY-MM-DD).",
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run"))
        date_str = options.get("date")
        start_date_str = options.get("start_date")
        end_date_str = options.get("end_date")

        try:
            single_date = date.fromisoformat(date_str) if date_str else None
            start_date = date.fromisoformat(start_date_str) if start_date_str else single_date
            end_date = date.fromisoformat(end_date_str) if end_date_str else single_date
        except ValueError as exc:
            raise CommandError("Use YYYY-MM-DD for work dates.") from exc
        if start_date and end_date and start_date > end_date:
            raise CommandError("Start work date must be on or before end work date.")

        now = timezone.now()
        started = monotonic()
        self.stdout.write(
            f"{now.isoformat()} attendance finalization started "
            f"(work dates {start_date or 'unbounded'} through {end_date or 'unbounded'}, dry run={dry_run})."
        )
        flagged = mark_incomplete_sessions(
            now=now,
            dry_run=dry_run,
            start_date=start_date,
            end_date=end_date,
        )
        verb = "would be" if dry_run else "were"
        kind = "session(s)" if flagged != 1 else "session"
        if dry_run:
            self.stdout.write(
                self.style.WARNING(f"{flagged} {kind} {verb} flagged (dry run, no writes).")
            )
        else:
            self.stdout.write(self.style.SUCCESS(f"{flagged} {kind} {verb} flagged."))
        self.stdout.write(f"Attendance finalization completed in {monotonic() - started:.2f}s.")
