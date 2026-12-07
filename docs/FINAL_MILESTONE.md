# Final milestone — implementation and acceptance

Base: medislot (8).zip. Existing seven stack templates only. No stack was created or deployed during preparation.

## Deployment
Use the existing main-branch GitHub Actions pipeline. Set repository/environment secret `OPERATIONS_EMAIL` to an operator-controlled address and variable `MONTHLY_BUDGET_USD` (default 100 USD). Confirm the SNS email subscription. The budget is conditional on the email being configured. Activate the user-defined Project cost allocation tag in Billing; activation and historical data availability are account-level prerequisites. The budget is project-wide across environments. Review IAM bootstrap permissions before deployment; the existing role must be able to update its own policies through the established bootstrap process. Do not bypass access controls.

The workflow stack now takes VPC/subnet/security-group IDs from network stack outputs instead of hardcoded IDs. If an unmanaged private-DNS States endpoint already exists, reconcile its ownership before deployment; do not delete an endpoint used by other workloads.

## Observability
Dev dashboard `medislot-operations`; other environments have suffixes. Eleven widgets. Six chosen alarm categories: API 5XX, Lambda errors, SQS dead letters, Step Functions failures/timeouts/aborts, RDS CPU, DynamoDB throttling. Thresholds are initial defaults, not measured SLOs. Operations SNS is separate from patient and doctor messaging. Business metrics are best-effort operational counters, not financial or exactly-once records. No artificial zero or success data is published. Exercise each event and verify dimensions in CloudWatch. Use alarm history and a confirmed operator subscription to prove delivery. Trace a successful booking, successful reschedule and a deliberately failed reschedule in an isolated test environment; verify compensation and data consistency. Active tracing is sampling-based and does not alone prove downstream subsegments or cross-service trace propagation.

## Evidence checklist
- Run `python scripts/operations_audit.py --region ap-south-1 --environment dev > operations-evidence.json` with an authorized audit identity. Review unsupported drift resources separately; IN_SYNC is not a guarantee for unsupported types.
- Doctor: profile, consultation types, availability, blackout, day/week schedule, per-slot patients, outcome and cancellation. Patient: profile, search, slots, booking, past/upcoming, waitlists/offers, refunds. Test direct cross-role URL and API access. Existing portal code retained; browser acceptance not performed.
- IAM: inspect inline and attached policies, including AWS-managed policies, and IAM Access Analyzer findings. Explicit KMS re-encryption actions replace the corresponding wildcard. Existing KMS account delegation and S3 deny policies contain wildcard actions; do not remove these blindly. CloudWatch metrics and X-Ray APIs need wildcard resource scope. Full least-privilege audit remains open.
- Backups: RDS retention increased to seven days; existing seven DynamoDB PITR configurations retained. Verify deployed settings.

## DR drill (isolated test resources only)
1. Record UTC start, source RDS latest restorable time and DynamoDB latest restorable times. Choose a common recovery point; separate services do not provide atomic cross-database snapshots.
2. Restore RDS to a new isolated instance using `aws rds restore-db-instance-to-point-in-time --source-db-instance-identifier <source> --target-db-instance-identifier <unique-dr-id> --use-latest-restorable-time --no-publicly-accessible --db-subnet-group-name <isolated-group> --vpc-security-group-ids <isolated-sg>`; wait for availability. Use an explicit common restore time instead of latest when testing cross-store consistency.
3. Restore each DynamoDB table to a unique temporary name using `aws dynamodb restore-table-to-point-in-time --source-table-name <source> --target-table-name <unique-dr-table> --use-latest-restorable-time`; wait for table existence and ACTIVE status. Use explicit restore time for common-point tests.
4. Verify row counts, appointment/slot capacity, waitlist offers, encryption, indexes and application read/write smoke tests. Do not point production traffic at the restored resources. Record finish UTC, measured RTO and data-loss/RPO observations. Delete only temporary drill resources after approval.
5. Record evidence, commands, actual times and any discrepancies. No drill has been executed here.

## Cost review
Main expected fixed costs: RDS, EC2, interface VPC endpoints and storage. Variable costs: Lambda, DynamoDB, API Gateway, CloudWatch custom metrics/alarms/logs, Step Functions, SNS and backups. Review Cost Explorer by Project and Environment, service and usage type; compare actual spend with budget. No actual billing data was available. HTTP-only public dashboard and single-AZ database are existing production blockers; TLS/domain and production availability requirements need explicit configuration.

## Teardown/redeploy
Do not tear down the live environment. Use an isolated account/environment with approved backups, check retained resources and nonempty S3 buckets, preserve the deployment identity/bootstrap, and delete dependent stacks in reverse dependency order. Run the pipeline from a clean checkout and verify all outputs and smoke tests. Existing pipeline is dev-oriented; fully automated destructive teardown is not implemented or verified. Retained KMS/S3/RDS resources and fixed names require a deliberate cleanup/import policy. No AWS resources were deleted, no commit/push/submission was performed.
