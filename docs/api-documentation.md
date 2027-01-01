# API

Interactive OpenAPI docs: `http://localhost:8000/docs`. Only `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/health` and `POST /api/payments/webhook` (authenticated by PayPal signature) are public; every other route requires `Authorization: Bearer <jwt>`. A test enumerates the OpenAPI schema and fails if any other route answers without a token.

| Area | Endpoints |
|---|---|
| Auth | `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/auth/me`, `POST /api/auth/logout` (revokes **all** of the user's tokens server-side via `users.token_version`; the old token then gets `401`) |
| Agents | `POST/GET /api/agents`, `GET/PATCH /api/agents/{id}`, `GET /api/agents/{id}/trust` |
| Policies | `POST /api/policies/parse` (draft only), `POST/GET /api/policies`, `GET/PATCH /api/policies/{id}`, `GET /api/merchants` |
| Products | `GET /api/products[?category&product_type&brand]`, `GET /api/products/categories`, `POST /api/products/search` |
| Proposals | `POST/GET /api/proposals`, `GET /api/proposals/{id}`, `POST /api/proposals/{id}/amend`, `POST /api/proposals/{id}/cancel` (unpaid only; frees budget) |
| Budget | `GET /api/budget` (used/remaining + the proposals holding it) |
| Evaluations | `POST /api/evaluations` (non-persisting what-if), `GET /api/evaluations/{proposal_id}` |
| Approvals | `GET /api/approvals/pending`, `POST /api/approvals/{id}/decision` `{decision: approve|reject}` |
| Payments | `GET /api/payments/config`, `POST /api/payments/create-order` `{proposal_id}`, `POST /api/payments/capture` `{paypal_order_id}`, `POST /api/payments/reconcile` `{paypal_order_id}` (look up and record; never captures), `POST /api/payments/webhook` |
| Reporting | `GET /api/transactions[?q&state&decision&agent_id&sort&order&limit&offset]`, `GET /api/transactions/{id}`, `GET /api/analytics/{overview,spending,agents}`, `GET /api/audit-logs` |
| Merchants | `GET /api/merchants`, `POST /api/merchants {name}` (user-initiated allowlist add, audited, idempotent) |
| Demo/meta | `POST /api/demo/seed`, `POST /api/demo/agents` (add missing demo agents), `GET /api/health`, `GET /api/health/gemini` (auth; checks the configured model exists for your key, no generation), `GET /api/health/gemini/probe[?models=a,b]` (auth, 3/min; tiny plain + structured request per model with latency and classified errors) |

Errors: `{ "error": "<code>", "detail": "<message>" }`. Notable codes: `approval_expired` (409), `approval_invalidated` (409), `revalidation_failed` (409, with `failures`), `approval_already_decided` (409), `paypal_not_configured` (503), `verification_failed` (502), `capture_failed` (402/502), `order_exists` (409), `order_conflict` (409: a PayPal order id that is already linked to a different purchase is never linked), `order_persist_failed` (503: nothing was saved; retrying `create-order` is safe and returns the same PayPal order).

Notes: `/api/proposals` takes only `agent_id` (public code), `product_id`, optional text; amount/merchant come from the catalog. `/api/proposals/{id}/amend` takes no fields: it re-reads price and merchant from the catalog and requires a new approval (sending `amount` or `merchant` returns 422). `/api/proposals/{id}/amend` and `/api/evaluations` are additions beyond the original list (needed for scenario 8 and what-if evaluation).

## Product and search schema
`Product`: `id, sku, name, brand, model, merchant, category, product_type, price, currency, description, specs{}, availability (in_stock|limited_stock|out_of_stock), image_url|null, image_source ("illustration"|"licensed_photo"|null), source`.

`POST /api/products/search {query}` returns:
`status` (`matches_found|no_exact_match|nothing_found`), `requirements`, `interpreted_as[]`, `unverifiable_terms[]`, `notes[]` (e.g. "'ASUS VivobookX16' isn't in the catalog."), `matches[]`, `alternatives[]` (each result has `checks[]`, `unmet[]`, `relation`, `kind`), `results[]` (matches then alternatives, backward compatible), and provenance fields:
`summary`, `summary_source` (`gemini|template`), `summary_model`, `summary_fallback_reason`, `summary_fallback_message`, `intent_source` (`gemini|heuristic`), `intent_model`, `intent_fallback_reason`, `intent_notes[]`.
Fallback reasons: `not_configured, model_not_found, invalid_api_key, permission_denied, rate_limited, upstream_error, network_error, bad_request, bad_output, contradicted_results, unknown_error`.

`POST /api/proposals` returns `409 product_unavailable` for out-of-stock products. Approval items now include `image_url`/`image_source`.

Search response additions: `provider_status[]` (`{provider, ok, count, new_products, code, message}`), per result `merchant_approved`, `unconfirmed_terms[]`. `GET /api/products/categories` now includes provider categories. `POST /api/policies/parse` returns `source` (`gemini|heuristic_fallback`), `model`, `fallback_reason`, `fallback_message` (it falls back to the rule-based parser, labelled, when Gemini fails).

Search/parse responses also include `summary_used_fallback_model`, `intent_used_fallback_model` / `used_fallback_model`: true when `GEMINI_FALLBACK_MODEL` answered (the `*_model` field always names the model that actually answered). New Gemini fallback reason: `recently_unavailable` (call skipped by the circuit breaker).

`POST /api/products/search` also returns `gemini_status` (`primary_model`, `fallback_model`, `primary_cooling_down_seconds`, `primary_last_failure{code,message,seconds_ago}`) when Gemini is configured. `GET /api/payments/config` includes `disable_funding`. `GET /api/analytics/spending` daily rows include `closed` (rejected/expired/cancelled/failed).

## Authentication details
- Tokens are HS256 JWTs with claims `sub` (user id), `exp` and `tv` (token version). A token is accepted only if `exp` and `sub` are present and `tv` equals the user's current `token_version`. Tokens issued before migration 0003 have no `tv` and count as version 0, so deploying the migration signs nobody out.
- `POST /api/auth/logout` increments `token_version` atomically (so every session on every device is revoked) and writes a `user.logout` audit event.
- Failed logins write an `auth.login_failed` audit event containing only `{reason, email_ref}`; `email_ref` is a keyed (HMAC) 16-hex reference, never the e-mail or password. The event is attached to the account only if it exists, so owners can see attempts against their own account in `GET /api/audit-logs`. Unknown-email and wrong-password logins return the identical `401` body and perform the same bcrypt work.

## Phase 2: governance additions
- **Policy** (`POST/PATCH /api/policies`): new optional fields `daily_limit` (rolling 24 h, all agents), `weekly_limit` (rolling 7 days), `expires_at` (timezone-aware ISO 8601, must be in the future; a naive timestamp is `422`), and `blocked_merchants` (list; case-insensitive, whitespace-normalised). On PATCH an explicit `null` removes `daily_limit`, `weekly_limit` or `expires_at`; `null` for any other field is `422`. Limits must be positive, at most `max_budget`, and `daily_limit <= weekly_limit`. A merchant on both `approved_merchants` and `blocked_merchants` is `422`. `POST /api/merchants` for a blocked merchant is `409`. Responses add `blocked_merchants`, the limits, `expires_at` and `lifecycle` (`active`, `inactive`, `expired`). An expired policy fails closed: every purchase is `BLOCKED` with an explicit reason, and re-activating it requires a future `expires_at`.
- **Agent** (`POST/PATCH /api/agents`): optional `daily_limit` and `weekly_limit` (PATCH `null` removes). They apply in addition to the policy limits; the stricter one blocks.
- **`GET /api/budget`** adds `reserved`, `spent`, `limits {overall, daily, weekly}` (each `{limit, used, remaining}` or `null`), `policy_lifecycle`, `policy_expires_at`; `committed` = `reserved + spent`. Items include pending approvals (`holds_budget_as`: `reserved` or `spent`).
- **`governance` object** on `GET /api/proposals/{id}`, the create/amend responses, `GET /api/approvals/pending` and transaction details: `decision`, `decided_by` (always the deterministic engine), `rules`, `why_not_auto_approved`, `risk` (deterministic score, level, signals, thresholds), `budget` (reserved, spent, every limit incl. the agent's), `policy`, and a separate `advisory` section (Gemini remarks with `points: 0`, plus a note that they never decide).
- **Approval errors:** `404 approval_not_found` (also for other users' approvals), `409 approval_already_decided` (replay or lost a concurrent decision), `410 approval_expired`, `409 approval_invalidated` (details changed), `409 invalid_state`, `409 revalidation_failed` (policy, budget or limits no longer allow it; includes the failed rules). A payment whose revalidation fails after a PayPal order exists moves the proposal to `FAILED` and retires the order.
- **Risk-score provenance.** Every `risk` object (proposal, approval, transaction detail, `GET /api/evaluations/{id}`) carries `score_basis`: `deterministic` (explicitly recorded; rule signals only) or `legacy` (recorded before Phase 2, when Gemini advisory points could be part of the score; the stored value is returned unchanged). Legacy objects also carry `advisory_points_on_file` (the RAW points recorded on their AI remarks, as stored) and `advisory_points_max_included` (the most the AI could have added to the stored score: `min(raw, 15)`, because Phase 1 capped Gemini's total contribution at 15; the exact amount added was never recorded). Both are 0 for a `deterministic` object. In the `governance` object, `risk.source` is `deterministic` or `legacy_unverified`, `risk.note` explains a legacy score, and `decided_by` is `policy_engine_with_legacy_risk_score` for a decision taken with a legacy score. `POST /api/evaluations` (what-if, never stored) always returns a fresh `deterministic` score. Only the exact stored value `deterministic` is reported as deterministic. Dashboard `risk_alerts` carry `score_basis` as well.

## Phase 3: payment states
- `capture` and `reconcile` return `202` with `payment_status: "PENDING"` when the outcome is not confirmed. `202` is not success: do not ask the buyer to pay again.
- `reconcile` returns `payment_status: "NOT_CAPTURED"` when PayPal has taken nothing.
- New error codes: `payment_in_flight` (409: cancel or create-order while a payment is unresolved), `order_not_approved` (409), `lookup_failed` (503). `capture_failed` is `402` for a declined funding source (restart PayPal checkout). `verification_failed` (502) now leaves the proposal `PAYPAL_ORDER_CREATED` with the order `MISMATCH`.
- Phase 3: transaction rows and proposals include `payment_order_status`; transaction detail adds `refunds` and `verification_needed`; `reconcile` adds `refund_check` for captured payments. Webhooks and refunds: see [payments.md](payments.md).
- A completed-capture webhook answers `503` while the capture cannot be confirmed, so PayPal redelivers it.
- Settings: `PAYMENT_SWEEPER_ENABLED` (default `true`), `PAYMENT_SWEEPER_INTERVAL_SECONDS` (60), `PAYMENT_CAPTURE_GRACE_SECONDS` (120; keep well above the PayPal HTTP timeout).
