# PayPal sandbox validation

**Status: no real sandbox test has been run.** "Automated" below means the in-memory fake PayPal or a mocked HTTP transport. Never paste credentials into chat, issues or commits.

## Setup (Git Bash, local only)
1. developer.paypal.com → **Apps & Credentials** → **Sandbox** → create an app. Under **Testing Tools → Sandbox Accounts** note a *business* and a *personal* (buyer) account.
2. In `backend/.env` set `PAYPAL_ENV=sandbox`, `PAYPAL_BASE_URL=https://api-m.sandbox.paypal.com`, the client ID and secret. Keep `DATABASE_URL` pointed at a **new local file**, never Supabase: `DATABASE_URL=sqlite:///./sandbox.db`.
3. From `backend/`: `alembic upgrade head` (before the first start), then `uvicorn app.main:app --port 8000`.
4. In another terminal start an HTTPS tunnel to port 8000, for example `cloudflared tunnel --url http://localhost:8000`. The URL exposes your local API while it runs: stop it afterwards.
5. In the sandbox app add the webhook `https://<tunnel-host>/api/payments/webhook`, select the events in `docs/payments.md`, copy the **Webhook ID** into `PAYPAL_WEBHOOK_ID`, restart the backend.
6. From `frontend/`: `npm run dev`. Sign in, create a proposal, approve it, pay with the sandbox buyer.
7. Cleanup: stop the tunnel, delete the webhook, delete `sandbox.db`.

Inspect state with `GET /api/transactions/{proposal_id}` (in `/docs`) or `sqlite3 sandbox.db "select status from payment_orders"` (also `transactions`, `refunds`, `webhook_events`, `reconciliation_issues`).

Fault injection (refuses anything but sandbox): `SANDBOX_FAULT=decline python -m scripts.sandbox_server` (or `lost_capture`, `lookup_down`), used instead of `uvicorn`.

Refunds: sandbox business account → the transaction → **Refund** (full or partial).

## Scenarios
| # | Scenario | Action | Expected | Status |
|---|---|---|---|---|
| 1 | Checkout and capture | Pay with buyer | `CAPTURED`, order `COMPLETED`, one transaction, UI receipt | Manual action required (automated passed) |
| 2 | Declined | `SANDBOX_FAULT=decline`, pay | HTTP 402, order `CREATED`, checkout restarts | Manual (automated passed). Forced by PayPal's negative-testing header |
| 3 | Denied capture | No reliable sandbox trigger | Order and proposal `FAILED` | Not reproducible on demand; automated passed |
| 4 | Uncertain capture | `SANDBOX_FAULT=lost_capture`, pay | Recorded by the immediate lookup: `CAPTURED` once. With `lookup_down` added afterwards, `UNKNOWN` then recovered | Manual (automated passed). Fault injected locally |
| 5 | Full refund | Refund in PayPal | `REFUNDED`, one refund row, budget unchanged | Manual (automated passed) |
| 6 | Partial refund | Refund part | `PARTIALLY_REFUNDED`, amount listed | Manual (automated passed) |
| 7 | Several partial refunds | Refund twice more | Two or more rows, correct total | Manual (automated passed) |
| 8 | Duplicate webhook | Dashboard → Webhooks events → **Resend** | `duplicate_ignored`, no new rows | Manual (automated passed) |
| 9 | Concurrent delivery | Not controllable | One row | Automated only |
| 10 | Invalid signature | `curl -X POST <url> -H "content-type: application/json" -d '{"id":"x"}'` | 400, nothing changes | Manual (automated passed) |
| 11 | PayPal outage | `SANDBOX_FAULT=lookup_down`, refund | Webhook 503, issue opened, recorded after normal restart | Manual (automated passed). Fault injected locally |
| 12 | Early refund event | Stop backend during capture events, refund, resend the refund first | Capture and refund both recorded | Partly manual; automated passed |
| 13 | Failed refund | No reliable trigger | No status change | Not reproducible on demand; automated passed |
| 14 | Cancelled refund | No reliable trigger | No status change | Not reproducible on demand; automated passed |
| 15 | Currency mismatch | PayPal will not produce it | `MISMATCH`, issue | Automated only |
| 16 | Excessive total | PayPal refuses it | `MISMATCH`, issue | Automated only |
| 17 | Out of order | Resend events in another order | Status never moves backwards | Partly manual; automated passed |
| 18 | Missed webhook | Stop tunnel, refund, restart; run reconcile | Refund recorded | Manual (automated passed) |
| 19 | Backoff | `lookup_down` with an unresolved order | `check_attempts` rises, `next_check_at` spreads out | Manual (automated passed) |
| 20 | Restart recovery | Kill backend while unresolved, restart | Recovered after the lease/schedule | Manual (automated passed) |

## Verify these first (unconfirmed until run)
- The order lookup lists `refunds`; the capture lookup returns `supplementary_data.related_ids.order_id` and reflects refunds in `status`.
- What a `PAYMENT.CAPTURE.REVERSED` payload looks like, and whether it names the capture. Expected behaviour: the transaction does not change and a `reversal_unconfirmed` issue opens.
- That PayPal accepts verification with the embedded raw body.

Record real results in this table, with the date, only after observing them.
