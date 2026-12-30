"""Payment execution. Only this module (never the LLM) can create or capture PayPal orders."""
import logging
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.approvals import service as approvals
from app.audit import service as audit
from app.core.config import get_settings
from app.core.errors import ServiceError
from app.models import (Approval, ApprovalStatus, AuditLog, PaymentOrder, ProposalState as S, PurchaseProposal, Transaction,
                        WebhookEvent, as_utc, utcnow)
from app.payments import paypal
from app.payments.state import IN_FLIGHT, lock_proposal, order_for, set_status
from app.services import proposals as proposal_svc
from app.services import state_machine as sm
from app.services import trust

log = logging.getLogger("trustloop.payments")
Q = Decimal("0.01")


def charge_amount(amount: Decimal, currency: str) -> tuple[Decimal, str]:
    """Convert the authoritative DB amount into the PayPal settlement currency (server-side only)."""
    s = get_settings()
    if currency == s.paypal_currency:
        return amount.quantize(Q), currency
    if currency == "INR":
        return (amount / s.inr_per_unit_paypal_currency).quantize(Q, ROUND_HALF_UP), s.paypal_currency
    raise ServiceError(422, "unsupported_currency", f"No conversion from {currency} to {s.paypal_currency} configured.")


def _own_proposal(db: Session, user_id: str, proposal_id: str) -> PurchaseProposal:
    p = db.get(PurchaseProposal, proposal_id)
    if not p or p.user_id != user_id:
        raise ServiceError(404, "proposal_not_found", "Proposal not found.")
    return p


def authorization_for(db: Session, p: PurchaseProposal) -> Approval:
    a = db.scalars(select(Approval).where(Approval.proposal_id == p.id, Approval.status == ApprovalStatus.APPROVED.value)
                   .order_by(Approval.created_at.desc())).first()
    if not a:
        raise ServiceError(403, "no_authorization", "No valid authorization record for this proposal.")
    return a


def revalidate_for_execution(db: Session, p: PurchaseProposal) -> Approval:
    """Server-side gate before ANY money operation: state, authorization, expiry, binding, hard policy rules.

    Takes the proposal lock (the caller commits). Never changes anything while a capture is in flight."""
    p, po = lock_proposal(db, p.id)
    if po and po.status in IN_FLIGHT:
        raise ServiceError(409, "payment_in_flight", "A payment for this purchase is already being processed.")
    if p.state not in (S.AUTHORIZED.value, S.PAYPAL_ORDER_CREATED.value):
        raise ServiceError(409, "invalid_state", f"Proposal is {p.state}; payment is not permitted.")
    a = authorization_for(db, p)
    if approvals.is_expired(a):
        if po and po.status == "CREATED":
            set_status(db, po, "FAILED", actor="system", reason="authorization expired before payment")
        sm.transition(db, p, S.EXPIRED, actor="system", reason="authorization expired before payment")
        audit.record(db, action="payment.rejected_expired", actor="system", user_id=p.user_id, proposal_id=p.id, details={"approval_id": a.id})
        db.commit()
        raise ServiceError(409, "approval_expired", "Authorization expired before payment; a new proposal is required.")
    if not approvals.binding_ok(a, p):
        approvals.invalidate_open(db, p, "binding mismatch at payment time", "system")
        db.commit()
        raise ServiceError(409, "approval_invalidated", "Transaction details changed after approval; approval is invalid.")
    failures = proposal_svc.revalidation_failures(db, p)
    if failures:
        # AUTHORIZED can still be BLOCKED; once a PayPal order exists the only terminal exit is FAILED (and the order is retired so it
        # can no longer be captured). Either way the proposal stops holding budget and the caller gets the same clear 409.
        target = S.BLOCKED if p.state == S.AUTHORIZED.value else S.FAILED
        if target == S.FAILED:
            if po and po.status == "CREATED":
                set_status(db, po, "FAILED", actor="system", reason="revalidation failed before payment")
        sm.transition(db, p, target, actor="system", reason="revalidation failed before payment")
        audit.record(db, action="payment.rejected_revalidation", actor="system", user_id=p.user_id, proposal_id=p.id, details={"failures": failures})
        db.commit()
        raise ServiceError(409, "revalidation_failed", "Policy revalidation failed; payment blocked.", {"failures": failures})
    return a


