from datetime import date, timedelta
from time import monotonic
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from attendance.services.workflow import mark_incomplete_sessions


def rolling_window(now, zone, limit, missed, maximum_minutes):
    """Cover the overnight end date plus midnight or elapsed-minute closing."""
    try:
        today = timezone.localdate(now, timezone=ZoneInfo(zone))
        # One day for overnight work, one for midnight. Round grace up.
        # Include an extra day for DST offset changes outside fixed-offset Dili.
        grace_days = (maximum_minutes + 1439) // 1440
        days = 2 + max(1, grace_days) + missed + int(zone != "Asia/Dili")
        if missed < 0 or days > limit:
            raise CommandError(f"Rolling window requires {days} dates and nonnegative missed days.")
        return today - timedelta(days=days - 1), today
    except (ValueError, OverflowError, ZoneInfoNotFoundError) as exc:
        raise CommandError("Invalid rolling timezone or date range.") from exc


class Command(BaseCommand):
    help = (
        "Reconcile attendance sessions whose schedule window has ended: sessions that checked "
        "in but missed required events are flagged Incomplete with informational reasons; published "
        "schedules with no check-in at all are marked Absent. Never creates events, never "
        "invents timestamps, and never overrides an approved leave, holiday or rest day."
    )

    def add_arguments(self, parser: CommandParser):
        parser.add_argument("--rolling-days", type=int)
        parser.add_argument("--missed-days", type=int, default=0)
        parser.add_argument("--window-timezone", default="Asia/Dili")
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
        if options["rolling_days"] is not None:
            from django.db.models import Max
            from attendance.models import AttendancePolicy
            from organization.models import Office

            if start_date or end_date:
                raise CommandError("Rolling and explicit work dates cannot be combined.")
            # Include retained policies linked to historical open sessions.
            minutes = AttendancePolicy.objects.aggregate(maximum=Max("closing_after_end_minutes"))["maximum"] or 0
            zones = set(Office.objects.order_by().values_list("timezone", flat=True).distinct())
            zones.add(options["window_timezone"])
            windows = [
                rolling_window(now, zone or options["window_timezone"], options["rolling_days"],
                               options["missed_days"], minutes)
                for zone in zones
            ]
            start_date = min(start for start, _ in windows)
            end_date = max(end for _, end in windows)
            if (end_date - start_date).days + 1 > options["rolling_days"]:
                raise CommandError("Combined office time zones exceed the approved rolling window.")
        elif options["missed_days"]:
            raise CommandError("Missed days require rolling mode.")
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
