# Privacy, deletion and retention operations

Analysis source/context and validated results live in `analysis_private_content` as binary,
versioned AES-256-GCM envelopes. HKDF derives independent source and result keys from
`CONTENT_ENCRYPTION_KEY`; every write uses a fresh nonce. New writes leave legacy plaintext null.

Source expiry is set when source is submitted (30 days by default). Completed encrypted reports do
not automatically expire. Analysis deletion clears all content in every state. Account deletion
removes Telegram/profile identity, analysis content and active checkout secrets while retaining an
internal UUID for financial reconciliation. The temporary Stars exception is described below.

## Telegram account deletion

The private confirmation button is valid for five minutes for one account UUID. It contains
a random token. The account binding and deadline stay in the encrypted Telegram state.
Opening the confirmation ends any unfinished input. After cancellation the next text cannot
be saved as an edit to a previously selected memory item or used as a paid question.
The next prompt replaces the token. Leaving the screen, cancelling or restarting invalidates
it, even when the navigation request is rate limited. Legacy buttons cannot confirm deletion.
The existing per-user event lock serializes two simultaneous taps.

The deletion service removes personal content. The financial history stays with the old
account and unused sessions do not transfer on a new `/start`. A local subscription status
alone cannot confirm that an external provider has stopped recurring payments. Tell users
to verify renewal before deletion and to check the original provider afterwards. A prompt
from before this notice is invalid even if its five minutes have not elapsed.

For an existing Telegram Stars subscription only, the deletion transaction may temporarily
store the original Telegram user ID in a separate encrypted envelope. It is bound to the
task, deleted account UUID, subscription and original charge. Only the billing worker
uses it to stop renewal. It cannot be used to send messages, identify a new account or
restore access. Dispatch is allowed for up to 24 hours. Confirmation or handoff to manual
review clears the envelope immediately. Maintenance also clears expired envelopes, even
with payment processing disabled. Physical removal can lag the deadline if workers are
down. Alert on overdue cleanup. The retained task contains financial references,
provider, timing and status fields. Never record routing values in logs or analytics.

