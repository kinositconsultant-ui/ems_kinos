"""Run the local attendance finalizer and retain its output and exit status."""
import argparse
import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--rolling-days", type=int, help="Approved maximum number of inclusive work dates.")
    parser.add_argument("--missed-days", type=int, help="Extra missed-run coverage for rolling mode.")
    parser.add_argument("--timezone", default="Asia/Dili")
    mode.add_argument("--start-date", type=date.fromisoformat,
                      help="First authorized work date (YYYY-MM-DD).")
    parser.add_argument("--end-date", type=date.fromisoformat)
    parser.add_argument("--isolated-test-root", type=Path, help="Directory containing a migrated isolated database.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if args.rolling_days is not None:
        if args.rolling_days < 1 or args.end_date or (args.missed_days or 0) < 0:
            parser.error("Use positive rolling days, nonnegative missed days and no fixed dates.")
        bounds = ["--rolling-days", str(args.rolling_days), "--missed-days", str(args.missed_days or 0),
                  "--window-timezone", args.timezone]
    else:
        if not args.end_date or args.end_date < args.start_date or args.missed_days is not None:
            parser.error("Provide both fixed dates in chronological order without missed days.")
        bounds = ["--start-date", args.start_date.isoformat(), "--end-date", args.end_date.isoformat()]

    project = Path(__file__).resolve().parent.parent
    environment = os.environ.copy()
    settings = environment.get("DJANGO_SETTINGS_MODULE") or "config.settings"
    database_path = "configured"
    log_dir = project / "logs"
    if args.isolated_test_root is not None:
        log_dir = args.isolated_test_root.resolve()
        database_path = log_dir / "unmigrated.sqlite3"
        if not database_path.is_file():
            parser.error("Migrate the isolated test database before invoking the finalizer.")
        environment["ATTENDANCE_TEST_ROOT"] = str(log_dir)
        settings = "config.isolated_test_settings"

    log_dir.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable, "-B", "-u", "manage.py", "mark_incomplete_attendance",
        f"--settings={settings}", *bounds,
    ]
    if args.dry_run:
        command.append("--dry-run")

    with (log_dir / "attendance_finalization.log").open("a", encoding="utf-8") as log:
        print(f"{datetime.now().astimezone().isoformat()} Starting attendance finalization ({settings}).",
              file=log)
        print(f"Interpreter: {sys.executable}; working directory: {project}; database: {database_path}; "
              f"bounds: {' '.join(bounds)}; dry run: {args.dry_run}.", file=log, flush=True)
        try:
            result = subprocess.run(command, cwd=project, env=environment, stdout=log, stderr=subprocess.STDOUT)
        except OSError as exc:
            print(f"Unable to launch attendance finalization: {exc}\nExit code 1.", file=log)
            return 1
        print(f"{datetime.now().astimezone().isoformat()} Exit code {result.returncode}.", file=log)
        return result.returncode


if __name__ == "__main__":
    sys.exit(main())
