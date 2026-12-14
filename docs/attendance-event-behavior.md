# Attendance event behavior

| Case | Current behavior | Proposed behavior |
| --- | --- | --- |
| Open session | Missing events can look incomplete before closing. At scheduled end the default scan can skip breaks. | Show In Progress and keep the next sequential event as the default. Offer a separately confirmed checkout. |
| Missing required events | Closing flags missing events for HR review. | Explicit checkout or closing records Incomplete and identifies each missing event. Newly recorded missing-event cases are informational. Existing pending reviews and decisions stay intact. |
| Working duration | Missing events yield a stored zero and suppress early departure. | Show confirmed work intervals and whether a final total is available. Report early departure independently. Calculate shortfall or excess only with a valid total. |
| Expected duration | The schedule calculates net minutes from its stored interval and planned break, with a legacy shift-break fallback. | Use that net duration and exclude only the actual recorded break from actual work. |
| Presence and lateness | Present counts check-ins, while Late often counts a single stored status. | Keep Present as the check-in count and expose Late, Early Departure, Incomplete and request attribution as distinct indicators. |
| Closing | Shared policy bounds recording and finalization. Some contradictory evidence is logged and skipped. | Keep the same deadline and work date. Flag conflicting evidence without converting it to Absent. |
| Historical records | Existing approvals, decisions, review states and summary-only records. | Preserve existing decisions, corrections, and historical pending reviews. No data migration or retrospective recalculation. |
| Leave and Business Trip | Processed Leave and optional Business Trip are exempt from automatic absence. | Preserve both exemptions from ordinary missing-event classification and absence. |

## Manual acceptance

1. On synthetic data, open desktop kiosk and mobile attendance. Confirm the normal button follows the four-event order. Cancel Final Check Out and verify the browser sends nothing. Repeat during an unfinished break, confirm, and verify that checkout closes the session and names Break In as missing.
2. Compare a late full-duration shift, an early checkout with complete breaks, and a long break with on-time checkout. Verify the Late and Early Departure indicators, expected minutes, and shortfall or excess. Confirm that approved overtime is unchanged.
3. Before closing, check the open session in the employee dashboard and attendance history. Run bounded finalization at closing and again afterward. Confirm one genuine no-show becomes Absent, open worked shifts with missing events become Incomplete, and the second run makes zero changes. Verify overnight work remains under its start date.
4. Check an optional Business Trip, processed Leave, a historical pending review, and an approved correction. Confirm their attribution or review decision and existing evidence. Compare management cards, history filters, report links, CSV, and XLSX within the same branch and work-date range.

## Release and activation

This change adds no migration. Release it with the existing local attendance migrations through `attendance.0016_business_trip_attendance_attribution`, including its dependency on `employee_requests.0015_workflow_routing_blocks`. Review the target migration plan and preserve existing review decisions and stored attendance. Historical rows receive no backfill. For new ordinary late sessions, the existing late review is created on complete checkout, while a missing-event outcome creates no review.

Once the first operational work date is approved, confirm the task identity, interpreter, settings, and database match the web application. Review the pending migrations and obtain authorization to apply them before activation. Run a bounded dry run from the approved date and check the diagnostics. Update the existing disabled task using the action in the finalization runbook, with StartWhenAvailable, IgnoreNew, and the fixed approved lower bound. Confirm a native run and its database and log results after enabling it.
