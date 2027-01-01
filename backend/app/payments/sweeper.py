"""Scheduled recovery. It only LOOKS UP things at PayPal and records the result; it never initiates a capture or a refund.

Every unit of work is claimed (schedule.py) just before it is processed, so instances do not duplicate work within a lease and a
crashed worker's rows come back on their own. Lanes: unresolved captures, refund watches, pending refunds, open issues, alerts."""
import asyncio
import logging
import threading
from datetime import timedelta

from sqlalchemy import and_, exists, select, update

from app.core.config import get_settings
from app.core.errors import ServiceError
from app.database.session import SessionLocal
from app.models import PaymentOrder, ReconciliationIssue, Refund, Transaction, as_utc, utcnow
from app.notifications import outbox
from app.payments import issues, refunds, schedule, service
from app.payments.schedule import DAY, HOUR, backoff

log = logging.getLogger("trustloop.payments")

UNRESOLVED = PaymentOrder.status.in_(("CAPTURING", "UNKNOWN"))
WATCHED = and_(PaymentOrder.status == "COMPLETED", PaymentOrder.refund_watch_until.is_not(None),
               PaymentOrder.refund_watch_closed_at.is_(None))
# a refund whose data is permanently unusable stops being polled; its open issue keeps it visible
PENDING_REFUND = and_(Refund.status == "PENDING", ~exists().where(
    ReconciliationIssue.resource_id == Refund.paypal_refund_id, ReconciliationIssue.kind == "refund_invalid",
    ReconciliationIssue.status == "OPEN", ReconciliationIssue.auto_retry.is_(False)))
RETRYABLE_ISSUE = and_(ReconciliationIssue.status == "OPEN", ReconciliationIssue.auto_retry.is_(True),
                       ReconciliationIssue.kind.in_(refunds.REFUND_PROBLEMS))
FAILURES_BEFORE_ISSUE = 10  # about 17 hours of exponential backoff


def _cap(created_at) -> float:
    return DAY if utcnow() - as_utc(created_at) > timedelta(days=7) else HOUR


def _capture(po_id: str, token: str, attempts: int) -> None:
    s = get_settings()
    with SessionLocal() as db:
        po = db.get(PaymentOrder, po_id)
        if po.status == "CAPTURING" and not service.capture_is_stale(db, po, s.payment_capture_grace_seconds):
            schedule.finish(PaymentOrder, po_id, token, utcnow() + timedelta(seconds=s.payment_capture_grace_seconds),
                            check_attempts=0)
            return  # a request is probably still working on it
        try:
            service.reconcile(db, po, actor="sweeper")
        except ServiceError as exc:  # resolved as declined / mismatch: already recorded and committed
            log.info("sweep of payment order %s: %s", po_id, exc.code)
        po = db.get(PaymentOrder, po_id, populate_existing=True)
        if po.status in ("CAPTURING", "UNKNOWN"):
            if attempts >= FAILURES_BEFORE_ISSUE:
                issues.report(db, "capture_unresolved", po.paypal_order_id, proposal_id=po.proposal_id, details={"status": po.status})
                db.commit()
            schedule.finish(PaymentOrder, po_id, token, utcnow() + backoff(attempts, cap=_cap(po.created_at)))


def _watch(po_id: str, token: str, attempts: int) -> None:
    with SessionLocal() as db:
        po = db.get(PaymentOrder, po_id)
        proposal_id, order_id, deadline = po.proposal_id, po.paypal_order_id, as_utc(po.refund_watch_until)
        try:
            clean = refunds.sync_payment(db, proposal_id, actor="sweeper", renew=lambda: schedule.renew(PaymentOrder, po_id, token))
            refunds.close_watch_if_done(db, proposal_id, clean)
        except refunds.Transient as exc:  # a failed lookup NEVER closes a watch
            db.rollback()
            overdue = utcnow() >= deadline
            if overdue or attempts >= FAILURES_BEFORE_ISSUE or exc.configuration:
                issues.report(db, "refund_watch_failing", order_id, proposal_id=proposal_id,
                              details={"code": str(exc)[:80], "overdue": overdue})
                db.commit()
            schedule.finish(PaymentOrder, po_id, token, utcnow() + backoff(attempts, cap=DAY))
            return
    schedule.finish(PaymentOrder, po_id, token, utcnow() + backoff(20, cap=DAY), check_attempts=0)


