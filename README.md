# Attendance System

This Django application manages a single institution with multiple offices and departments. It includes employee assignments, attendance, requests, approvals, notifications, and audit logs. The apps and their migrations are already in this repository. The project uses Django's built-in `auth.User`.

## Local development on Windows

Use a separate checkout for a **new local database**. Run these commands from the directory containing `manage.py`. The dependency baseline is 64-bit CPython 3.14 on Windows. Use that interpreter to create the project's `.venv` and select it in your IDE. Confirm which interpreter a launcher or scheduled job uses before relying on the installed packages.

```powershell
python -VV
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
Copy-Item .env.example .env
```

Run the copy command only when `.env` is absent. Edit the ignored `.env` locally or supply the values in the process environment. Existing process values take precedence.

- `SECRET_KEY` is required for Django startup. Generate a local value with Django's `get_random_secret_key()`.
- `FACE_TEMPLATE_ENCRYPTION_KEY` is required for face-template encryption and decryption. For a fresh local database, generate a local Fernet key with `Fernet.generate_key()`. Preserve the corresponding key for any existing enrolled templates.

Use synthetic development data. Django uses `db.sqlite3` and `media/` in the checkout. Verify that the checkout has its own empty database and private local media storage before initializing it. Apply the migrations already supplied with the source.

```powershell
.\.venv\Scripts\python.exe manage.py check
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py createsuperuser
.\.venv\Scripts\python.exe manage.py runserver
```

Visit `http://localhost:8000/admin/` to configure the new database.

## Local face model setup

Run `.\.venv\Scripts\python.exe scripts/download_face_models.py` to provision YuNet and SFace in `models/face_recognition/`. See [model sources and attribution](models/face_recognition/README.md).

Liveness requires ONNX Runtime from `requirements.txt` and a separately provisioned `models/face_liveness/minifasnet_v2.onnx`. The downloader only provisions the two recognition files. The exact liveness ONNX export, its acquisition instructions, and its provenance are unresolved. Preserve local model files and backups outside Git.

## Production deployment

The setup above uses the development server and local SQLite database. Production requires separate validation of the target OS, architecture, Python wheels and system libraries, settings, HTTPS, database and media storage, backups, scheduled jobs, model provenance, and face liveness before use. A clean installation was verified on Windows x64 with CPython 3.14.8. Target hosting compatibility remains unverified.

## First setup order in Django Admin

1. Create the single `InstitutionProfile` record.
2. Create the headquarters office, then branch offices. Choose `parent_office` to show their reporting hierarchy.
3. Create departments for each office.
4. Create positions, select their office/department, and set `reports_to_position` according to the institution's actual organizational chart.
5. Create Users and Employees.
6. Assign each employee to a Position with an `EmployeeAssignment` and set the correct dates.
7. Create Django Groups for model permissions. Office scope also depends on the relevant view and role-specific scope rules.
8. Configure shifts and attendance policies, then create schedules.

## Important implementation notes

- Model `clean()` methods are validation helpers; calling `.save()` directly does not automatically execute `full_clean()`. Services/forms should run validation, and database constraints should protect rules that can be expressed at the database level.
- Django Groups grant model permissions. Office scope is enforced by the relevant views and helpers in `core/permissions.py`, including branch HR office resolution. A Group by itself does not restrict data to one branch.
- Create a Group called `direktur_utama` with view/report permissions only. Do not give it request approval or request-processing permissions. The request-processing service/view must explicitly reject this Group even if someone attempts to call the endpoint directly. This rule is not fully enforced by database models alone.
- `AttendanceEvent` is intended as a controlled event log. Create it only through a backend service after a successful, trusted verification or an approved correction. The model's `clean()` is not a substitute for checking that service flow.
- `FaceTemplate` stores an encrypted template or an external provider reference; do not store raw face images by default. The face-recognition engine and the experimental MiniFASNetV2 liveness provider are separate integrations; the liveness provider is uncalibrated, must be security-tested, and must never be treated as a certified presentation-attack defence.
- In production, review file-upload security, biometric consent/retention, backups, encryption/key management, audit-log protection, rate limiting, device authentication, and applicable Timor-Leste privacy/employment requirements.

## Application interfaces

