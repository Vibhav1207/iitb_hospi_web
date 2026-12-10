# Amazon SES allocation email

The existing embedded worker sends allocation notices through the same PostgreSQL outbox in both transport modes. SMTP remains the default. Selecting SES uses the SES v2 SendEmail API exclusively. Existing group-leader selection, allocation event keys, and email text apply.

## Render settings

| Variable | SES value |
| --- | --- |
| `ALLOCATION_EMAIL_PROVIDER` | `ses` |
| `AWS_ACCESS_KEY_ID` | AWS API access key ID from the approved credential store |
| `AWS_SECRET_ACCESS_KEY` | AWS API secret access key from the approved credential store |
| `AWS_REGION` | Region containing the verified sender identity and SES production access |
| `SENDER_EMAIL` | Verified sender email or address under a verified domain |
| `SENDER_DISPLAY_NAME` | Event sender display name. Defaults to Techfest Hospitality |
| `ALLOCATION_EMAIL_WORKER` | `embedded` |
| `SES_MAX_PER_SECOND` | `1` by default. Keep at or below the available sending rate |
| `DATABASE_URL` | Existing PostgreSQL connection string |
| `AWS_SESSION_TOKEN` | Also set when using temporary AWS credentials |

Boto3 uses its standard credential chain. SES mode requires no SMTP settings. Missing sender or region leaves email disabled without blocking allocations. Invalid AWS credentials back off the worker while preserving pending work. SMTP mode continues to read its existing settings. Logs contain event identifiers and sanitized failure categories.

## IAM and SES

Grant the runtime identity `ses:SendEmail` scoped to the verified identity ARN, for example `arn:aws:ses:<region>:<account>:identity/<verified-domain-or-email>`. The worker does not request SES administration, IAM, or quota-read permissions. Verify the sender and request SES production access in the configured region before sending to the participant list. The sandbox has a 200-recipient rolling 24-hour allowance and allows only verified recipients and simulator addresses. Account quotas apply per region and count all sends from the account. Allow 7,000 recipients plus headroom and about 1 hour 57 minutes at one submission per second before delays and retries. [IAM authorization reference](https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonses.html) · [Production access](https://docs.aws.amazon.com/ses/latest/dg/request-production-access.html) · [Sending quotas](https://docs.aws.amazon.com/ses/latest/dg/manage-sending-quotas.html)

## Deployment after approval

1. Install the updated requirements, including boto3. Apply `migrate_allocation_email_ses.sql` after the existing allocation email outbox migration. It adds one nullable acceptance ID column. SES claims fail before contacting AWS if the column is absent.
2. Configure Render and deploy with the existing start command. The current embedded worker sends asynchronously and uses its existing PostgreSQL rate gate across processes. No additional worker service is necessary.
3. Verify the region, identity, IAM scope, quotas and worker status. After separate approval, use an isolated test booking with an approved recipient or SES mailbox simulator. Check the stored acceptance ID and confirm normal counter response.
4. Keep the migration and queue on rollback. SMTP becomes active only through an explicit provider change or code rollback. Only pending work is eligible for submission.

## Acceptance and retries

The worker stores the SES `MessageId` and marks a job `sent` when SES accepts the call. This records provider acceptance. Mailbox delivery and later bounces are outside this worker. A timeout after acceptance, or a database failure before the acceptance update commits, can result in another external send after the claim expires. Duplicate allocation events remain deduplicated in PostgreSQL. SES v2 SendEmail has no idempotency token on this request. [SES v2 SendEmail](https://docs.aws.amazon.com/ses/latest/APIReference-V2/API_SendEmail.html)

Recognized permanent recipient failures end that job. Network and service failures use the existing bounded retry schedule. Throttling also cools down the shared gate. Credential, permission, unverified-identity and ambiguous rejection failures pause further submissions for five minutes at a time. Daily quota exhaustion pauses the shared gate for one hour at a time. All wait periods happen outside allotment transactions. The reusable SES client uses a 3-second connect timeout and 8-second read timeout, with SDK retries disabled so the outbox controls retries.

## Isolated verification

All 26 email tests passed with local PostgreSQL and mocked transport. The SES-focused rerun passed, including acceptance after throttling. The accelerated backlog test processed 7,000 mocked SES submissions in 113.01 seconds and confirmed 7,000 stored acceptance IDs. This run bypassed production-rate limits. No real email was sent.

In one local three-counter run, p95 across 24 allotments per condition was 59.5 ms with email disabled, 74.6 ms with mocked SES enabled, 86.2 ms with mocked SES unavailable and 72.3 ms with a 15-second mocked SES call in flight. These are local measurements, not Render production measurements.

The branch has a bulk allocation SQL draft and no runnable Allot All handler to exercise. The existing scan and Android API routes continue using their existing enqueue and duplicate-event behavior.
