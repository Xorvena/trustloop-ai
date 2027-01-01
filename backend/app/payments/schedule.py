"""Persistent retry scheduling shared by payment orders, refunds, issues and notifications.

Ownership of SCHEDULING only: a claim is a lease (claim_token + next_check_at). It never decides what is financially true; that is
the job of the proposal lock and the forward-only rules in refunds.py / service.py. If a worker dies, the lease simply expires and
another instance claims the row again, so nothing can stay stuck. The same conditional UPDATE is used on PostgreSQL (a competing
UPDATE waits, re-checks the WHERE clause and matches nothing) and SQLite (writers are serialised)."""
import random
from datetime import timedelta

from sqlalchemy import or_, select, update

from app.core.config import get_settings
from app.database.session import SessionLocal
from app.models import new_id, utcnow

HOUR, DAY = 3600.0, 86400.0


def backoff(attempts: int, *, cap: float = HOUR, base: float = 60.0) -> timedelta:
    """Exponential with +/-20% jitter, never above `cap`."""
    seconds = min(base * 2 ** min(max(attempts - 1, 0), 20), cap)
    return timedelta(seconds=min(seconds * random.uniform(0.8, 1.2), cap))


def due(model, now):
    return or_(model.next_check_at.is_(None), model.next_check_at <= now)  # NULL <= now is not true in SQL


def candidates(model, eligible, limit: int = 100) -> list[str]:
    with SessionLocal() as db:
        return list(db.scalars(select(model.id).where(eligible, due(model, utcnow()))
                               .order_by(model.next_check_at.is_not(None), model.next_check_at, model.id).limit(limit)))


def _lease():
    return utcnow() + timedelta(seconds=get_settings().payment_lease_seconds)


def claim(model, row_id: str, eligible) -> tuple[str, int] | None:
    """Atomically take a due row. Returns (token, attempt number) or None. Committed before any network call."""
    token, now = new_id(), utcnow()
    with SessionLocal() as db:
        won = db.execute(update(model).where(model.id == row_id, eligible, due(model, now))
                         .values(next_check_at=_lease(), claim_token=token, check_attempts=model.check_attempts + 1)
                         .execution_options(synchronize_session=False)).rowcount == 1
        attempts = db.scalar(select(model.check_attempts).where(model.id == row_id)) if won else 0
        db.commit()
    return (token, attempts) if won else None


def renew(model, row_id: str, token: str) -> bool:
    """False once somebody else owns the row (or its status changed): stop working on it."""
    with SessionLocal() as db:
        ok = db.execute(update(model).where(model.id == row_id, model.claim_token == token).values(next_check_at=_lease())
                        .execution_options(synchronize_session=False)).rowcount == 1
        db.commit()
    return ok


def finish(model, row_id: str, token: str, next_check_at, **values) -> bool:
    """Only the current owner may reschedule; a stale worker's call matches nothing."""
    with SessionLocal() as db:
        ok = db.execute(update(model).where(model.id == row_id, model.claim_token == token)
                        .values(next_check_at=next_check_at, claim_token=None, **values)
                        .execution_options(synchronize_session=False)).rowcount == 1
        db.commit()
    return ok