See [payment operations](payment-operations-runbook.md#deleted-accounts-and-automatic-renewal)
for the read-only report and manual reconciliation of older subscriptions in #264.

## Reading source expiry

`RAW_CONTENT_RETENTION_DAYS` sets a deadline at draft creation. Once it passes,
generation retries and memory extraction cannot read the original question or context, even
if maintenance is late. The maintenance worker and `app.cli.retention_cleanup` share one
bounded batch across legacy analyses, reading sources, follow-up sessions and pending
personal questions, in that order. They clear expired reading
questions, contexts, their format versions and the deadline. A row with no deadline is
skipped. The full deletion marker stays reserved for explicit deletion.

Expiry preserves the encrypted result, cards, history, story links, paid access and ledger.
It does not redact saved answers, erase separately consented memories or delete Telegram
messages. A stored preview can still be unlocked and a paid reading reopened.

**Before rollout**, count overdue rows with a source in `reading_private_content` and check
the worker schedule and batch capacity. The first maintenance cycle can irreversibly erase
previously overdue sources. A code rollback cannot recover them. Rehearse
`python -m app.cli.retention_cleanup --dry-run --batch-size 100` on staging with the new
code. The counts cover one combined batch. Verify that the overdue
count falls and that a synthetic paid result still opens without another debit.

## Pending personal questions

The private chat stores the pending question inside encrypted Telegram state. The first
write fixes `draft_expires_at` using `RAW_CONTENT_RETENTION_DAYS` (default 30). Viewing
terms, changing buttons, confirming consent, choosing a forecast period or starting a
birth profile preserves that deadline. A different question gets its own deadline.
No separate copy of the question is stored. A completed submission has its own
reading retention policy as described above.

At the deadline the storage API stops returning the pending question and its controls,
even before a cleanup iteration. The worker and dry-run CLI use the remaining batch
budget and skip locked records. Cleanup removes the pending text, related controls
and incomplete birth fields attached to a routed question. It preserves unrelated
keys, other Telegram storage scopes, saved profiles, readings and paid rights.
An unreadable envelope stays intact, produces a warning without user data, and moves
behind other candidates for retry. Investigate the encryption configuration before
retrying a persistent warning.

Apply migration `20261229_41` before starting the new services. It adds two nullable
timestamps and a partial index without decrypting any questions. For previous rows
without a submission timestamp use the creation time of the private state as a
conservative bound. This can expire a recent question in an older record early.
Comparing `draft_checked_at` with `updated_at` also catches a previous worker writing
an unindexed question during rollout. A legacy candidate without a draft is checked
once per change. Dry run reports candidates examined, including those unrelated rows.
Only actual question removals count as cleared.

Check batch capacity, exercise the dry run on staging, and allow time for old rows to
drain. Monitor recurring unreadable-envelope warnings. Stop the new writers and worker
before a schema downgrade. Rolling back to an earlier binary loses expiry enforcement
and no rollback restores deleted content.

## Paid follow-up expiry

The bot stops accepting questions and replaying answers 24 hours after full access
opens. `readings.updated_at` records this transition. Reopening, linking a story and
asking questions leave this timestamp unchanged. Keep future edits to the reading
from extending this window. The source retention setting does not govern follow-ups.

The first available maintenance batch after expiry clears both encrypted fields in
`reading_followups`, including any saved dialogue. It invalidates unfinished claims,
keeps the completed question count and preserves the paid reading and ledger.
The empty row uses the existing `available` state. The expired reading still blocks
new questions. Explicit reading or account deletion removes the row immediately.

By default the worker runs every 300 seconds with a shared budget of 100 rows.
Locks, a backlog or downtime can delay physical cleanup. The CLI dry run includes
past-due follow-ups in the same counts. The first sweep also covers old sessions.
Rolling back code cannot recover cleared text. Messages already sent to Telegram
are outside this cleanup.

## Processing outside the service

The configured language model receives the prompt for each generation. For follow-ups
this includes the question and validated reading. A one-question opt-in also includes
up to two previous turns from that same paid session in the generation and any repair.
This does not enable long-term memory. With an external provider, that text
leaves the service. Encryption at rest and local expiry apply to our database.

### Birth-place lookup

What leaves, and only when `GEOCODING_PROVIDER=opencage`:

| Sent | Never sent |
|---|---|
| The place string the user typed | Telegram or internal user id |
| | Birth date or birth time |
| | Any reading, question or memory content |

Controls:

- **Consent first.** The consent screen names the external lookup before the first birth
  field is asked. Declining ends the flow; no birth field is collected.
- **`GEOCODING_PROVIDER=stub`** resolves from a bundled offline table and makes no network
  call at all. It is the default and the only provider used by tests and CI.
- **`no_record=1`** is sent on every OpenCage request, asking the provider not to retain
  the query.
- **No logging.** The adapter, the lookup service and the handlers never log the query,
  the resolved label or the coordinates. Geocoding errors carry no part of the query, and
  `test_geocoding_errors_never_repeat_the_users_query` freezes that.
- **Deletion unchanged.** Revoking birth-profile consent purges the stored ciphertext and
  the profile row in the same transaction; the astrologer's "Удалить данные рождения"
  button performs exactly that revoke.

Switching provider is a privacy-relevant change: it must be an explicit deployment
decision, not a default.


## Retained financial matrix

Immutable credit transactions are never deleted or rewritten. Provider/order identifiers,
product/version, amount, currency, safe status/error codes and timestamps remain for internal
reconciliation. Receipt contact and checkout URL are cleared. This is a minimization decision, not a
claim about universal statutory retention.

New purchase ledger rows retain `external_payment_provider` together with the raw
`external_payment_id`; uniqueness is enforced on that pair. This preserves provider-native payment
IDs for reconciliation without incorrectly treating identifiers issued by different providers as the
same payment. Pre-migration immutable rows keep a null provider and remain valid without rewriting.

## Rollout and scheduling

1. Run `alembic upgrade head`.
2. Deploy encrypted-writing code.
3. Dry-run and then run `python -m app.cli.backfill_private_content`.
4. Verify count-only queries show zero non-null legacy content columns.
5. Schedule `python -m app.cli.retention_cleanup --batch-size 100` in cron or a managed scheduler.

Both commands use bounded batches and `FOR UPDATE SKIP LOCKED`. Keep keys in a secret manager. V1
supports future format migration, but rotation currently requires controlled re-encryption. Deleted
content and identity cannot be recovered.

## Transaction lock order

Privacy and billing mutations use one database lock order: `User`, `PaymentOrder`, `BillingJob`,
`ProviderWebhookEvent`, `Analysis`, `AnalysisPrivateContent`, then outbox/ledger rows. Discovery reads
are non-authoritative; every claim and privacy state is revalidated after its row is locked. Provider
network calls remain outside these transactions.
