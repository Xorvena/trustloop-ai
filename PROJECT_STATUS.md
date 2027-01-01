# PROJECT_STATUS

_Built in a sandbox with no Gemini key, PayPal credentials, Supabase, browser, or internet access to Google/PayPal/DummyJSON (PostgreSQL 16.2 ran as an embedded server for migration and test runs). Nothing was pushed._

## Phase 3, Milestone 1: payment state integrity

Base: `e7681af`. No migration. Verified only against the in-memory fake PayPal; **not** against the PayPal sandbox or Supabase.

- A capture whose outcome is not proven is `UNKNOWN`, not `FAILED`. Cancel and authorization expiry cannot touch a proposal while its order is `CAPTURING`, `UNKNOWN` or `MISMATCH`.
- Recovery: capture retry, completed/denied webhook, `POST /api/payments/reconcile`, and an in-process sweeper. Recording happens in one place, under the proposal lock.
- A verified capture is recorded even on a `CANCELLED`, `EXPIRED` or `FAILED` proposal (audit `payment.late_capture_recorded`), and counts as spent in the window in which it is recorded.
- A capture that does not match our records is `MISMATCH`: budget held, no transaction, no retry. Expected and observed values are in the `payment.mismatch` audit entry.
- `amend` accepts no client values.

## Phase 3, Milestones 2 and 3: refunds, webhooks, sandbox support

Base: `d253dd3`. Migration `0006`. Behaviour: [docs/payments.md](docs/payments.md). Sandbox runbook: [docs/paypal-sandbox.md](docs/paypal-sandbox.md). **No real PayPal sandbox or Supabase run yet.**

Open limitations: no tool resolves a `MISMATCH`; no refund can be discovered if neither its webhook nor the order lookup reveals its ID (it is flagged, not invented); reversal events are only flagged for review (no lookup can confirm them, and nothing records `REVERSED`); alerts need SMTP; payments already `FAILED`/`CANCELLED` by old code are re-checked only via reconcile or a webhook.

## Phase 2: governance and financial safety

Base: `100e7e19fd904b646eaf7afda611f6424f77173b` (Phase 1 merged, plus the approval e-mail notifications). Classification: **C** = complete and tested, **U** = implemented, externally unverified, **P** = partial, **N** = not implemented / deferred. Gemini and PayPal are mocked or fake in every test below.

| Milestone / item | Class | Notes |
|---|---|---|
| M1. The risk score used by governance is deterministic only | C | `risk.assess` no longer adds Gemini points; Gemini remarks are stored and shown separately with `points = 0`. Measured before the change: deterministic 75 + two "high" remarks = 90 = `BLOCKED`; now 75 stays `REVIEW`. |
| M1. Risk-score provenance for historical (Phase 1) assessments | C | new column `risk_assessments.score_basis`: written as `deterministic` for every Phase 2 assessment; left `NULL` for existing rows, which are reported as **legacy** (`score_basis: "legacy"`, governance `source: "legacy_unverified"`) with the AI points on file, and are never labelled deterministic, backfilled or recalculated. Only the exact value `deterministic` counts as deterministic. The UI labels a score deterministic only if the server says so explicitly. |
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
- **Time windows** are rolling (24 h, 7 days), so they do not depend on a timezone. A purchase counts toward the windows for as long as it holds budget (reserved), however long ago it was proposed or amended, and after capture for the window following its capture time. Refunds do not free spending (deliberately deferred).
- **Locking.** Proposal creation and amendment first write to the user's row (`lock_user_budget`): a row lock on PostgreSQL, the database write lock on SQLite. Budget-increasing requests of one user are serialised until commit, so check-and-reserve cannot race. Approve, order creation, capture, cancel and expiry never increase any total and need no lock (see "Capture and the rolling windows" below). READ COMMITTED is sufficient because a waiting transaction re-reads committed data with a fresh snapshot per statement. Trade-off: one user's proposals are processed one at a time.
- **Precedence** (documented in `policies/engine.py`): hard blocks > review > approval-needed; policy limits and agent limits are independent ceilings, so an agent limit can only tighten; blocklist beats allowlist; missing agent or policy fails closed. There is no system-wide tier in this codebase: the user's active policy is the top level.
- **Approval decisions** are claimed with one guarded `UPDATE ... WHERE status = 'PENDING' AND expires_at > now`; the claim commits only together with revalidation, the state change and the audit event. The proposal's optimistic version check also allows only one winner, so the two layers back each other up.

