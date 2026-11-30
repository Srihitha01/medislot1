# MediSlot ZIP review — 30 November 2026

## Review scope and evidence
Reviewed the source files, patient dashboard, API Lambda, workflow handlers, CloudFormation templates, database schema/migrations, GitHub Actions workflow, and Milestone 6 notes in this archive. Python source compilation completed successfully with `python -m compileall -q src scripts`. GitHub Actions YAML parsed successfully. The network template had a leading standalone scalar before `AWSTemplateFormatVersion`; that invalid line has been removed in this reviewed package.

The full pytest suite could not be collected in this environment because required packages are not installed and outbound package installation is unavailable. Collection also showed an environment-dependent integration test (`scripts/test_booking_concurrency.py`) requires `MEDISLOT_API_BASE_URL`. No test pass claim is made.

## Changes made in this reviewed ZIP

1. Removed `scripts/bootstrap-iam.ps1` and `scripts/bootstrap-iam.sh`, as requested by the project deployment convention. GitHub Actions and `cloudformation/iam-stack.yaml` remain the deployment path.
2. Fixed the malformed first line in `cloudformation/network-stack.yaml`.
3. Kept the GitHub Actions OIDC role reference as `${{ secrets.AWS_ROLE_ARN }}`; no `vars.AWS_ROLE_ARN` references remain.
4. Kept the notification handler free of `sns.set_subscription_attributes()` and the workflow IAM role free of `sns:SetSubscriptionAttributes`.
5. The patient appointment-list SQL now includes `doctorId`, `slotId`, `consultationTypeId`, and `rescheduleCount`, which the dashboard reschedule control requires.

## Critical functional gaps found — not silently represented as fixed

### A. Reschedule is not wired end-to-end in the API router
The patient dashboard sends `PATCH /appointments/{appointmentId}` with `targetSlotId` and `Idempotency-Key`. In `src/api/app.py`, the router shown in this archive has no matching PATCH route to start the Step Functions state machine. The CloudFormation workflow stack defines the state machine, but the API route and API Lambda configuration/permissions are not connected in the reviewed source. Therefore the button may render, but the action cannot be assumed to work until the API route is implemented and wired to the state machine ARN with `states:StartExecution` permission.

### B. Patient waitlist dashboard routes do not match API routes
The patient dashboard currently calls:
- `POST /slots/{slotId}/waitlist`
- `GET /patients/me/waitlists`
- `DELETE /slots/{slotId}/waitlist`
- `POST /waitlist-offers/{offerId}/accept`

The API router in `src/api/app.py` currently implements:
- `POST /waitlist` (expects `{ "slotId": "..." }` in the body)
- `GET /waitlist`
- `DELETE /waitlist/{slotId}`

The reviewed API router does not contain a waitlist-offer acceptance route. `_my_waitlist()` returns waitlist-table entries and count only; it does not join hold-offer data to provide `offerId` / `offerExpiresAt`. Consequently, the dashboard's join/list/leave/accept flow is not currently compatible with the API implementation. This requires a coordinated API + dashboard implementation, not just a URL edit.

### C. Milestone 6 implementation notes overstate what the current API router exposes
`MILESTONE6_IMPLEMENTATION.md` describes the PATCH reschedule route, REST-style waitlist routes, and offer-acceptance endpoint as implemented. Those routes are not present in the API router in this ZIP. Treat the source code as the current implementation truth until those routes are added and tested.

### D. Notification implementation
The notification handler now supports patient notifications and doctor notifications for appointment lifecycle events. It expects `DOCTOR_NOTIFICATIONS_TOPIC_ARN`; the workflow stack creates and passes this topic to the notification consumer. Patient email subscriptions are created as needed and require recipient confirmation in SNS. Doctor email subscriptions also require confirmation. In-app inserts are patient-only in the current handler; doctor email notification does not create a corresponding doctor in-app notification row.

Dispatch log claims and SNS publish are not a transactional exactly-once operation. A crash after SNS accepts a publish but before the dispatch row becomes SENT can cause a later retry to publish again. The implementation notes correctly describe this as at-least-once / duplicate-suppressed behavior, not mathematical exactly-once email delivery.

### E. Event rule count differs from the eight-event requirement
The current `NotificationEventsRule` includes nine detail types because `ConsultationCompleted` is included in addition to the eight Milestone 6 events listed in the implementation notes. Confirm the mentor's Frozen Rule Set and remove/add events consistently in the event rule, handlers, and tests.

## Verification summary

- Python compileall: PASS.
- GitHub Actions workflow YAML syntax: PASS.
- All CloudFormation YAML files: syntax parse PASS (intrinsic tags preserved as YAML tags); `cfn-lint` semantic validation was not run in this environment.
- pytest: NOT RUN TO COMPLETION — collection blocked by unavailable dependencies; see command output in the review conversation.
- AWS deployment / live integration: NOT VERIFIED.

## Recommended next implementation step
Implement and test the missing API routes as a single coordinated change: reschedule PATCH → Step Functions; waitlist REST routes → existing DynamoDB operations; offer acceptance → ownership/expiry validation + appointment creation + atomic hold conversion + outbox event; and return active offers in `GET /patients/me/waitlists`. Then update dashboard calls to exactly match those contracts and add API contract tests for every route.
