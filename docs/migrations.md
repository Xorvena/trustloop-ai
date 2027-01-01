# Database migrations

Alembic revisions form a single chain; each has exactly one predecessor and a working `downgrade`.
Run `alembic upgrade head` from `backend/` after pulling. `Base.metadata.create_all` is only used for local SQLite.

## Revision chain and reserved numbers

| Revision | Status | Content | Planned phase |
|---|---|---|---|
| `0001` | applied | initial schema | base |
| `0002` | applied | product brand/model/type/availability/image columns | base |
| `0003` | **Phase 1** | `users.token_version` (server-side logout), default 0 | 1 |
| `0004` | **Phase 2** | `policies.daily_limit/weekly_limit/expires_at`, `agents.daily_limit/weekly_limit` (all nullable), table `blocked_merchants`. Scheduled activation (`starts_at`) and merchant-specific limits are deferred. | 2 |
| `0005` | **Phase 2** | `risk_assessments.score_basis` (nullable; risk-score provenance, see below). Its own revision so a database already at `0004` upgrades normally. | 2 |
| `0006` | **Phase 3** | `refunds`, `reconciliation_issues`, `notification_outbox`; schedule columns on `payment_orders`; `webhook_events.outcome`/`resource_id`. Upgrade additive, downgrade destructive. Upgrade, downgrade, re-upgrade and model match are tested on SQLite and PostgreSQL. | 3 |
| `0007` | free | the earlier risk-feature reservation moves here if still needed | - |
| `0008` | reserved | hash-chained audit columns | 5 |

The numbers are reserved so phases cannot create conflicting revisions. If phases are delivered in a different order, a later
patch must set `down_revision` to whatever is the then-current head and take the next free number; update this table in the same patch.
Never edit a revision that has shipped.

## Rules
- New columns on existing tables need a `server_default` (or be nullable) so existing rows stay valid.
- Use `op.batch_alter_table` (as the existing revisions do) so SQLite works too.
- Verify with: `alembic upgrade head`, `alembic downgrade -1`, `alembic upgrade head`, then `alembic check` (reports model/migration drift).

## Verified for 0003
Run on PostgreSQL 16.2 (embedded server) and SQLite: upgrade 0001→0003, downgrade to 0002, upgrade again, `alembic check` reports no drift,
and a user row created before the migration reads `token_version = 0` afterwards.

## Verified for 0004
Run on PostgreSQL 16.2 (embedded server) and SQLite: `upgrade head`, `downgrade 0003`, `upgrade head`, `alembic check` (no drift), exactly one head (`0005` at that time). Rows created at revision 0003 (a user, an agent and a policy) were present after the upgrade with `NULL` limits and expiry, and were intact after downgrading again. All new columns are nullable (NULL = "not set"), so existing policies and agents behave exactly as before.

### Risk-score provenance (`risk_assessments.score_basis`, revision 0005)
Phase 1 stored risk scores that could include up to 15 points of Gemini advisory remarks. The column is added as `NULL` for every existing row and is **not backfilled**: nothing recorded says whether a given historical score included AI points, so those rows are reported as `legacy` and keep their stored score, level and decision. Phase 2 writes `deterministic` explicitly. Verified on PostgreSQL 16.2 and SQLite: a row created at revision 0003 (score 38, AI remarks carrying 8 points) kept its score and remarks with `score_basis = NULL` after upgrading, and was intact after downgrading; a database already stamped `0004` (with a saved limit and a risk row) gained the column through a plain `alembic upgrade head` with its data untouched.

### Upgrading
Always `alembic upgrade head`. A database at `0003` runs 0004 then 0005; one that already ran 0004 from an earlier delivery of this phase runs only 0005. No manual SQL is needed in either case.