def _reuse_existing_order(db: Session, p: PurchaseProposal, user_id: str, existing: PaymentOrder) -> dict:
    """Hand back an order that already exists for this proposal, but only if it really is this user's order for this proposal."""
    if existing.proposal_id != p.id or existing.user_id != user_id or p.user_id != user_id:
        raise ServiceError(409, "order_conflict", "The payment order does not belong to this proposal.")
    if p.state == S.PAYPAL_ORDER_CREATED.value and existing.status == "CREATED":
        revalidate_for_execution(db, p)
        return _order_view(existing)  # idempotent: same order, no second PayPal order
    revalidate_for_execution(db, p)  # unchanged behaviour: state/authorization problems are reported before "order exists"
    raise ServiceError(409, "order_exists", "A payment order already exists for this proposal.")


def create_order(db: Session, user_id: str, proposal_id: str) -> dict:
    p = _own_proposal(db, user_id, proposal_id)
    existing = db.scalars(select(PaymentOrder).where(PaymentOrder.proposal_id == p.id)).first()
    if existing:
        return _reuse_existing_order(db, p, user_id, existing)
    a = revalidate_for_execution(db, p)
    policy_id = p.policy_id
    db.rollback()  # release the proposal lock before calling PayPal (nothing has been written yet)
    p.policy_id = policy_id
    amount, cur = charge_amount(p.amount, p.currency)  # authoritative amount from DB, never from the browser
    client = paypal.get_client()
    try:
        # PayPal-Request-Id makes this idempotent at PayPal: a retry (or a concurrent twin) for the same proposal returns the SAME order id.
        order = client.create_order(reference_id=p.id, amount=amount, currency=cur, description=p.product_name,
                                    request_id=f"trustloop-order-{p.id}")
    except paypal.PayPalError as exc:
        audit.record(db, action="payment.order_failed", actor="paypal", user_id=user_id, proposal_id=p.id,
                     details={"status": exc.status, "issues": exc.issues})
        db.commit()
        detail = f" ({', '.join(exc.issues)})" if exc.issues else (f" (HTTP {exc.status})" if exc.status else "")
        raise ServiceError(502, "paypal_error", f"PayPal rejected the order request{detail}.", {"issues": exc.issues}) from exc
    paypal_order_id = order["id"]
    po = PaymentOrder(proposal_id=p.id, user_id=user_id, paypal_order_id=paypal_order_id, charge_amount=amount, charge_currency=cur)
    # Persist the order row FIRST and on its own, so a unique-constraint race (concurrent twin request, or a retry after an
    # interrupted attempt) surfaces here, where it is handled, and not later inside the state transition's flush.
    db.add(po)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()  # the session is unusable after a failed flush: discard it and start from fresh database state
        return _resolve_order_race(db, user_id, proposal_id, paypal_order_id)
    except SQLAlchemyError as exc:  # any other database failure on the insert (connection loss, data error, ...)
        raise _order_persist_failed(db, proposal_id, exc) from exc
    try:
        a.consumed_at = utcnow()
        sm.transition(db, p, S.PAYPAL_ORDER_CREATED, actor="payments", reason="PayPal order created")
        audit.record(db, action="payment.order_created", actor="payments", user_id=user_id, proposal_id=p.id,
                     details={"paypal_order_id": paypal_order_id, "charge_amount": str(amount), "charge_currency": cur})
        db.commit()
    except IntegrityError:
        db.rollback()
        return _resolve_order_race(db, user_id, proposal_id, paypal_order_id)
    except SQLAlchemyError as exc:
        raise _order_persist_failed(db, proposal_id, exc) from exc
    return _order_view(po)


