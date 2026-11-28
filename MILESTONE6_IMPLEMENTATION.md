# MediSlot Milestone 6 — Reschedule, Waitlist, Holds and Notifications

## Implementation added

- `PATCH /appointments/{appointmentId}` starts a Standard Step Functions execution. The request requires `targetSlotId` and an `Idempotency-Key` header.
- Reschedule validation enforces the two-reschedule maximum and the six-hour cutoff. The Step Functions task validates the cutoff and attempt count again before changing the RDS row. A per-appointment `reschedule_in_progress` / `reschedule_request_id` lock prevents a second saga or patient/doctor cancellation from racing the same appointment; the success and compensation paths clear that lock.
- Saga order: claim target capacity in DynamoDB (also incrementing `pendingReservations` as a drain guard) → update the existing appointment row in RDS → confirm the target claim and clear its pending-reservation guard → release the original DynamoDB seat → clear the appointment lock and persist success events in the RDS outbox. The pending-reservation guard makes doctor slot cancellation wait until the target appointment is visible in RDS.
- Failure compensation is visible in Step Functions history. A failed/ambiguous original-seat release runs `RestoreOriginalSeat` (safe no-op if the release did not commit), `RevertAppointment`, and `CompensateTarget`. If compensation itself fails, the execution ends in `RESCHEDULE_MANUAL_RECONCILIATION` rather than claiming success.
- Target claim, original release, restore and target compensation use DynamoDB transactions with idempotency markers in the existing idempotency table. A guarded `last_reschedule_id` migration makes retries of the same saga idempotent without allowing a second independent saga to release the original seat twice. Application appointment IDs remain MySQL `AUTO_INCREMENT` numeric IDs. No UUID generation is added.
- Waitlist routes: `POST /slots/{slotId}/waitlist`, `DELETE /slots/{slotId}/waitlist`, `GET /patients/me/waitlists`. Existing `/waitlist` aliases are retained.
- The five-active-waitlist limit is per patient. A new `WaitlistCountersTable` makes the increment and waitlist entry write atomic. Existing waitlist rows are preserved; counters are backfilled on first access.
- A freed seat is promoted by the separate waitlist SQS consumer. The slot item receives a single `heldOfferId`, `heldBucket`, and `holdExpiresAt` marker before the offer is created. The conditional update prevents two live offers for the same seat. A sparse `gsi-held-expiry` index also lets the expiry job recover an orphaned marker if a process stops between the hold and offer writes.
- Regular booking rejects an unexpired `heldOfferId`, and public availability subtracts the held seat from free capacity.
- `POST /waitlist-offers/{offerId}/accept` checks patient ownership and expiry, creates the appointment using a sequential numeric appointment ID, and atomically converts the hold to a booked DynamoDB seat. It writes booking and offer-accepted events to the RDS outbox.
- The expiry sweeper runs every minute, atomically expires the offer, releases the slot marker, updates the waitlist counter, emits `WaitlistOfferExpired`, and promotes the next waiting patient.
- The event outbox is stored in MySQL and drained to the custom EventBridge bus by a one-minute EventBridge Scheduler job. Outbox event IDs are numeric auto-increment values.
- EventBridge routes notification events to the notification SQS queue and `SlotSeatFreed` to the separate waitlist SQS queue. Each consumer has its own DLQ and Lambda event source mapping. In-app notifications carry the same dispatch key under a MySQL unique constraint, so an SQS retry cannot create duplicate in-app rows.
- The reminder dispatcher runs every five minutes and selects appointments in narrow 24-hour and 2-hour windows. The no-show sweeper runs every 15 minutes and marks confirmed/booked appointments `no_show` after the configured grace period (30 minutes by default). Per the existing event catalogue, no-show does not publish a notification event.
- Metrics published in namespace `MediSlot/Workflow`: `ReschedulesCompensated`, `WaitlistPromotions`, `OffersExpired`, `NotificationsDispatched`.

## Notification event names

The existing architecture document names five notification events. The Milestone 6 request asks for eight. This implementation routes:

