# Attendance closing and scheduled finalization

Verification and finalization share the closing deadline. A numeric policy closes at scheduled end plus the configured minutes, including zero. A linked attendance policy takes precedence for an existing session. Otherwise selection uses the schedule work date and prefers office-and-shift policy, then office policy, then the institution default. Use a future effective start for a change that should apply to future work dates only.

Existing legacy end-of-day policies close at midnight following the scheduled end date in the shift office timezone. Overnight schedules keep their original work date. Verification rejects punches at the closing instant. From that instant, the finalizer can mark an eligible no-show Absent or flag a checked-in unfinished session Incomplete. Conflicting punch evidence is flagged Incomplete with informational reasons. Missing or ambiguous policies are skipped and logged for configuration follow-up.

## Windows local setup

The intended local checkout is `D:\company_projects\attendance_system`. The launcher uses the interpreter that starts it and runs from its own checkout. It uses `config.settings`, which selects the checkout's `db.sqlite3`. Confirm that the web server uses that settings module and database. Configure the task identity with the same application environment. The launcher appends timestamps, interpreter, working directory, start date, command output and exit codes to `logs\attendance_finalization.log`.

Inspect the existing task before preparing a change.

```powershell
$task = Get-ScheduledTask -TaskName 'AttendanceSystem-AttendanceFinalization'
$task | Select-Object TaskName, TaskPath, State
$task.Actions | Format-List Execute, Arguments, WorkingDirectory
$task.Triggers | Format-List *
$task.Settings | Select-Object Enabled, StartWhenAvailable, MultipleInstances
$task | Get-ScheduledTaskInfo | Format-List *
```

The following prepares an action, a configurable polling trigger, and task settings in memory. Replace the placeholder with the first approved work date to reconcile. A fixed lower bound lets the next successful run recover missed dates without admitting earlier records. The polling interval controls how often deadlines are checked. The attendance policy controls when each shift closes.

```powershell
$project = 'D:\company_projects\attendance_system'
$firstWorkDate = '<approved YYYY-MM-DD>'
$pollMinutes = 15
$python = 'D:\company_projects\attendance_system\.venv\Scripts\python.exe'
$runner = Join-Path $project 'scripts\run_attendance_finalization.py'
$action = New-ScheduledTaskAction `
    -Execute $python `
    -Argument ('-B "{0}" --start-date {1}' -f $runner, $firstWorkDate) `
    -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) `
    -RepetitionInterval (New-TimeSpan -Minutes $pollMinutes)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew
```

Before operational activation, review the migration plan and effective policies. Dry-run the approved date bounds and review the count and diagnostics. After approval, update the existing task under the approved account to avoid two jobs against the same database. Verify the task account can execute the runner and write the log. After activation, check the last run result and matching log entry together.

For an isolated invocation, migrate with `--settings=config.isolated_test_settings` and `ATTENDANCE_TEST_ROOT` pointing to a new folder, seed synthetic schedules, then supply that folder as `--isolated-test-root` to the runner. The isolated runner writes its log to that folder. `--dry-run` counts candidates without writing.

For native scheduler acceptance, use a distinct task name and pass `--isolated-test-root` with the synthetic database directory. Verify the native last-run result, matching launcher log, and synthetic records together. A manual launcher run verifies the action and log only.

## Hosting scheduler

Configure a separate recurring job using the hosting provider's scheduler. Use the deployed Python interpreter, checkout, and the same settings and database as the deployed web server. Run `manage.py mark_incomplete_attendance --start-date <approved YYYY-MM-DD>` with that environment, capture stdout, stderr, and exit status, and configure the scheduler to prevent overlapping runs. Apply the migration before activation. Schedule jobs per database.

For authorized recovery over a bounded interval, the management command accepts `--date` or inclusive `--start-date` and `--end-date`. Preview the same bounds with `--dry-run`. Omitting all bounds considers every eligible ended schedule.


## Business Trip attendance

Before using the updated application or finalizer against an existing database,
review the migration plan and apply pending migrations through Django in that
environment. The Business Trip migration is
`attendance.0016_business_trip_attendance_attribution` and depends on
`attendance.0015_remove_attendancepolicy_absent_after_minutes` and
`employee_requests.0015_workflow_routing_blocks`. It adds a nullable
request link. Previously processed trips are kept as historical requests and
receive no attendance attribution through the migration.

On a synthetic database, approve a full-day Business Trip and verify that
approval alone leaves the schedule and attendance alone. As authorized Staff HR,
open **Review schedule processing** and check the covered schedules, any overnight
end time, and the excluded dates. Confirm twice and check that only one processing
audit exists. Use a trip with published schedules on at least two days so one can
be left unpunched and the other can be used for mobile attendance. Compare the
Business Trip filter in Attendance History, the Duty filter in Employee Schedules,
and the daily, monthly and employee reports and exports. In the aggregate reports
the Business Trip total counts covered schedules. Presence and work minutes use
the actual attendance recorded on those schedules.

Use an authorized account with enrolled identity, browser camera and GPS access
on an HTTPS origin or localhost for a physical mobile retest. In the
synthetic database, run the finalizer only for the test dates after their
configured closing time. Confirm that the unpunched trip remains Business Trip
and any recorded timestamps, lateness, and completeness are still visible.