def _order_persist_failed(db: Session, proposal_id: str, exc: SQLAlchemyError) -> ServiceError:
    """Shared by every database failure while saving a new order (other than the unique-constraint race, which is resolved instead).

    Nothing was committed: roll the session back, then report a retryable 503. The PayPal order may already exist, but retrying is
    safe because PayPal returns the same order for the same PayPal-Request-Id and it is linked to the proposal on the retry."""
    db.rollback()
    log.warning("create_order persistence failed for proposal %s (%s); a retry is safe", proposal_id, type(exc).__name__)
    return ServiceError(503, "order_persist_failed", "The payment order could not be saved. Please retry; no duplicate order will be created.")


def _resolve_order_race(db: Session, user_id: str, proposal_id: str, paypal_order_id: str) -> dict:
    """After a rolled-back unique violation: reload everything from the database and decide safely."""
    p = _own_proposal(db, user_id, proposal_id)
    existing = db.scalars(select(PaymentOrder).where(PaymentOrder.proposal_id == p.id)).first()
    if existing is not None:
        if existing.paypal_order_id != paypal_order_id:
            # PayPal gave this request a different order than the one we stored (e.g. its idempotency window lapsed). The stored one is
            # authoritative; the extra PayPal order was never approved by anyone and is only flagged for reconciliation.
            audit.record(db, action="payment.orphan_order_detected", actor="payments", user_id=user_id, proposal_id=p.id,
                         details={"stored_order_id": existing.paypal_order_id, "orphan_order_id": paypal_order_id})
            db.commit()
        return _reuse_existing_order(db, p, user_id, existing)
    # No order for this proposal, yet the PayPal order id is already taken: it belongs to some other proposal. Never link it.
    log.error("PayPal order id collision for proposal %s", proposal_id)
    audit.record(db, action="payment.order_conflict", actor="payments", user_id=user_id, proposal_id=p.id,
                 details={"paypal_order_id": paypal_order_id, "note": "order id already linked to a different proposal; not linked"})
    db.commit()
    raise ServiceError(409, "order_conflict", "PayPal returned an order that is already linked to another purchase; nothing was linked.")


def _order_view(po: PaymentOrder) -> dict:
    return {"paypal_order_id": po.paypal_order_id, "proposal_id": po.proposal_id, "charge_amount": str(po.charge_amount),
            "charge_currency": po.charge_currency, "status": po.status}


def _receipt_view(t: Transaction, already: bool) -> dict:
    return {"transaction_id": t.id, "proposal_id": t.proposal_id, "paypal_order_id": t.paypal_order_id,
            "paypal_capture_id": t.paypal_capture_id, "amount": str(t.amount), "currency": t.currency,
            "charge_amount": str(t.charge_amount), "charge_currency": t.charge_currency, "payment_status": t.payment_status,
            "already_captured": already}


# ---------------------------------------------------------------- capture and reconciliation
def _own_order(db: Session, user_id: str, paypal_order_id: str) -> PaymentOrder:
    po = db.scalars(select(PaymentOrder).where(PaymentOrder.paypal_order_id == paypal_order_id, PaymentOrder.user_id == user_id)).first()
    if not po:
        raise ServiceError(404, "order_not_found", "Payment order not found.")
    return po


def _transaction(db: Session, proposal_id: str) -> Transaction | None:
    return db.scalars(select(Transaction).where(Transaction.proposal_id == proposal_id)).first()


def _pending_view(po: PaymentOrder) -> dict:
    return {**_order_view(po), "payment_status": "PENDING", "already_captured": False,
            "detail": "The payment outcome is not confirmed yet. Do not pay again; it will be checked automatically."}


def _mismatch_error() -> ServiceError:
    return ServiceError(502, "verification_failed", "Payment response did not match our records; flagged for reconciliation.")


def _last_attempt(db: Session, proposal_id: str) -> AuditLog | None:
    return db.scalars(select(AuditLog).where(AuditLog.proposal_id == proposal_id, AuditLog.action == "payment.capture_started")
                      .order_by(AuditLog.timestamp.desc())).first()


