# Payment operations runbook

Keep `BILLING_ENABLED`, `YOOKASSA_ENABLED`, `STRIPE_ENABLED`, and `TELEGRAM_STARS_ENABLED` false
until HTTPS URLs,
live credentials, webhook secrets, provider prices, and IP/proxy CIDRs are independently
verified. Production rejects HTTP public URLs, mock/test Stripe credentials, and
provider test objects. No real credentials belong in source control.

The kill switch blocks new checkout but deliberately does not block webhook ingestion,
workers, or reconciliation. Alert on `manual_review`, exhausted jobs, stale creating or
pending orders, outbox age, payload-digest conflicts, and live-mode mismatches.

For manual review, compare the internal immutable snapshot to the provider dashboard,
without copying customer/payment data into logs. Do not grant credits manually until
identity, amount, currency, mode, metadata, and live mode match. Requeue transient jobs
with their existing idempotency key. Outbox analytics failures never reverse payment.
Subscriptions, recurring charges, refunds, disputes, and manual capture remain disabled.

## Deployment topology

Run the API, Telegram bot, and billing worker as separate processes sharing PostgreSQL.
The worker command is:

```bash
python -m app.workers.billing
```

The `billing-worker` Compose service runs leased webhook/reconciliation jobs, periodically
sweeps stale `creating` and `pending` orders, and delivers transactional outbox events.
It polls at most once per second while idle and handles SIGTERM/SIGINT gracefully. The
checkout kill switch is intentionally not consulted by this recovery process.

## Analytics outbox policy

`ANALYTICS_ENABLED=false` is explicit: the billing worker intentionally discards
non-financial analytics events through a logging sink and records the discard without
customer data. Delivery properties include the outbox event ID and idempotency key for
future at-least-once sinks. Production startup fails closed if analytics is enabled while
no delivery client is configured; it never silently treats a no-op client as delivery.

## Deleted accounts and automatic renewal

Migration `20261230_42` is additive. Apply it before starting new writers. Drain old
bot and worker requests during rollout. Include in-flight requests from the previous
version in reconciliation. Historical deletions are never replayed automatically.

For a new confirmed deletion, compare provider evidence against the original financial
record. A locally canceled subscription alone gives no provider confirmation. The
transaction records a separate stop for every Stripe and Telegram Stars subscription,
including previously canceled rows. It revokes outstanding local renewal jobs. A claimed
or previously attempted YooKassa renewal and an unresolved initial checkout need review.
A link already issued by a provider may still be payable. Do not send it again.

The billing worker leases one stop at a time for five minutes. It never creates a debit.
It checks Stripe ownership, requests cancellation at period end with the same key on
retry, or asks Telegram to disable renewal for the original charge. It releases database
locks before the call. Ambiguous network outcomes get at most three attempts within
24 hours. An unfinished external resume prevents confirmation until it settles.
A crash or indeterminate resume can leave a marker. Check the provider before resolving
it. Do not clear markers just to unblock the queue.

Before account deletion, existing subscribers reach management through
**Ещё → Покупки → Моя подписка**. Pausing subscription sales removes the purchase
and resume actions while preserving the ability to stop an existing renewal. The
emergency switch and global billing gate still block manual cancellation. No provider
confirmation means the customer should check the original provider.

Disabling new subscription sales does not stop this cleanup. Disabling billing, setting
the global kill switch or removing the provider adapter sends affected stops to
`manual_review`. It does not turn them into successes or restart them automatically
on re-enable. The separate maintenance loop clears expired encrypted routing data.

With the normal application environment and a read-only database role on a replica, run

```bash
python -m scripts.numa_deletion_renewals
```

The report only outputs grouped counts. Subscription rows and unresolved initial orders
are different units. Never sum them as customers. It excludes ordinary merchant-managed
YooKassa schedules without a recorded incident. Review older merchant jobs and webhook
exceptions separately. A zero count does not establish that the provider stopped billing.

- Check `untracked` and `manual_review` with the provider. Inspect `deletion_renewals.reason`
  and the original payment record in the approved restricted environment. Check both
  outstanding first payments and any subsequent renewals or late events. Never infer a
  Stars recipient from a new account or recover identifiers from logs.
- Investigate `expired_open` and `expired_recipient` immediately. Verify the billing and
  maintenance workers and their clocks. A recipient past its deadline cannot be used.
- `confirmed` records the observed provider acknowledgement at that time. Reconcile
  conflicting later charges separately. No automatic refund or credit transfer occurs.
  Keep evidence in the restricted operations system. Do not export raw identifiers or
  counts from production to GitHub.

For rollback, keep the new schema and the recipient cleanup running. Reconcile any
outstanding stops before rolling workers back. Downgrade refuses to discard reconciliation
rows or outstanding resume markers. Never restore a deleted profile to retry cancellation.
