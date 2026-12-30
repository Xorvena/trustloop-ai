"""Shared locking and status bookkeeping for payment orders.

Every write that can affect the money state of a proposal (capture claim, recording PayPal evidence, cancel, authorization expiry,
revalidation failure) first takes the PROPOSAL row lock, re-reads, and only then writes. No lock is ever held across a PayPal call.
"""
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.audit import service as audit
from app.models import PaymentOrder, PurchaseProposal

# CREATED -> CAPTURING -> COMPLETED | UNKNOWN | MISMATCH | FAILED (or back to CREATED after a definitive refusal). CANCELLED: by the user.
# While an order is IN_FLIGHT, money may have moved: its proposal cannot be cancelled, expired or blocked, and keeps its budget.
IN_FLIGHT = ("CAPTURING", "UNKNOWN", "MISMATCH")


def order_for(db: Session, proposal_id: str) -> PaymentOrder | None:
    return db.scalars(select(PaymentOrder).where(PaymentOrder.proposal_id == proposal_id)
                      .execution_options(populate_existing=True)).first()


def lock_proposal(db: Session, proposal_id: str) -> tuple[PurchaseProposal, PaymentOrder | None]:
    """Row lock (PostgreSQL) / write lock (SQLite), held until commit or rollback. Call only with no unflushed changes to these rows.
    The no-op UPDATE bumps neither `version` nor `updated_at`."""
    db.execute(update(PurchaseProposal).where(PurchaseProposal.id == proposal_id)
               .values(updated_at=PurchaseProposal.updated_at).execution_options(synchronize_session=False))
    p = db.get(PurchaseProposal, proposal_id, populate_existing=True)
    return p, order_for(db, proposal_id)


def set_status(db: Session, po: PaymentOrder, status: str, *, actor: str, reason: str) -> None:
    if po.status == status:
        return
    audit.record(db, action="payment.order_status_changed", actor=actor, user_id=po.user_id, proposal_id=po.proposal_id,
                 details={"from": po.status, "to": status, "reason": reason, "paypal_order_id": po.paypal_order_id})
    po.status = status
