# Architecture

```
Browser (Next.js) ──JWT──▶ FastAPI ─┬─ shopping agent (Gemini: structured output only, no tools)
                                    ├─ proposal service ─▶ risk engine ─▶ policy engine (deterministic)
                                    ├─ approvals (bound, expiring, replay-protected)
                                    ├─ state machine (optimistic locking)
                                    ├─ payments service ─▶ PayPal Orders v2 (OAuth2, backend only)
                                    └─ audit log (append-only at ORM level)
                                    PostgreSQL / SQLite (SQLAlchemy + Alembic)
```

## Trust boundaries
- **LLM** can: parse a policy *draft*, extract shopping intent, write a summary, add advisory risk hints (capped at +15 points). It can **not**: call tools, edit stored policies, approve, or touch PayPal.
- **Untrusted text**: product descriptions, request text, rationale. Wrapped in explicit data tags for the LLM and scanned by a heuristic injection detector that feeds the risk score.
- **Policy engine** (`app/policies/engine.py`): pure functions over dataclasses; no trust-score input (enforced by a test).
- **Payments** (`app/payments/service.py`): the only code that talks to PayPal. Amount always read from the DB; `create-order` accepts only a proposal id.

## Decision logic
Precedence `BLOCKED > REVIEW > REQUIRES_APPROVAL > APPROVED`.
BLOCK rules: agent identity/ownership, agent active, currency, category, per-agent max, per-agent daily/weekly limits, merchant blocklist, active and unexpired policy (fail closed), proposal state, overall budget, policy daily/weekly limits, duplicates, risk ≥ block threshold. REVIEW: merchant not on allowlist, risk ≥ review threshold. APPROVAL: amount > threshold. Most restrictive wins: policy limits and agent limits are independent ceilings (an agent limit can only tighten the policy), and the blocklist beats the allowlist.

**Deterministic only.** The policy engine reads one risk number: the deterministic score from `risk/engine.py`. Gemini remarks are stored and displayed next to it (with 0 points) and never change a score, threshold comparison, approval requirement or block. Revalidation (approval, order creation, capture) re-runs the engine from stored state and makes no Gemini call. Stored scores carry their provenance (`risk_assessments.score_basis`): Phase 2 writes `deterministic`; rows from before that stay `NULL` and are reported as `legacy`, because a Phase 1 score may include Gemini points. Legacy scores are shown as stored and are never relabelled, backfilled or recalculated (an explicit amend recomputes one and audits what it replaced).

## Budget accounting and concurrency
A proposal's state is its reservation: `PENDING_APPROVAL`, `AUTHORIZED` and `PAYPAL_ORDER_CREATED` hold budget (reserved), `CAPTURED` is spent, everything else holds nothing. One aggregate query (`services/budget.py`) yields reserved, spent and the rolling 24 h / 7 day totals (overall and per agent), so releases happen with the state change itself and nothing is counted twice. A purchase counts toward the windows for as long as it holds budget and, once captured, from its capture time, so capture turns a reserved amount into a captured one without changing any window total (which is why capture needs no lock and none is held across the PayPal call). Creating or amending a proposal first takes a per-user lock (a write to the user's row: a row lock on PostgreSQL, the write lock on SQLite), serialising check-and-reserve per user until commit. Paths that cannot increase the reserved total do not lock.

## State machine
`PROPOSED → EVALUATED → PENDING_APPROVAL → AUTHORIZED → PAYPAL_ORDER_CREATED → CAPTURED`; terminal `BLOCKED REJECTED EXPIRED FAILED CANCELLED`. `EVALUATED → AUTHORIZED` only with explicit auto-approve. `PENDING_APPROVAL/AUTHORIZED → EVALUATED` exists only for amendments. Concurrent writers hit `version_id_col` → HTTP 409. Only with verified PayPal evidence may `CANCELLED/EXPIRED/FAILED` move to `CAPTURED` (late capture) or back to `PAYPAL_ORDER_CREATED` (unmatched capture, budget held).

Payment order status: `CREATED → CAPTURING → COMPLETED | UNKNOWN | MISMATCH | FAILED`, back to `CREATED` after a definitive refusal or when PayPal shows nothing captured after the grace period; `CANCELLED` by the user. `CAPTURING`, `UNKNOWN` and `MISMATCH` are "in flight": no cancel, expiry or new capture. Capture claim, recording, cancel, expiry and revalidation take the proposal row lock (`payments/state.py`); no lock is held across a PayPal call.

## Approvals
Each approval stores a SHA-256 binding over proposal, user, agent, amount, currency, merchant, product and expiry. Any later change breaks the hash → `INVALIDATED`. Decisions are single-use: a guarded `UPDATE ... WHERE status = 'PENDING' AND expires_at > now` claims the approval, and the claim commits only with revalidation, the state change and the audit event (replays and refused attempts are audited as `approval.decision_refused`). The amount in the hash is canonicalised to two decimals. Auto-approved purchases also receive an `AUTO_APPROVED` authorization record with expiry so payment always requires a valid record. Hard rules are re-run at approval time, order creation and capture.

## Payment flow
create-order (revalidate → convert amount → PayPal `PayPal-Request-Id` idempotent create → persist the `payment_orders` row on its own; a unique-constraint violation rolls the session back and is resolved by reloading and verifying ownership, never by reusing the failed session) → buyer approves in PayPal JS SDK → capture (revalidate and claim `CREATED→CAPTURING` under the proposal lock → PayPal capture → verify order id, purchase unit, reference, amount and currency → persist Transaction → `CAPTURED`; an uncertain outcome is `UNKNOWN` and is resolved by looking the order up). Duplicate capture returns the stored receipt without calling PayPal. Webhooks: verified through PayPal's verify-webhook-signature API, deduped by event id; capture and refund events trigger a lookup and never move a financial state backwards. A database-scheduled sweeper (`payments/sweeper.py`) recovers captures and refunds; it never initiates either. Details: [payments.md](payments.md).

## Database
13 tables: the 11 required plus `trust_snapshots` and `webhook_events`. `Numeric(14,2)` + `Decimal` for money, explicit currency columns, unique constraints on agent code, payment order, capture id, one transaction per proposal.