def capture_is_stale(db: Session, po: PaymentOrder, grace_seconds: float) -> bool:
    """True once no request can reasonably still be waiting on PayPal for this order."""
    last = _last_attempt(db, po.proposal_id)
    return last is None or (utcnow() - as_utc(last.timestamp)).total_seconds() >= grace_seconds


def capture(db: Session, user_id: str, paypal_order_id: str) -> dict:
    po = _own_order(db, user_id, paypal_order_id)
    grace = get_settings().payment_capture_grace_seconds
    done = _transaction(db, po.proposal_id)
    if done:  # duplicate capture request: no second PayPal call
        return _receipt_view(done, True)
    if po.status == "CAPTURING" and not capture_is_stale(db, po, grace):
        raise ServiceError(409, "capture_in_progress", "A capture for this order is already in progress.")
    if po.status in IN_FLIGHT:  # find out what happened before anything else
        result = reconcile(db, po, actor="payments")
        if result.get("payment_status") != "NOT_CAPTURED":
            return result
    client = paypal.get_client()  # fail on missing configuration BEFORE claiming the order

    p = db.get(PurchaseProposal, po.proposal_id)
    revalidate_for_execution(db, p)  # takes the proposal lock
    p, po = lock_proposal(db, po.proposal_id)
    done = _transaction(db, p.id)
    if done:
        return _receipt_view(done, True)
    if po.status != "CREATED":
        raise ServiceError(409, "capture_in_progress", "A capture for this order is already in progress.")
    # A new PayPal-Request-Id only after a definitive refusal; after an uncertain outcome the same id is reused.
    refusals = len(db.scalars(select(AuditLog.id).where(AuditLog.proposal_id == p.id, AuditLog.action == "payment.capture_refused")).all())
    request_id = f"trustloop-capture-{paypal_order_id}" + (f"-{refusals}" if refusals else "")
    set_status(db, po, "CAPTURING", actor="payments", reason="capture started")
    audit.record(db, action="payment.capture_started", actor="payments", user_id=user_id, proposal_id=p.id,
                 details={"paypal_order_id": paypal_order_id, "request_id": request_id})
    db.commit()
    attempt = _last_attempt(db, p.id).id

    try:
        res = client.capture_order(paypal_order_id, request_id=request_id)
    except Exception as exc:
        return _capture_error(db, po.id, attempt, exc)
    try:
        result = _apply_evidence(db, po.id, res, actor="payments")
    except ServiceError:
        raise
    except Exception as exc:  # e.g. the database failed after PayPal answered: the order stays CAPTURING and is recovered later
        db.rollback()
        log.error("capture of %s could not be recorded (%s); it will be reconciled", paypal_order_id, type(exc).__name__)
        return _pending_view(db.get(PaymentOrder, po.id))
    if result.get("payment_status") in ("PENDING", "NOT_CAPTURED"):
        return reconcile(db, db.get(PaymentOrder, po.id), actor="payments", pending_if_not_captured=True)
    return result