- The Face Attendance Kiosk is available at `/attendance/kiosk/` (`attendance:kiosk`). A signed-in user needs attendance-view permissions and the required attendance mutation permissions; configure an active device, encrypted active face templates, the encryption key, a valid schedule, and an applicable attendance policy. The browser requests camera-only access over HTTPS or localhost, and sends a single temporary JPEG to the backend. YuNet/SFace matching determines the employee; the backend then records check-in or check-out against the matching schedule.
- Liveness/anti-spoofing is **mandatory for all face attendance**. Every face-based attendance check-in or event accepted through the existing face-recognition flow must pass liveness/PAD verification before it is recorded as a successful face attendance event. This includes kiosk face attendance and mobile face attendance. The `require_liveness` field on the `AttendancePolicy` model is enforced at the runtime level: a policy's `require_liveness` value of `False` does not allow face attendance to bypass PAD. MiniFASNetV2 ONNX provider (`attendance/services/face_liveness.py`) runs a single-frame presentation-attack check that follows the upstream Silent-Face-Anti-Spoofing pipeline: raw BGR values in `[0, 255]`, the upstream boundary-adjusted shifted 2.7x crop resized to 80x80, a stable softmax over the raw logits, and acceptance only when class `1` (the bona-fide class) is the highest-scoring class. It is an additional gate, not a certification: the detection threshold is a provisional development value, `production_validated` is reported as `false`, and the result must be calibrated on representative live faces, printed photos, and screen replays before it is relied upon. An `inconclusive` or missing PAD result is treated as unverified — face attendance is rejected, not silently permitted. Attendance events are never recorded as system-created after face matching when liveness is required; verification history records the actual PAD outcome.
- Today's Attendance and Attendance History show persisted attendance records through their schedule, assignment, employee, shift, and office relations. Today's Attendance supports date, office, employee, and attendance-status filters.
- The attendance pages provide read-only daily, monthly, office, and employee reports with date, office, employee, and status filters. The report view implements CSV and XLSX exports.
- The audit page is permission-gated and read-only. Its interface does not display before/after snapshots; the `audittrail.services.log_action()` helper filters sensitive snapshot keys, and request approval decisions are recorded in the same transaction as the decision.
- User accounts are listed and created in the custom account interface. Deactivation is available to superusers and preserves the User row and audit history; Django Admin deletion is disabled. Active Super Admins can create groups, rename groups, and assign or remove existing permissions through Users & Access → Groups & Permissions in the main application.
- Approval steps must be assigned to approvers by a separately defined workflow. Request creation intentionally does not guess approvers or create approval steps automatically.

## Safe removal and retention

- Institution profiles, employee assignments, attendance schedules/records/events, face verification logs/templates, request approvals/processed requests, notifications, and audit logs have no general-purpose Delete action. Existing schedule cancellation and face-template revocation are explicit, audited status changes; biometric ciphertext is retained on revoke and is not included in the audit snapshot.
- Unused Departments, Positions, Shifts, Attendance Devices, and Leave Types can be permanently deleted after an object-specific confirmation. Foreign-key references are checked and protected; used organization records, shifts, devices, and leave types must instead be deactivated. Offices are deletable only when no related or audit-history records refer to them. The singleton InstitutionProfile cannot be deleted.
- Employees and user accounts are deactivated rather than deleted. Pending requests can be cancelled only by their submitter before approval steps exist. Active attendance policies and holidays are deactivated so their historical context remains available.
- The project has no `UserRoleAssignment` model. Where a view uses `require_office_scoped_admin()`, that helper restricts the operation to superusers.

## Employee Request approval workflows

After applying the employee request migrations, use **Workflow Builder** to create and
publish a Default Leave workflow, a Business Trip workflow, or both. These defaults are
independent. A Leave Category override requires a Default Leave workflow. Save Draft
is available before either default exists. A request type with no workflow configured
uses its legacy route until explicitly disabled by a routing block.

For an empty configuration, `python manage.py bootstrap_request_workflows` is an optional
convenience that publishes the current Xefe review, Director approval, and Staff HR
processing route for both defaults. Existing null-version requests stay on the legacy path.

Active superusers can use **Requests & Approvals > Workflow Builder** to create or clone a
draft, configure steps and responsible roles, preview routing, and publish to the institution-wide
Leave default, Leave Category overrides, or Business Trip. Use **Save Draft** to keep step and applicability edits without activation. **Save & Publish**
validates the current editor values and opens a separate confirmation page. **Publish Workflow**
activates the selected assignments. The preview branch and department are optional samples. Published versions are frozen through the application.
Leave Category overrides take precedence over the Leave default. A request keeps the version and
placement captured at submission. A routing issue does not fall back to another workflow.

