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
| `0005` | reserved, only if needed | risk/anomaly feature storage | 3 |
| `0006` | reserved | refunds, webhook payload/event persistence | 4 |
| `0007` | reserved | hash-chained audit columns | 5 |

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
Run on PostgreSQL 16.2 (embedded server) and SQLite: `upgrade head`, `downgrade 0003`, `upgrade head`, `alembic check` (no drift), exactly one head. Rows created at revision 0003 (a user, an agent and a policy) were present after the upgrade with `NULL` limits and expiry, and were intact after downgrading again. All new columns are nullable (NULL = "not set"), so existing policies and agents behave exactly as before.
