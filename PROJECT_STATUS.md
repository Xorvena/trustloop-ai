# PROJECT_STATUS

_Built in a sandbox with no Gemini key, PayPal credentials, PostgreSQL, browser, or internet access to Google/PayPal/DummyJSON. Nothing was pushed._

## Phase 2: governance and financial safety (this patch)

Base: `100e7e19fd904b646eaf7afda611f6424f77173b` (Phase 1 merged, plus the approval e-mail notifications). Classification: **C** = complete and tested, **U** = implemented, externally unverified, **P** = partial, **N** = not implemented / deferred. Gemini and PayPal are mocked or fake in every test below.

| Milestone / item | Class | Notes |
|---|---|---|
| M1. The risk score used by governance is deterministic only | C | `risk.assess` no longer adds Gemini points; Gemini remarks are stored and shown separately with `points = 0`. Measured before the change: deterministic 75 + two "high" remarks = 90 = `BLOCKED`; now 75 stays `REVIEW`. |
| M1. Revalidation is deterministic and never queries Gemini | C | `evaluate(persist_risk=False)` skips the Gemini call; tested by counting calls across approve, create-order and capture, and with Gemini erroring after proposal creation |
| M2. Daily and weekly limits (policy-wide and per agent) | C | rolling 24 h / 7 days; enforced next to the overall budget; exact-boundary tests (`==` passes, `+0.01` fails) |
| M2. Budget reservations | C | derived from proposal state, no separate ledger: pending, authorized and order-created proposals reserve; captured = spent; rejected, cancelled, expired, failed and blocked hold nothing |
| M2. Concurrency safety | C (SQLite and PostgreSQL 16.2) / U (Supabase) | every code path that can add to the reserved total takes a per-user lock first (see below); 8 concurrent proposals against room for 2 yield exactly 2 reservations, on both databases |
| M3. Approval lifecycle | C | single-use claim, no reuse of rejected/expired/cancelled/consumed approvals, expiry releases budget, stale/amended approvals refused, revalidation before order creation and capture |
| M3. New audit events | C | `approval.decision_refused` (replays and invalid attempts), `authorization.expired` |
| M4. Agent-specific limits | C | `agents.daily_limit/weekly_limit`; can only tighten the policy |
| M4. Merchant blocklist, precedence, conflict handling | C | blocklist beats allowlist; a merchant on both lists is refused at save time (422) and blocked at evaluation time |
| M4. Server-side validation | C | limits, expiry (timezone required, must be in the future), lists, resulting-state checks on PATCH, explicit `null` only where it means "remove" |
| M4. Policy expiry | C | `policies.expires_at`; after it the policy fails closed with an explicit "expired" reason |
| M4. **Scheduled activation (`starts_at`)** | **N: deferred** | the architecture has exactly one active policy per user and activating one deactivates the others; a policy that becomes active later needs several active-but-not-yet-effective rows and a rule for which one wins. Doing that safely changes the one-active-policy invariant used by the UI, so it is left out rather than approximated. |
| M4. Merchant-specific spending limits | N: not in this phase | the Phase 2 brief asks for allow/block lists only |
| M5. Governance transparency UI | C (component tests) / U (no real browser) | decision, deterministic score and thresholds, rules applied, reasons, budget and every limit, reservations, approval expiry, and a visibly separate "AI advisory" section on Approvals, AI Shopping and Transactions; policy and agent forms for the new settings |

### Design decisions
- **Reservation = proposal state.** The budget view is one aggregate query over proposals in states `PENDING_APPROVAL`, `AUTHORIZED`, `PAYPAL_ORDER_CREATED` (reserved) and `CAPTURED` (spent). Releasing is therefore the state change itself, in the same transaction; nothing can drift or be double counted, and a captured purchase is never also reserved.
- **Time windows** are rolling (24 h, 7 days), so they do not depend on a timezone. A purchase is placed in time by its capture time when captured, otherwise by when it was proposed. Refunds do not yet free spending (Phase 4).
- **Locking.** Proposal creation and amendment first write to the user's row (`lock_user_budget`): a row lock on PostgreSQL, the database write lock on SQLite. Budget-increasing requests of one user are serialised until commit, so check-and-reserve cannot race. Approve, order creation, capture, cancel and expiry never increase the reserved total and need no lock. READ COMMITTED is sufficient because a waiting transaction re-reads committed data with a fresh snapshot per statement. Trade-off: one user's proposals are processed one at a time.
- **Precedence** (documented in `policies/engine.py`): hard blocks > review > approval-needed; policy limits and agent limits are independent ceilings, so an agent limit can only tighten; blocklist beats allowlist; missing agent or policy fails closed. There is no system-wide tier in this codebase: the user's active policy is the top level.
- **Approval decisions** are claimed with one guarded `UPDATE ... WHERE status = 'PENDING' AND expires_at > now`; the claim commits only together with revalidation, the state change and the audit event. The proposal's optimistic version check also allows only one winner, so the two layers back each other up.

