# Security notes

## Implemented
Backend-only PayPal credentials · bcrypt password hashing · JWT auth with ownership checks on every resource (foreign IDs return 404) · Pydantic validation on all inputs · ORM-only SQL · CORS allow-list · in-memory rate limits on auth, parse, search, proposals, decisions and payments · generic 500 responses · webhook signature verification (refuses all webhooks if `PAYPAL_WEBHOOK_ID` is unset) · idempotent order/capture (a unique-constraint race on order creation is rolled back and resolved against the database, and the winning order is returned only after checking it belongs to this user and proposal) · server-side logout/token revocation (`token_version`) · failed-login audit events without credentials · equal bcrypt cost for unknown e-mail and wrong password · approval expiry, binding and replay protection · fail-closed policy · prompt-injection tripwire + no-tool LLM · append-only audit log (ORM hooks raise on UPDATE/DELETE).

## Known limitations (hackathon MVP; do not call this production-grade)
1. JWT is stored in `localStorage` (XSS-exposed). Production should use httpOnly cookies + CSRF protection. Logout now revokes tokens server-side, but a stolen token stays valid until the user logs out or it expires (12 h by default); revocation is per user (all devices), not per session.
2. Rate limiter is per-process memory and keyed by `request.client.host`; use Redis for multiple instances, and behind a reverse proxy configure the proxy headers so clients are not all seen as one address.
3. Audit log is append-only only at application level. A DB superuser can alter it; there is no hash chain or signing. Do not claim immutability.
4. Injection detection is heuristic and can be evaded; the real protection is architectural (no LLM authority).
5. Risk scoring is a heuristic, not fraud detection.
6. Catalog is static demo data; no live retailer verification.
7. INR→USD uses a fixed demo rate, not live FX.
8. No email verification, MFA, password reset, or account lockout.
9. Webhook verification and PayPal flows are implemented per PayPal docs but were **not** exercised against live sandbox in the build environment.
10. SQLite concurrency tests do not prove behaviour under PostgreSQL row-locking; the code relies on conditional UPDATEs and optimistic versioning, which are portable, but verify on Postgres. Phase 1 ran the whole backend suite, including the concurrent create-order test, on PostgreSQL 16.2; Supabase itself and budget/capture races under real load are still unverified.
11. Agent codes are globally unique (a user can see "already exists" for another user's code).
12. Registration still answers `409 Email already registered` (it reveals that an address has an account). Login does not.
13. `auth.login_failed` events for unknown e-mails have no owner and are not visible through the API; they are bounded only by the login rate limit.

## Phase 2 notes
- Gemini cannot influence any authorization decision: it is not an input to the policy engine, and revalidation never calls it.
- Budget overspend by concurrent requests is prevented by a per-user lock plus state-derived reservations (tested with real threads on SQLite and PostgreSQL 16.2). It is not yet verified on Supabase's pooler; if you use a transaction-pooling connection string, confirm that row locks are held for the whole request (use a session-mode or direct connection).
- Approval decisions are claimed atomically and cannot be replayed; refused attempts are audited.
- Limits, expiry and blocklists are validated on the server; the UI checks are conveniences only.