1. `AppointmentBooked`
2. `AppointmentRescheduled`
3. `AppointmentCancelled`
4. `WaitlistOfferIssued`
5. `WaitlistOfferExpired`
6. `WaitlistOfferAccepted`
7. `AppointmentReminder24H`
8. `AppointmentReminder2H`

The final three are explicit Milestone 6 additions to the five names in the earlier repository catalogue. `SlotSeatFreed` remains a separate waitlist-processing event, not a patient notification.

Please confirm these three additions match the mentor's latest Frozen Rule Set. The repository's existing event catalogue does not list those three names, so they are explicitly identified as Milestone 6 additions rather than silently presented as previously frozen events.

## Delivery semantics — important limitation

EventBridge and SQS are at-least-once. The DynamoDB dispatch log uses the required key format `appointmentId#eventOrInterval#recipient`, conditional claims, leases, and SENT/FAILED states to suppress duplicates and allow failed dispatch attempts to retry. SNS Standard Topics do not provide a transaction with DynamoDB and do not guarantee exactly-once email delivery. A process crash after SNS accepts a publish but before the dispatch log is marked SENT can result in a later retry. Therefore the implementation provides idempotent dispatch claims and retry-safe suppression, not a mathematical exactly-once guarantee across SNS. This matches the existing architecture document's stated SNS limitation.

## Deployment

The GitHub Actions workflow now:

1. Validates `workflow-stack.yaml` with the other CloudFormation templates.
2. Installs workflow dependencies and runs the Milestone 6 tests.
3. Packages `src/workflows/handlers.py` with `src/workflows/requirements.txt` into an S3 Lambda artifact.
4. Deploys `medislot-workflows-dev` through an AWS CloudFormation Change Set after the API, network, and data stacks.

No SAM CLI commands or bootstrap IAM scripts are required. The existing AWS CLI / CloudFormation / GitHub Actions deployment path is retained. The workflow contains no GitHub `secrets.*` references: set `AWS_ROLE_ARN` as a repository variable (the ARN is not a secret), and the pipeline only verifies the already-provisioned SSM SecureString parameter versions; it does not upload database passwords or JWT secrets from GitHub.

## Tests

Mandatory CI tests are in `src/workflows/tests/test_milestone6_sagas.py`:

- **Test 3 — forced original-release failure:** claims the target, moves the one RDS appointment row, forces original release to fail in the `test` environment, restores/reverts/compensates, then asserts one active appointment remains on the original slot and target booked count returns to zero.
- **Test 4 — waitlist exclusivity:** one seat and three waiting patients; three promotion attempts must result in one live offer to the first patient, and the ordinary booking conditional write must reject the held seat. The live mentor checkpoint should additionally exercise simultaneous consumers against DynamoDB's conditional update.

Run locally from the repository root:

```bash
python -m pip install -r src/workflows/requirements.txt
python -m pip install pytest "moto[dynamodb,sns]>=5,<6"
PYTHONPATH=.:src/api pytest -q src/workflows/tests src/api/tests
```

The tests were run in the build environment: **35 passed** (32 existing API tests, the two mandatory Milestone 6 tests, and an additional five-waitlist-cap test). This is local unit-test evidence; it does not prove the CloudFormation stack has deployed or that live AWS integration has passed.

## Live mentor checkpoint still required

After the `dev` or `test` workflow stack is deployed:

1. Run a normal reschedule and inspect the Step Functions Standard execution history.
2. In the `test` environment, start a test execution with `testForceReleaseFailure: true`; verify `RestoreOriginalSeat`, `RevertAppointment`, and `CompensateTarget` ran and the patient still has exactly one active appointment.
3. Free a seat with three waitlisted patients; verify one live hold and that booking cannot claim the seat until the offer is accepted or expires.
4. Invoke the reminder dispatcher twice for the same 24-hour/2-hour window and verify the dispatch log suppresses duplicate dispatch keys.
5. Inspect both SQS DLQs, SNS subscriptions, EventBridge rules, scheduler invocations, and all four custom metrics.

The package is not to be marked production/mentor-checkpoint complete until those live AWS checks pass.