### Defects found while testing and fixed (they existed before this phase)
1. **Approval binding hash was sensitive to decimal formatting.** `"30000"` and `"30000.00"` hashed differently, so an amended proposal's fresh approval could never be approved (always `approval_invalidated`). The amount is now canonicalised to two decimals; hashes of existing approvals are unchanged.
2. **Revalidation failing at capture time returned `invalid_transition` and kept the budget reserved.** A proposal with a PayPal order cannot move to `BLOCKED`. It now moves to `FAILED`, the order is retired, the budget is released, the response is `409 revalidation_failed` and `payment.rejected_revalidation` is audited.
3. **`PATCH /api/policies` with `null` for a required field** reached the database (500). It is now `422`, and the resulting combination of fields is validated (threshold, limits, expiry).

### Existing tests that had to change (2, both encoded the behaviour Milestone 1 removes)
- `test_gemini_handling.py::test_low_severity_ai_risk_remarks_are_dropped`: the score with one medium Gemini remark was asserted to be `5`; it is now `0` (remark still shown).
- `test_security_and_integrations.py::test_risk_gemini_signals_are_advisory_and_capped`: asserted `score <= 15 and ai_points >= 15`; now asserts `score == 0`, `ai_points == 0` and three remarks present. No other existing test was changed, skipped or weakened.

### Tests actually executed
- Phase 2 results are listed in the Phase 2 section above. Phase 1 results (historical): backend 257 passed on SQLite and PostgreSQL 16.2, frontend 46 passed.
- Real-browser (headless Chromium) checks of the real app: image clipping, the approve-without-paying -> BLOCKED -> cancel -> unblocked flow, chart hover cursor, PayPal container transparency (with a stub iframe: the real PayPal SDK can't load here), transactions table.
- Live uvicorn runs: provider reachable (local stand-in) returned provider products with image URLs, INR prices and `merchant_approved`; provider unreachable returned a clear `network_error` status.

## NOT verified
- A real Gemini call with your key (use `GET /api/health/gemini`). 503/504 handling was tested against a local server that imitates those errors, not against Google itself. The default `gemini-3.8-flash` is confirmed only against the docs' model list.
- The real dummyjson.com API (field names follow its public docs; image host assumed `*.dummyjson.com`, restricted by validation. If photos don't show, check the browser console and the `image_url` host).
- Real PayPal sandbox, PostgreSQL/Supabase execution of migration 0002, deployment, browser/E2E, visual review of the new screens.

## Known limitations
- Provider items are fake products from a fake merchant; prices converted at a demo FX rate; descriptions can be odd. Provider products lack structured specs, so spec filters (RAM, sizes) show them only as alternatives.
- The rule-based parser is heuristic English-only.
- Amend endpoint has no UI; agent codes are globally unique. (Pending proposals now reserve budget: Phase 2.)
- Existing users must run `alembic upgrade head` (0002) and restart; set `GEMINI_MODEL=gemini-3.8-flash`.

## Next steps
1. Restart the backend; open `/api/health/gemini`; confirm "Generated by Gemini" appears in a search and in Policy Builder.
2. Click **Add demo agents**; search "perfume under 5000" and check photos load (needs internet from the backend).
3. Real PayPal sandbox purchase end to end; webhook with a public URL.
4. If you want real retailer data: pick a partner API you can get keys for (e.g. an affiliate/product-search API) and implement a provider in `backend/app/providers/`.