def _capture_error(db: Session, po_id: str, attempt: str, exc: Exception) -> dict:
    """The capture call raised. Only an explicit refusal proves no money moved; everything else is UNKNOWN."""
    status, issues = (exc.status, exc.issues) if isinstance(exc, paypal.PayPalError) else (None, [])
    declined = "INSTRUMENT_DECLINED" in issues
    refused = declined or "ORDER_NOT_APPROVED" in issues
    not_sent = isinstance(exc, paypal.PayPalNotSent)
    po = db.get(PaymentOrder, po_id)
    p, po = lock_proposal(db, po.proposal_id)
    done = _transaction(db, p.id)
    if done:  # recorded meanwhile (webhook / sweeper): a later error never overwrites it
        return _receipt_view(done, True)
    if po.status != "CAPTURING" or _last_attempt(db, p.id).id != attempt:
        return _pending_view(po)
    details = {"status": status, "issues": issues, "error": type(exc).__name__}
    if refused or not_sent:
        set_status(db, po, "CREATED", actor="paypal", reason="capture refused" if refused else "request not sent")
        audit.record(db, action="payment.capture_refused" if refused else "payment.capture_not_sent", actor="paypal",
                     user_id=po.user_id, proposal_id=p.id, details=details)
        db.commit()
        if declined:
            raise ServiceError(402, "capture_failed", "PayPal could not capture this payment.", {"issues": issues}) from exc
        if refused:
            raise ServiceError(409, "order_not_approved", "The PayPal order has not been approved yet.", {"issues": issues}) from exc
        raise ServiceError(502, "capture_failed", "PayPal could not be reached; nothing was charged.", {"issues": issues}) from exc
    set_status(db, po, "UNKNOWN", actor="payments", reason="capture outcome unknown")
    audit.record(db, action="payment.capture_unknown", actor="payments", user_id=po.user_id, proposal_id=p.id, details=details)
    db.commit()
    return reconcile(db, po, actor="payments", pending_if_not_captured=True)


def reconcile_for_user(db: Session, user_id: str, paypal_order_id: str) -> dict:
    result = reconcile(db, _own_order(db, user_id, paypal_order_id), actor=f"user:{user_id}")
    if result.get("payment_status") == "NOT_CAPTURED":
        return {**result, "detail": "PayPal has not captured this order."}
    return result


def reconcile(db: Session, po: PaymentOrder, *, actor: str, pending_if_not_captured: bool = False, strict: bool = False) -> dict:
    """Look the order up at PayPal and record what it says. Idempotent; never initiates a capture.

    `strict`: raise if PayPal cannot be asked (webhooks, so that the event is delivered again)."""
    po_id, order_id = po.id, po.paypal_order_id
    done = _transaction(db, po.proposal_id)
    if done:
        return _receipt_view(done, True)
    if po.status == "MISMATCH":
        raise _mismatch_error()
    db.commit()  # hold nothing while calling PayPal
    try:
        order = paypal.get_client().get_order(order_id)
    except Exception as exc:
        log.warning("order lookup failed for %s (%s)", order_id, type(exc).__name__)
        if strict:
            raise ServiceError(503, "lookup_failed", "PayPal could not be queried; please redeliver.") from exc
        return _mark_unknown_if_stale(db, po_id)
    result = _apply_evidence(db, po_id, order, actor=actor)
    if pending_if_not_captured and result.get("payment_status") == "NOT_CAPTURED":
        return _pending_view(db.get(PaymentOrder, po_id))
    return result


def _mark_unknown_if_stale(db: Session, po_id: str) -> dict:
    po = db.get(PaymentOrder, po_id)
    _, po = lock_proposal(db, po.proposal_id)
    if po.status == "CAPTURING" and capture_is_stale(db, po, get_settings().payment_capture_grace_seconds):
        set_status(db, po, "UNKNOWN", actor="payments", reason="capture outcome unknown")
    db.commit()
    if po.status not in IN_FLIGHT:
        raise ServiceError(503, "lookup_failed", "PayPal could not be queried. Try again shortly.")
    return _pending_view(po)


# Capture statuses that mean the money was taken (possibly returned later).
MONEY_TAKEN = ("COMPLETED", "PARTIALLY_REFUNDED", "REFUNDED")


