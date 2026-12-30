"""In-process recovery of unresolved captures. It only LOOKS UP orders at PayPal and records the result; it never initiates a capture.

Safe with several application instances: recording takes the proposal row lock and is idempotent, so a duplicate sweep costs one
extra PayPal GET and nothing else."""
import asyncio
import logging
import threading

from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.errors import ServiceError
from app.database.session import SessionLocal
from app.models import PaymentOrder
from app.payments import service

log = logging.getLogger("trustloop.payments")
BATCH = 100


def sweep_once(stop: threading.Event | None = None) -> int:
    """Check unresolved orders once. Returns how many were looked up."""
    s = get_settings()
    with SessionLocal() as db:  # random order: orders that stay unresolved cannot starve the others
        ids = list(db.scalars(select(PaymentOrder.id).where(PaymentOrder.status.in_(("CAPTURING", "UNKNOWN")))
                              .order_by(func.random()).limit(BATCH)))
    checked = 0
    for po_id in ids:
        if stop is not None and stop.is_set():
            break
        try:
            with SessionLocal() as db:
                po = db.get(PaymentOrder, po_id)
                if po.status == "CAPTURING" and not service.capture_is_stale(db, po, s.payment_capture_grace_seconds):
                    continue  # a request is probably still working on it
                service.reconcile(db, po, actor="sweeper")
                checked += 1
        except ServiceError as exc:  # resolved as declined / mismatch: already recorded and committed
            checked += 1
            log.info("sweep of payment order %s: %s", po_id, exc.code)
        except Exception as exc:  # one bad order (or missing credentials) must not stop the rest
            log.warning("sweep of payment order %s failed (%s)", po_id, type(exc).__name__)
    return checked


async def run(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(sweep_once, stop)
        except Exception as exc:  # e.g. database briefly unavailable: try again next interval
            log.warning("payment sweep failed (%s)", type(exc).__name__)
        await asyncio.to_thread(stop.wait, get_settings().payment_sweeper_interval_seconds)