### Review follow-up: two findings fixed
1. **Capture could move an old reservation into a rolling window while another request decided (Medium).** Reservations were placed in the 24 h / 7 day windows by their creation time and captured purchases by capture time, so a reservation older than the window (kept alive by an amendment's fresh approval) was ignored by a concurrent proposal or amendment and then jumped into the window at capture; the two together could exceed a daily or weekly limit. Reproduced first on PostgreSQL (the concurrent create was `APPROVED`, the concurrent amend `PENDING_APPROVAL`, both over the limit after capture).
   **Capture and the rolling windows.** A purchase now counts toward the windows for as long as it holds budget, and after capture from its capture time. At the instant of capture a reserved purchase (counted in every window) becomes a captured one stamped "now" (counted in every window): no window total changes, so capture can never push a concurrent request over a limit. I chose this over taking the budget lock in capture because no lock is needed once capture is window-neutral, and holding one across the PayPal call (or even around finalisation) would make every capture wait on, and block, other users' proposals for no gain. Side effect: an old reservation now uses window room for as long as it exists (it is stricter than before, never looser).
2. **Legacy AI advisory points could be over-reported (Low).** `advisory_points_included` summed every raw point stored on a Phase 1 remark, although Phase 1 capped Gemini's total contribution at 15. It is replaced by two explicit fields on every `risk` object: `advisory_points_on_file` (raw, as stored) and `advisory_points_max_included` (`min(raw, 15)`, an upper bound: the exact amount that was added was never recorded). The governance note and the UI say "N raw points on file, at most M counted". Nothing stored is recalculated.

### Defects found while testing and fixed (they existed before this phase)
1. **Approval binding hash was sensitive to decimal formatting.** `"30000"` and `"30000.00"` hashed differently, so an amended proposal's fresh approval could never be approved (always `approval_invalidated`). The amount is now canonicalised to two decimals; hashes of existing approvals are unchanged.
2. **Revalidation failing at capture time returned `invalid_transition` and kept the budget reserved.** A proposal with a PayPal order cannot move to `BLOCKED`. It now moves to `FAILED`, the order is retired, the budget is released, the response is `409 revalidation_failed` and `payment.rejected_revalidation` is audited.
3. **`PATCH /api/policies` with `null` for a required field** reached the database (500). It is now `422`, and the resulting combination of fields is validated (threshold, limits, expiry).

### Existing tests that had to change (2, both encoded the behaviour Milestone 1 removes)
- `test_gemini_handling.py::test_low_severity_ai_risk_remarks_are_dropped`: the score with one medium Gemini remark was asserted to be `5`; it is now `0` (remark still shown).
- `test_security_and_integrations.py::test_risk_gemini_signals_are_advisory_and_capped`: asserted `score <= 15 and ai_points >= 15`; now asserts `score == 0`, `ai_points == 0` and three remarks present. No other existing test was changed, skipped or weakened.

### Tests actually executed (Phase 2)
- Backend `pytest`, SQLite: **412 passed, 6 skipped, 0 failed** (264 existing + 154 new, of which 6 are PostgreSQL-only race tests that SQLite skips).
- Backend `pytest`, PostgreSQL 16.2 (embedded server, `TEST_DATABASE_URL`): **418 passed, 0 skipped, 0 failed**, including every concurrency and race test. The 28 concurrency/race tests (22 on SQLite) were repeated 4 times on each database with identical results.
- Mutation checks (each reverted afterwards): disabling the per-user budget lock makes the 4 concurrency tests fail on PostgreSQL, but the same tests still pass on SQLite, because SQLite serialises writers anyway, so on SQLite they are weak evidence and the PostgreSQL runs are the proof; adding Gemini points back into the score fails 5 risk-governance tests; querying Gemini during revalidation fails 2; making every stored score report as deterministic fails 5 provenance tests; not marking new assessments as deterministic fails 9. Removing the status guard on the approval claim is *not* detected, because the proposal's optimistic version check also allows only one winner (the guard is a second layer, not separately proven). Review follow-up: anchoring the windows to creation time again (the defect) fails 8 of the 13 window/capture tests on PostgreSQL (the 5 that pass are controls), and removing the Phase 1 cap from `advisory_points_max_included` fails 5 provenance tests; before the fix the 4 race tests were reproduced failing on PostgreSQL (the concurrent create was `APPROVED`, the concurrent amend `PENDING_APPROVAL`).
- Frontend `vitest`: **67 passed** (46 existing + 21 new); `tsc --noEmit` clean; `next build` succeeded.
- Alembic on PostgreSQL 16.2 and SQLite: `upgrade head`, `downgrade 0003`, `upgrade head`, `alembic check` (no drift), single head `0005`. Rows created at revision 0003 survive with `NULL` limits, and a Phase 1-style risk assessment (score 38 with AI points on file) keeps its score and AI remarks with `score_basis = NULL` through upgrade and downgrade.
- **Not executed:** real Gemini, real PayPal sandbox, Supabase, a real browser (layout, responsiveness and accessibility of the new UI are checked only through component tests).

### Remaining limitations and risks
- Gemini is still called synchronously when a proposal is created (latency), though a failure never affects the decision.
- A pending approval now holds budget until it is decided or expires (default 30 min): intended, but it can surprise users.
- Expiry of stale approvals is lazy (no background job): proposal creation, amendment, budget and approval listings sweep it. A proposal list may show a stale `PENDING_APPROVAL` until one of those runs.
- Under heavy concurrency on SQLite a request waits for the write lock up to its busy timeout (5 s default); use PostgreSQL for real deployments.
- `max_budget` remains a lifetime total, not a period budget.
- Historical (legacy) risk scores keep contributing to analytics averages as stored; the dashboard average mixes legacy and deterministic scores. Individual legacy scores are always labelled as such, but the aggregate is not split by provenance.
- Amending a proposal recomputes its stored risk assessment with the Phase 2 formula and marks it deterministic. That is an explicit, audited user action: `proposal.amended` records the replaced score, level, basis and AI points under `risk_before`.
- `score_basis` is its own migration (`0005`), so a database that already ran `0004` from an earlier delivery of this phase upgrades with a plain `alembic upgrade head` (tested: a database stamped `0004` with saved data gains the column untouched).

## Phase 1: reliability and verification (delivered earlier, merged)

Base: `3e1d733`. Classification: **C** = complete and tested, **U** = implemented, externally unverified, **P** = partial, **N** = not implemented.

| Item | Class | Notes |
|---|---|---|
| Every API route requires a token except register, login, health, webhook | C | OpenAPI-driven sweep test fails if a new route is left open |
| Invalid/expired/forged/odd JWTs return 401 (never 500) | C | missing `sub` used to raise a `KeyError` (500); `exp` and `sub` are now required |
| Server-side logout (`users.token_version`, migration 0003) | C | revokes all of a user's tokens; pre-0003 tokens still work until logout |
| Failed-login audit events, no credentials stored | C | HMAC `email_ref` only |
| Equal bcrypt work for unknown e-mail vs wrong password, including the first request after startup | C | precomputed valid dummy hash (cost 12, same as real hashes); tested by counting bcrypt calls in-process and in a fresh interpreter, not by wall-clock timing |
| Ownership/isolation across agents, policies, proposals, evaluations, payments | C | existing isolation test kept; new test covers more routes |
| `create_order` duplicate-key bug (`payment_orders_paypal_order_id_key`) | C (mock PayPal) / U (real PayPal) | reproduced on the old code (HTTP 500); fixed; any other database error on the initial insert is rolled back and returned as a retryable 503 `order_persist_failed`; real PayPal request-id behaviour not exercised here |
| Gemini: unexpected SDK exceptions and malformed responses contained | C (mocked client) / U (live) | client-construction failures and unreadable responses used to escape as raw exceptions |
| Gemini signals feed the numeric risk score that governance thresholds read | P at the time; **fixed in Phase 2** | see the Phase 2 section |
| Frontend: logout calls the server | C | component/unit tests; not viewed in a real browser |
| PostgreSQL | C for migrations + full backend suite on PostgreSQL 16.2 (embedded); U for Supabase | see Tests |
| Responsive layout, theme persistence, charts, product images | U | build, typecheck and component tests pass; **no real-browser check was possible for this phase** |

### Finding raised in Phase 1 (RESOLVED in Phase 2): Gemini and the risk score
`proposals._risk` adds up to +15 points of Gemini "advisory" signals to the deterministic score, and the policy engine reads that combined number for `risk_review` (60) and `risk_block` (90). Measured with the real engine: a deterministic score of 75 gives `REVIEW` (human approval); two Gemini "high" signals make it 90 and the decision becomes `BLOCKED`. Gemini is also re-queried when an approval or payment is revalidated, so the same proposal can be scored differently at different steps. This was fixed in Phase 2.

## Completed modules
| Module | Status |
|---|---|
| Policy engine, state machine, approvals, audit log, agents, risk, trust score, analytics | Done; unchanged logic; all original tests pass |
| PayPal (OAuth, Orders v2, capture verification, idempotency, webhooks) | Code done; tested against a **fake PayPal client only** |
| Search (brand/model/spec verification, matches vs alternatives, honest notes) | Done, tested |
| Curated catalog (36 products) | Done; demo data, not live inventory |
| **Provider layer + DummyJSON demo provider** (~190 products, ~24 categories, real photos) | Done; tested with mock transport + a local stand-in server. **Not tested against the real dummyjson.com** (no access) |
| **Gemini wrapper** | **Root-cause bug fixed** (see below); tested via real SDK against a local fake server |
| Policy Builder UI: labelled interpretation, editable fields, edit saved policies | Done, component-tested |
| Agents UI: category chips + Select all, "Add demo agents" | Done |
| Frontend 8 screens | Builds + typechecks + component tests; **never viewed in a real browser** |
| Alembic 0001 + 0002 | Verified on SQLite; PostgreSQL SQL rendered offline only |

## This iteration (round 4): findings from your screenshots
1. **Chart hover grey box:** Recharts' default tooltip cursor (`#ccc`). Now a subtle tint; the "Decisions per day" chart also gets a legend and a "closed" series (expired/cancelled/rejected/failed), because a day with only such proposals used to render as an empty, misleading column. Verified in a real browser (cursor fill read from the DOM).
2. **PayPal buttons on white:** a light iframe inside a `color-scheme: dark` page is painted opaque white by the browser. The wrapper now declares `color-scheme: light` and the tagline strip is removed. Measured in Chromium: iframe margin pixel (255,255,255) before, card navy after.
3. **"Debit or Credit Card" does nothing:** probable cause was in my code: orders were created with `payment_source.paypal`, which locks an order to the PayPal wallet. Removed (funding-agnostic `application_context` instead). Also: the buttons were re-mounted whenever the parent re-rendered (that can kill an open popup), error text from the SDK was hidden, and there was no way to hide an unavailable funding source (`PAYPAL_DISABLE_FUNDING`). **Not verified against PayPal**: I can't reach it from here, so the card flow is untested. Your first screenshot proves OAuth + order creation + the wallet login work.
4. **Gemini uses the fallback model:** it means the integration works but `gemini-3.8-flash` fails for you. Cause unknown from here; added `GET /api/health/gemini/probe` (latency + classified error per model, plain and structured), a visible explanation on the page, and a per-model cooldown so a failing primary doesn't add retry delay to every search.
5. **Silly "risk signal":** Gemini's advisory text "standard laptop purchase well within the stated budget" was shown as a risk bullet. The prompt now asks for suspicious items only (empty list otherwise) and low-severity AI remarks are dropped.
6. **Provider returned "1 product" for a chair search but only the built-in chair was shown:** the provider's chair has the generic type "furniture". Search now includes same-category products whose name contains the word you used. Also "1 product(s)" pluralisation, and Transactions now has separate Status and Payment columns (AUTHORIZED is a status, not a payment).

## Tests actually executed (Phase 1, historical; Phase 2 results are in the Phase 2 section above)
- Backend `pytest`: **257 passed, 0 failed** on SQLite, and **257 passed** against PostgreSQL 16.2 via `TEST_DATABASE_URL` (167 existing tests untouched + 90 new). Gemini and PayPal are mocked/fake in all of them.
- Frontend `vitest`: **46 passed** (43 existing + 3 new; the earlier "41" in these docs was stale); `tsc --noEmit` clean; `next build` succeeded.
- Alembic on PostgreSQL 16.2: `upgrade head`, `downgrade 0002`, `upgrade head`, `alembic check` (no drift); a pre-0003 user row reads `token_version = 0`.
- **Not executed:** real Gemini calls, real PayPal sandbox, Supabase, a real browser.
- Real-browser (headless Chromium) checks of the real app: image clipping, the approve-without-paying -> BLOCKED -> cancel -> unblocked flow, chart hover cursor, PayPal container transparency (with a stub iframe: the real PayPal SDK can't load here), transactions table.
- Live uvicorn runs: provider reachable (local stand-in) returned provider products with image URLs, INR prices and `merchant_approved`; provider unreachable returned a clear `network_error` status.

## NOT verified
- A real Gemini call with your key (use `GET /api/health/gemini`). 503/504 handling was tested against a local server that imitates those errors, not against Google itself. The default `gemini-3.8-flash` is confirmed only against the docs' model list.
- The real dummyjson.com API (field names follow its public docs; image host assumed `*.dummyjson.com`, restricted by validation. If photos don't show, check the browser console and the `image_url` host).
- Real PayPal sandbox, Supabase execution of migrations 0002-0005 (migrations were run on an embedded PostgreSQL 16.2 and SQLite only), deployment, browser/E2E, visual review of the new screens.

## Known limitations
- Provider items are fake products from a fake merchant; prices converted at a demo FX rate; descriptions can be odd. Provider products lack structured specs, so spec filters (RAM, sizes) show them only as alternatives.
- The rule-based parser is heuristic English-only.
- Amend endpoint has no UI; agent codes are globally unique. (Pending proposals now reserve budget: Phase 2.)
- Existing users must run `alembic upgrade head` (applies 0002, 0003, 0004 and 0005; the current Phase 2 head is **0005**) and restart; set `GEMINI_MODEL=gemini-3.8-flash`.

## Next steps
1. Restart the backend; open `/api/health/gemini`; confirm "Generated by Gemini" appears in a search and in Policy Builder.
2. Click **Add demo agents**; search "perfume under 5000" and check photos load (needs internet from the backend).
3. Real PayPal sandbox purchase end to end; webhook with a public URL.
4. If you want real retailer data: pick a partner API you can get keys for (e.g. an affiliate/product-search API) and implement a provider in `backend/app/providers/`.
