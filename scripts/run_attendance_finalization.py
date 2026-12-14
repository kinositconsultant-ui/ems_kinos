"""Run the local attendance finalizer and retain its output and exit status."""
import argparse
import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", required=True, type=date.fromisoformat,
                        help="First authorized work date (YYYY-MM-DD).")
    parser.add_argument("--isolated-test-root", type=Path, help="Directory containing a migrated isolated database.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    project = Path(__file__).resolve().parent.parent
    environment = os.environ.copy()
    settings = "config.settings"
    database_path = project / "db.sqlite3"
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
        f"--settings={settings}", "--start-date", args.start_date.isoformat(),
    ]
    if args.dry_run:
        command.append("--dry-run")

    with (log_dir / "attendance_finalization.log").open("a", encoding="utf-8") as log:
        print(f"{datetime.now().astimezone().isoformat()} Starting attendance finalization ({settings}).",
              file=log)
        print(f"Interpreter: {sys.executable}; working directory: {project}; database: {database_path}; "
              f"first work date: {args.start_date}; dry run: {args.dry_run}.", file=log, flush=True)
        try:
            result = subprocess.run(command, cwd=project, env=environment, stdout=log, stderr=subprocess.STDOUT)
        except OSError as exc:
            print(f"Unable to launch attendance finalization: {exc}\nExit code 1.", file=log)
            return 1
        print(f"{datetime.now().astimezone().isoformat()} Exit code {result.returncode}.", file=log)
        return result.returncode


if __name__ == "__main__":
    sys.exit(main())
