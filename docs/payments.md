# Payments, refunds and reconciliation

The backend is the source of truth and PayPal lookups are the only evidence. Webhooks say where to look.

## Payment order lifecycle
`CREATED → CAPTURING → COMPLETED | UNKNOWN | MISMATCH | FAILED` (`CANCELLED` by the user). `CAPTURING`, `UNKNOWN` and `MISMATCH` are unresolved: no new checkout, cancel or expiry, and the budget stays reserved. UI and CSV labels: Processing payment, Awaiting confirmation, Needs review. A "not captured" or "declined" answer fetched before a newer capture attempt is discarded.

## Refund lifecycle
- Refund: `PENDING → COMPLETED | FAILED | CANCELLED | MISMATCH`. Only `PENDING` changes. A contradicting later answer opens an issue.
- Only `COMPLETED` refunds count. `MISMATCH` = wrong currency or a total above the capture.
- Transaction: `COMPLETED → PARTIALLY_REFUNDED → REFUNDED → REVERSED`, never backwards. The captured amount never changes. **Refunds do not restore budget.**
- The application never issues refunds. Issue them in PayPal.
- Amounts: positive, at most two decimals, currency exactly three uppercase letters. Anything else is not stored.

## Webhooks
Subscribe to: `PAYMENT.CAPTURE.COMPLETED`, `DENIED`, `DECLINED`, `PENDING`, `REFUNDED`, `REVERSED`, `PAYMENT.REFUND.PENDING`, `PAYMENT.REFUND.FAILED` (all `PAYMENT.CAPTURE.*` unless written in full).

The exact request bytes are sent to PayPal's verification call. Responses: `200` processed, ignored, duplicate or parked for review; `400` invalid signature (nothing changes); `503` verification or lookup unavailable, so PayPal redelivers. A temporary lookup failure also opens an issue, so recovery does not depend on redelivery.

### Reversals
`PAYMENT.CAPTURE.REVERSED` **never changes a transaction**. PayPal's capture statuses (`COMPLETED`, `DECLINED`, `PARTIALLY_REFUNDED`, `PENDING`, `REFUNDED`, `FAILED`) have no "reversed" value, so a lookup cannot confirm one. The verified event opens a `reversal_unconfirmed` issue (or `reversal_unmatched`), which alerts, shows "needs verification" and keeps the refund watch open. Review the capture in PayPal, then `dismiss` the issue with a note. There is currently no command that records `REVERSED`; rows already marked `REVERSED` are left as they are. A later refund check may still move the status to `REFUNDED` or `PARTIALLY_REFUNDED` if the capture lookup reports that.

## Reconciliation and backoff
`POST /api/payments/reconcile` (owner) looks up the order and, for a captured payment, its refunds. `refund_check` is `ok`, `needs_review` or `unavailable`.

The in-process sweeper only looks things up. Work is claimed with a conditional `UPDATE` (a lease, default 300 s); a dead worker's lease expires and another instance continues. Delays double from 60 s with ±20% jitter.

| Work | Cap |
|---|---|
| Unresolved capture, pending refund | 1 h, then 24 h after 7 days |
| Refund watch | daily; failures back off to 24 h |

## Refund watch
Each captured payment is checked daily until `capture time + REFUND_WATCH_DAYS` (210; PayPal allows refunds for 180 days). The deadline is stored once. A watch closes **only** after a check in which the capture and order lookups succeeded, every listed or pending refund was validated, no refund is pending, the recorded total agrees with the capture's status, and no issue is open; **and** either the deadline has passed or everything is refunded. A failed lookup never closes a watch. Manual reconcile and webhooks keep working after closure.

PayPal has no call that lists a capture's refunds. A refund is found through its webhook or the order lookup. If the capture shows a refund that neither reveals, a `refund_details_missing` issue is opened and no amount is invented.

## Reconciliation issues and alerts
Issues are de-duplicated, audited, and reopened when they recur. Invalid refund data is re-checked after 1 minute, 10 minutes and 1 hour, then left open without retrying. Alerts go through a database outbox: `SENT` only after SMTP accepts; failures back off up to daily; a crash at the wrong moment can send one duplicate. Without SMTP settings, alerts stay `PENDING`.

Operator commands (server or database access required):

    python -m app.payments.issues list
    python -m app.payments.issues recheck <issue_id>
    python -m app.payments.issues add-refund <paypal_refund_id>
    python -m app.payments.issues dismiss <issue_id> --note "why"

## Settings
`PAYPAL_ENV` (`sandbox` default, or `live`), `PAYPAL_BASE_URL` (must be `https://api-m.sandbox.paypal.com` or `https://api-m.paypal.com`, matching the mode; **the app refuses to start otherwise**), `REFUND_WATCH_DAYS` (210), `PAYMENT_LEASE_SECONDS` (300), `OPS_ALERT_EMAIL` (optional), `PAYMENT_SWEEPER_ENABLED`, `PAYMENT_SWEEPER_INTERVAL_SECONDS`, `PAYMENT_CAPTURE_GRACE_SECONDS`.

## Deploying 0006
1. Back up the database. 2. Check `PAYPAL_BASE_URL` against the list above. 3. `alembic upgrade head` **before** starting the new code (the old code keeps working on the new schema; not the reverse). A 5 s lock timeout makes a blocked upgrade fail cleanly: retry at a quiet time. 4. Update the webhook subscriptions. 5. If the database is Supabase with the Data API enabled, confirm these tables are not publicly readable.

Downgrading destroys refund, issue and notification history. Prefer fixing forward.

## Troubleshooting
| Symptom | Check |
|---|---|
| Webhook 400 | Webhook ID and environment match the app that sent it; the simulator cannot pass verification |
| Webhook 503 | PayPal credentials and reachability; `PAYPAL_WEBHOOK_ID` set |
| "Needs verification" on a transaction | `issues list`; then reconcile |
| Alerts not arriving | SMTP settings; `notification_outbox.last_error` |