def _evidence(po: PaymentOrder, order: dict) -> tuple[str, dict | None, list[str]]:
    """Compare PayPal's order with OUR records: (outcome, capture, problems).

    Outcomes: CAPTURED | MISMATCH | PENDING | DECLINED | VOIDED | NOT_CAPTURED | UNREADABLE (incomplete: proves nothing)."""
    try:
        units = order["purchase_units"]
        captures = [(u, c) for u in units for c in (u.get("payments") or {}).get("captures", [])]
        taken = [(u, c) for u, c in captures if c["status"] in MONEY_TAKEN]
        if not taken:
            if order.get("id") != po.paypal_order_id:
                return "UNREADABLE", None, []
            if any(c["status"] == "PENDING" for _, c in captures):
                return "PENDING", None, []
            if order.get("status") == "VOIDED":
                return "VOIDED", None, []
            if order.get("status") in ("CREATED", "SAVED", "APPROVED", "PAYER_ACTION_REQUIRED"):
                return "NOT_CAPTURED", None, []  # an order still open may be captured, whatever earlier attempts did
            if any(c["status"] in ("DECLINED", "FAILED") for _, c in captures):
                return "DECLINED", None, []
            return "UNREADABLE", None, []
        unit, cap = taken[0]
        amount, currency = Decimal(cap["amount"]["value"]), cap["amount"]["currency_code"]
        reference, capture_id = unit["reference_id"], cap["id"]
        if not capture_id:
            return "UNREADABLE", None, []
        checks = {"order_id": order.get("id") == po.paypal_order_id, "purchase_units": len(units) == 1,
                  "captures": len(taken) == 1, "reference_id": reference == po.proposal_id,
                  "custom_id": all(x.get("custom_id") in (None, po.proposal_id) for x in (unit, cap)),
                  "amount": amount == po.charge_amount, "currency": currency == po.charge_currency}
    except (KeyError, IndexError, ArithmeticError, TypeError, AttributeError, ValueError):
        return "UNREADABLE", None, []
    problems = [name for name, ok in checks.items() if not ok]
    return ("MISMATCH" if problems else "CAPTURED"), cap, problems


def _observed(order: dict) -> dict:
    """What PayPal reported, for manual reconciliation (ids and amounts only, no payer details)."""
    units = order.get("purchase_units") or []
    return {"order_id": order.get("id"), "order_status": order.get("status"),
            "captures": [{"reference_id": u.get("reference_id"), "custom_id": c.get("custom_id"), "capture_id": c.get("id"),
                          "status": c.get("status"), "amount": c.get("amount"), "create_time": c.get("create_time")}
                         for u in units for c in (u.get("payments") or {}).get("captures", [])]}


def _apply_evidence(db: Session, po_id: str, order: dict, *, actor: str) -> dict:
    """The only place a capture is recorded. Runs under the proposal lock and commits."""
    po = db.get(PaymentOrder, po_id)
    p, po = lock_proposal(db, po.proposal_id)
    done = _transaction(db, p.id)
    if done:
        db.commit()
        return _receipt_view(done, True)
    if po.status == "MISMATCH":  # sticky until a person resolves it
        db.commit()
        raise _mismatch_error()
    outcome, cap, problems = _evidence(po, order)
    if outcome == "CAPTURED" and db.scalars(select(Transaction).where(Transaction.paypal_capture_id == cap["id"])).first():
        outcome, problems = "MISMATCH", ["capture_id_already_recorded"]

    if outcome == "CAPTURED":
        return _record_capture(db, p, po, order, cap, actor)
    if outcome == "MISMATCH":
        previous = p.state
        if p.state != S.PAYPAL_ORDER_CREATED.value:
            sm.transition(db, p, S.PAYPAL_ORDER_CREATED, actor=actor, reason="unmatched PayPal capture; budget held", paypal_verified=True)
        set_status(db, po, "MISMATCH", actor=actor, reason="PayPal capture does not match our records")
        audit.record(db, action="payment.mismatch", actor=actor, user_id=p.user_id, proposal_id=p.id, details={
            "problems": problems, "previous_state": previous, "observed": _observed(order),
            "expected": {"order_id": po.paypal_order_id, "reference_id": p.id, "amount": str(po.charge_amount),
                         "currency": po.charge_currency}})
        db.commit()
        raise _mismatch_error()
    if outcome in ("DECLINED", "VOIDED") and po.status in ("CREATED", "CAPTURING", "UNKNOWN"):
        set_status(db, po, "FAILED", actor=actor, reason=f"PayPal reports the capture {outcome.lower()}")
        if p.state == S.PAYPAL_ORDER_CREATED.value:
            sm.transition(db, p, S.FAILED, actor=actor, reason=f"PayPal reports the capture {outcome.lower()}")
            trust.snapshot(db, p.agent, f"capture failed for {p.id[:8]}")
        db.commit()
        raise ServiceError(502, "capture_failed", "PayPal could not capture this payment.", {"issues": [outcome]})
    if outcome == "NOT_CAPTURED":
        if po.status in ("CAPTURING", "UNKNOWN"):
            if capture_is_stale(db, po, get_settings().payment_capture_grace_seconds):
                set_status(db, po, "CREATED", actor=actor, reason="PayPal did not capture the order")
            else:  # a fresh CAPTURING belongs to a running request: leave it alone
                db.commit()
                return _pending_view(po)
        db.commit()
        return {**_order_view(po), "payment_status": "NOT_CAPTURED", "already_captured": False}
    if po.status == "CAPTURING":  # PENDING or UNREADABLE
        set_status(db, po, "UNKNOWN", actor=actor, reason=f"capture outcome {outcome.lower()}")
    db.commit()
    return _pending_view(po)