def _refund(row_id: str, token: str, attempts: int) -> None:
    with SessionLocal() as db:
        row = db.get(Refund, row_id)
        refund_id, created = row.paypal_refund_id, row.created_at
        proposal_id = db.get(Transaction, row.transaction_id).proposal_id
        try:
            refunds.sync_refund(db, refund_id, actor="sweeper")
        except (refunds.Invalid, refunds.Unmatched, refunds.Transient) as exc:  # the refund stays PENDING
            db.rollback()
            if isinstance(exc, refunds.Invalid):
                issues.report(db, "refund_invalid", refund_id, proposal_id=proposal_id,
                              details={"code": exc.code, "observed": exc.observed}, auto_retry=True)
            elif attempts >= FAILURES_BEFORE_ISSUE:
                issues.report(db, "refund_lookup_failed", refund_id, proposal_id=proposal_id, details={"code": str(exc)[:80]})
            db.commit()
    schedule.finish(Refund, row_id, token, utcnow() + backoff(attempts, cap=_cap(created)))  # no-op if the status changed


def _issue(row_id: str, token: str, attempts: int) -> None:
    with SessionLocal() as db:
        issue = db.get(ReconciliationIssue, row_id)
        resource, first_seen = issue.resource_id, as_utc(issue.first_seen_at)
        confirmations = (600.0, HOUR)  # after the first check: 10 minutes, then 1 hour, then stop
        next_at, extra = utcnow() + backoff(attempts, cap=HOUR), {}
        try:
            refunds.sync_refund(db, resource, actor="sweeper")  # success resolves the issue
        except (refunds.Invalid, refunds.Unmatched):
            db.rollback()
            if attempts > len(confirmations):
                extra, next_at = {"auto_retry": False}, None
            else:
                next_at = utcnow() + timedelta(seconds=confirmations[attempts - 1])
        except refunds.NotFound:
            db.rollback()
            if utcnow() - first_seen > timedelta(days=3):
                next_at = utcnow() + timedelta(days=7)
        except refunds.Transient:
            db.rollback()
    schedule.finish(ReconciliationIssue, row_id, token, next_at, **extra)


def stamp_watch_deadlines(limit: int = 100) -> None:
    """Payments captured before 0006 get their deadline once; the first writer wins."""
    with SessionLocal() as db:
        rows = db.execute(select(PaymentOrder.id, Transaction.receipt, Transaction.created_at)
                          .join(Transaction, Transaction.proposal_id == PaymentOrder.proposal_id)
                          .where(PaymentOrder.status == "COMPLETED", PaymentOrder.refund_watch_until.is_(None)).limit(limit)).all()
        for po_id, receipt, created_at in rows:
            start = (receipt or {}).get("create_time") or as_utc(created_at).isoformat()
            db.execute(update(PaymentOrder).where(PaymentOrder.id == po_id, PaymentOrder.refund_watch_until.is_(None))
                       .values(refund_watch_until=refunds.watch_deadline(start)).execution_options(synchronize_session=False))
        db.commit()


LANES = ((PaymentOrder, UNRESOLVED, _capture), (Refund, PENDING_REFUND, _refund), (PaymentOrder, WATCHED, _watch),
         (ReconciliationIssue, RETRYABLE_ISSUE, _issue))


def sweep_once(stop: threading.Event | None = None) -> int:
    """Process due work once. Returns how many items were claimed."""
    stamp_watch_deadlines()
    done = 0
    for model, eligible, job in LANES:
        for row_id in schedule.candidates(model, eligible):
            if stop is not None and stop.is_set():
                return done
            try:
                claimed = schedule.claim(model, row_id, eligible)
                if claimed:
                    done += 1
                    job(row_id, *claimed)
            except Exception as exc:  # one bad row must not stop the rest; its lease expires and it is retried
                log.warning("sweep %s %s failed (%s)", model.__tablename__, row_id, type(exc).__name__)
    outbox.deliver_due(stop)
    return done


async def run(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(sweep_once, stop)
        except Exception as exc:  # e.g. database briefly unavailable: try again next interval
            log.warning("payment sweep failed (%s)", type(exc).__name__)
        await asyncio.to_thread(stop.wait, get_settings().payment_sweeper_interval_seconds)
