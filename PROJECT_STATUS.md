# PROJECT_STATUS

_Built in a sandbox with no Gemini key, PayPal credentials, PostgreSQL, browser, or internet access to Google/PayPal/DummyJSON. Nothing was pushed._

## Phase 1: reliability and verification (this patch)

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
| Gemini signals feed the numeric risk score that governance thresholds read | **P: open finding** | see below; behaviour deliberately **unchanged** in this patch |
| Frontend: logout calls the server | C | component/unit tests; not viewed in a real browser |
| PostgreSQL | C for migrations + full backend suite on PostgreSQL 16.2 (embedded); U for Supabase | see Tests |
| Responsive layout, theme persistence, charts, product images | U | build, typecheck and component tests pass; **no real-browser check was possible for this phase** |

### Open finding (not changed in Phase 1): Gemini and the risk score
`proposals._risk` adds up to +15 points of Gemini "advisory" signals to the deterministic score, and the policy engine reads that combined number for `risk_review` (60) and `risk_block` (90). Measured with the real engine: a deterministic score of 75 gives `REVIEW` (human approval); two Gemini "high" signals make it 90 and the decision becomes `BLOCKED`. Gemini is also re-queried when an approval or payment is revalidated, so the same proposal can be scored differently at different steps. A separate, approval-gated change is proposed in the Phase 1 report.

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

## Tests actually executed
- Backend `pytest`: **257 passed, 0 failed** on SQLite, and **257 passed** against PostgreSQL 16.2 via `TEST_DATABASE_URL` (167 existing tests untouched + 90 new). Gemini and PayPal are mocked/fake in all of them.
- Frontend `vitest`: **46 passed** (43 existing + 3 new; the earlier "41" in these docs was stale); `tsc --noEmit` clean; `next build` succeeded.
- Alembic on PostgreSQL 16.2: `upgrade head`, `downgrade 0002`, `upgrade head`, `alembic check` (no drift); a pre-0003 user row reads `token_version = 0`.
- **Not executed:** real Gemini calls, real PayPal sandbox, Supabase, a real browser.
- Real-browser (headless Chromium) checks of the real app: image clipping, the approve-without-paying -> BLOCKED -> cancel -> unblocked flow, chart hover cursor, PayPal container transparency (with a stub iframe: the real PayPal SDK can't load here), transactions table.
- Live uvicorn runs: provider reachable (local stand-in) returned provider products with image URLs, INR prices and `merchant_approved`; provider unreachable returned a clear `network_error` status.

## NOT verified
- A real Gemini call with your key (use `GET /api/health/gemini`). 503/504 handling was tested against a local server that imitates those errors, not against Google itself. The default `gemini-3.8-flash` is confirmed only against the docs' model list.
- The real dummyjson.com API (field names follow its public docs; image host assumed `*.dummyjson.com`, restricted by validation. If photos don't show, check the browser console and the `image_url` host).
- Real PayPal sandbox, PostgreSQL/Supabase execution of migration 0002, deployment, browser/E2E, visual review of the new screens.

## Known limitations
- Provider items are fake products from a fake merchant; prices converted at a demo FX rate; descriptions can be odd. Provider products lack structured specs, so spec filters (RAM, sizes) show them only as alternatives.
- The rule-based parser is heuristic English-only.
- Pending proposals don't reserve budget; amend endpoint has no UI; agent codes are globally unique.
- Existing users must run `alembic upgrade head` (0002) and restart; set `GEMINI_MODEL=gemini-3.8-flash`.

## Next steps
1. Restart the backend; open `/api/health/gemini`; confirm "Generated by Gemini" appears in a search and in Policy Builder.
2. Click **Add demo agents**; search "perfume under 5000" and check photos load (needs internet from the backend).
3. Real PayPal sandbox purchase end to end; webhook with a public URL.
4. If you want real retailer data: pick a partner API you can get keys for (e.g. an affiliate/product-search API) and implement a provider in `backend/app/providers/`.