In the draft builder, choose a **Required Action** and a **Responsible Role** for each step.
The selected Django group's workflow access profile supplies the routing scope. A department
profile uses the requester's department within the submitted branch. An office profile uses
the submitted branch. The group supplies responsibility and the account's active employee
placement supplies location. The group reference survives a rename. An individual step
requires exactly one eligible employee. Eligible accounts for that employee share completion.

Use **Edit Workflow** to open the existing draft or start a draft from a published version.
A draft starts with the source version's current assignments. Assignments on other versions
are shown separately and stay in place unless selected for publication. **Save Draft** keeps
a proposed name in the draft. **Save & Publish** reviews the current values and applies the
name and selected assignments only on confirmation. **Save Name Only** changes the display
name immediately without validating or publishing the route. Published versions retain
their historical name.

**Delete Workflow** removes unused configuration, including published versions that no
request has used. **Delete Draft** removes only the selected draft from a workflow with
published versions. A workflow used by a request can be archived. Archive hides it from the
active list while its existing requests continue on their pinned versions. Deletion removes active assignments and blocks the affected request routes until they are
configured again. Deleting Default Leave leaves separately configured categories available.
A deleted category assignment stays blocked even if Default Leave exists. Use the separate
**Return categories to the default Leave workflow** action to restore that fallback. Archiving also removes the active assignments and blocks their routes until explicitly reconfigured.
Use **Archive Version** to retire just one published version and block its active routes.
**Restore Version** clears only that version's archived status. **Restore Workflow** clears
only the parent workflow's archived status. Restoration never assigns a route.

Use **Activate for New Requests** on an eligible published version to select request types
and categories, review their current owners, and confirm the new assignments. Activation
requires publication permission, clears only the selected routes' blocks, and leaves
previous versions intact. It is available only after restoring the parent and selected
version if either was archived. Draft versions must be published first.

The impact preview explains which records are affected, and a standalone audit survives
deletion. Name changes and archive use change workflow definition permission. Deletion uses the
applicable Django delete permission.

Published position mappings and older configured-group selectors retain their original routing.
When cloning a published version, save the draft with a responsible role on every step before
publishing. For the processing step, choose a role whose members also qualify under the existing
Staff HR processing rules.

Use **Users & Access > Groups & Permissions** to configure each operational group's workflow
access profile and permissions. Assign group memberships and authoritative employee links in
the existing user form. Current department and current office profiles are derived from a unique
active primary placement. Department scope takes precedence where memberships overlap. Read-only
takes precedence over mutation. An unconfigured group can contribute Django action permissions,
but the user needs an explicit scope from a configured profile to act on a role-based or mapped step. Existing
executive prohibitions still apply. These profiles affect Employee Request workflow authorization.

| Capability | Django permission or policy |
| --- | --- |
| Edit drafts | `employee_requests.manage_workflow_drafts` |
| Publish | `employee_requests.publish_workflows` |
| Reassign | `employee_requests.reassign_workflow_tasks` plus current authorized scope for delegated accounts |
| Review and Forward on a role-based or mapped step | `view_requestapproval` and `forward_workflow_step` |
| Approve or Reject on a role-based or mapped step | `view_requestapproval` and `decide_workflow_step` |
| Staff HR processing | Existing Staff HR role, branch and placement checks, plus `view_employeerequest` and `change_employeerequest` |

All permissions in the table belong to `employee_requests`. The default compatibility selectors
continue to resolve Xefe and Director through the existing exact-name groups and approval permissions.
Staff HR processing retains its established role checks. Mapped review and approval steps use
the configured position, current eligible employee, explicit workflow access profile, and effective
permissions. Memberships, grants, and active task assignments are checked independently. No new
workflow permissions are automatically granted to operational groups.

For manual acceptance in a test environment, bootstrap, submit a Leave and a Business Trip,
and complete their default routes. Publish a category override using a newly configured group, then submit a matching Leave and verify its direct approval and Staff HR processing.
Revoke the action permission in an open reviewer session and check the inbox and direct action
endpoint. Reassign a blocked task from its request detail, publish a replacement version, and
verify the earlier request keeps its route. For row-lock verification, run the configurable workflow
tests with Django configured for a disposable PostgreSQL test database.

The supported actions are forwarding, approving or rejecting, and existing Staff HR processing.
Parallel approvals, arbitrary conditions, branch-specific applicability, and new attendance side
effects require additional backend implementation.