def _record_capture(db: Session, p: PurchaseProposal, po: PaymentOrder, order: dict, cap: dict, actor: str) -> dict:
    previous_state, previous_status = p.state, po.status
    t = Transaction(proposal_id=p.id, user_id=p.user_id, paypal_order_id=po.paypal_order_id, paypal_capture_id=cap["id"],
                    amount=p.amount, currency=p.currency, charge_amount=po.charge_amount, charge_currency=po.charge_currency,
                    payment_status=cap["status"], receipt={"paypal_status": order.get("status"), "create_time": cap.get("create_time")})
    try:
        db.add(t)
        set_status(db, po, "COMPLETED", actor=actor, reason="verified PayPal capture")
        sm.transition(db, p, S.CAPTURED, actor=actor, reason="verified PayPal capture", paypal_verified=True)
        if previous_state != S.PAYPAL_ORDER_CREATED.value:
            audit.record(db, action="payment.late_capture_recorded", actor=actor, user_id=p.user_id, proposal_id=p.id,
                         details={"previous_state": previous_state, "previous_order_status": previous_status, "capture_id": cap["id"]})
        audit.record(db, action="payment.captured", actor=actor, user_id=p.user_id, proposal_id=p.id,
                     details={"capture_id": cap["id"], "amount": str(po.charge_amount), "currency": po.charge_currency})
        trust.snapshot(db, p.agent, f"payment captured for {p.id[:8]}")
        db.commit()
    except IntegrityError:  # unique transaction per proposal: the final guard against recording twice
        db.rollback()
        existing = _transaction(db, po.proposal_id)
        if existing is None:
            raise
        return _receipt_view(existing, True)
    return _receipt_view(t, False)


# A later state never goes back to an earlier one, whatever order the events arrive in.
STATUS_RANK = {"COMPLETED": 0, "PARTIALLY_REFUNDED": 1, "REFUNDED": 2, "REVERSED": 3}


def _event_capture_id(resource: dict) -> str | None:
    """A refund event's resource is the REFUND; its capture is the "up" link. Otherwise the resource is the capture itself."""
    for link in resource.get("links") or []:
        href = str(link.get("href", ""))
        if link.get("rel") == "up" and "/captures/" in href:
            return href.rstrip("/").rsplit("/", 1)[1]
    return resource.get("id")


def _apply_money_returned(db: Session, etype: str, capture_id: str, event_id: str) -> None:
    t = db.scalars(select(Transaction).where(Transaction.paypal_capture_id == capture_id)).first()
    if t is None:  # not recorded yet: do not consume the event, so PayPal delivers it again
        raise ServiceError(503, "transaction_not_recorded", "No transaction for this capture yet; please redeliver.")
    proposal_id = t.proposal_id
    if etype == "PAYMENT.CAPTURE.REVERSED":
        new = "REVERSED"
    else:  # full or partial? PayPal's capture is the evidence, not the event body
        db.commit()  # hold nothing while calling PayPal
        try:
            new = paypal.get_client().get_capture(capture_id).get("status")
        except Exception as exc:
            raise ServiceError(503, "lookup_failed", "PayPal could not be queried; please redeliver.") from exc
        if new not in ("PARTIALLY_REFUNDED", "REFUNDED"):
            raise ServiceError(503, "refund_not_visible", "The refund is not visible yet; please redeliver.")
    lock_proposal(db, proposal_id)
    t = db.scalars(select(Transaction).where(Transaction.proposal_id == proposal_id)
                   .execution_options(populate_existing=True)).one()
    if STATUS_RANK[new] > STATUS_RANK.get(t.payment_status, 0):
        t.payment_status = new
        audit.record(db, action="transaction.payment_status_changed", actor="paypal_webhook", user_id=t.user_id,
                     proposal_id=proposal_id, details={"event_id": event_id, "payment_status": new})


def handle_webhook(db: Session, headers: dict, event: dict) -> dict:
    # 1. Verify PayPal webhook signature.
    if not paypal.get_client().verify_webhook(headers, event):
        audit.record(
            db,
            action="webhook.rejected",
            actor="paypal_webhook",
            details={"reason": "signature verification failed"},
        )
        db.commit() 

        raise ServiceError(
            400,
            "invalid_signature",
            "Webhook signature verification failed.",
        )

    # 2. Extract event information.
    eid = event.get("id", "")
    etype = event.get("event_type", "")

    # 3. Ignore events that have already been processed.
    if db.get(WebhookEvent, eid):
        return {"status": "duplicate_ignored"}

    res = event.get("resource", {})

    order_id = (
        res.get("supplementary_data", {})
        .get("related_ids", {})
        .get("order_id")
    )

    status = "processed"

    # 4. Handle completed and denied capture events.
    if (
        etype in (
            "PAYMENT.CAPTURE.COMPLETED",
            "PAYMENT.CAPTURE.DENIED",
        )
        and order_id
    ):
        po = db.scalars(
            select(PaymentOrder).where(
                PaymentOrder.paypal_order_id == order_id
            )
        ).first()

        if po and not _transaction(db, po.proposal_id):
            try:
                reconcile(
                    db,
                    po,
                    actor="paypal_webhook",
                    strict=True,
                )

            except ServiceError as exc:
                if exc.code == "lookup_failed":
                    # Do not record this event.
                    # PayPal should redeliver it.
                    raise

            if _transaction(db, po.proposal_id):
                status = "reconciled"

            elif (
                etype == "PAYMENT.CAPTURE.COMPLETED"
                and order_for(db, po.proposal_id).status != "MISMATCH"
            ):
                # PayPal's lookup may not show the capture yet.
                # Leave the event unprocessed for redelivery.
                db.commit()

                raise ServiceError(
                    503,
                    "capture_not_visible",
                    "The capture is not visible yet; please redeliver.",
                )

    # 5. Handle refund and reversal events.
    elif etype in (
        "PAYMENT.CAPTURE.REFUNDED",
        "PAYMENT.CAPTURE.REVERSED",
    ):
        capture_id = _event_capture_id(res)

        if not capture_id:
            raise ServiceError(
                503,
                "capture_id_missing",
                "The capture ID could not be identified; please redeliver.",
            )

        _apply_money_returned(
            db,
            etype,
            capture_id,
            eid,
        )

    # 6. Record the webhook event and audit log.
    try:
        db.add(
            WebhookEvent(
                id=eid,
                event_type=etype,
            )
        )

        audit.record(
            db,
            action="webhook.received",
            actor="paypal_webhook",
            details={
                "event_id": eid,
                "event_type": etype,
                "order_id": order_id,
            },
        )

        db.commit()

    except IntegrityError:
        # Another request may have processed this event concurrently.
        db.rollback()
        return {"status": "duplicate_ignored"}

    return {"status": status}
