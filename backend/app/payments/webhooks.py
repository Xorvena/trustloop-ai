"""PayPal webhooks. A verified event says where to look; a PayPal lookup says what is true.

An event is stored (and so de-duplicated) only once it has been handled or parked in a reconciliation issue. Temporary failures
answer 503 so that PayPal redelivers, and also leave an issue behind in case PayPal eventually gives up."""
import hashlib
import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import service as audit
from app.core.errors import ServiceError
from app.models import PaymentOrder, WebhookEvent
from app.payments import issues, paypal, refunds, service
from app.payments.state import order_for

log = logging.getLogger("trustloop.webhooks")

CAPTURE_EVENTS = ("PAYMENT.CAPTURE.COMPLETED", "PAYMENT.CAPTURE.DENIED", "PAYMENT.CAPTURE.DECLINED", "PAYMENT.CAPTURE.PENDING")
REFUND_EVENTS = ("PAYMENT.CAPTURE.REFUNDED", "PAYMENT.REFUND.PENDING", "PAYMENT.REFUND.FAILED")


def handle(db: Session, headers: dict, raw: bytes, event: dict) -> dict:
    try:
        genuine = paypal.get_client().verify_webhook(headers, raw)
    except paypal.VerificationUnavailable as exc:
        log.warning("webhook verification unavailable (%s)", exc)
        raise ServiceError(503, "verification_unavailable", "The webhook could not be verified right now; please redeliver.") from exc
    if not genuine:
        audit.record(db, action="webhook.rejected", actor="paypal_webhook", details={"reason": "signature verification failed"})
        db.commit()
        raise ServiceError(400, "invalid_signature", "Webhook signature verification failed.")

    eid = event.get("id")
    if not (isinstance(eid, str) and 0 < len(eid) <= 64):
        eid = hashlib.sha256(raw).hexdigest()
    etype = str(event.get("event_type", ""))[:80]
    if db.get(WebhookEvent, eid):
        return {"status": "duplicate_ignored"}
    resource = event.get("resource")
    if not isinstance(resource, dict):
        result = _park("webhook_invalid", eid, {"code": "unexpected_structure", "event_type": etype})
    elif etype in CAPTURE_EVENTS:
        result = _capture_event(db, etype, resource)
    elif etype in REFUND_EVENTS:
        result = _refund_event(db, resource)
    elif etype == "PAYMENT.CAPTURE.REVERSED":
        result = _reversal_event(db, resource)
    else:
        result = {"status": "ignored", "outcome": "ignored", "resource_id": None, "issue": None}

    try:
        db.add(WebhookEvent(id=eid, event_type=etype, outcome=result["outcome"], resource_id=result["resource_id"]))
        db.flush()
        if result["issue"]:
            kind, resource_id, kwargs = result["issue"]
            issues.report(db, kind, resource_id, webhook_event_id=eid, **kwargs)
        audit.record(db, action="webhook.received", actor="paypal_webhook",
                     details={"event_id": eid, "event_type": etype, "outcome": result["outcome"], "resource_id": result["resource_id"]})
        db.commit()
    except IntegrityError:
        db.rollback()
        if db.get(WebhookEvent, eid) is None:  # not a concurrent twin: fail, so PayPal redelivers
            raise
        return {"status": "duplicate_ignored"}
    log.info("webhook event=%s type=%s outcome=%s resource=%s", eid, etype, result["outcome"], result["resource_id"])
    return {"status": result["status"]}


def _done(resource_id: str | None, status: str = "processed") -> dict:
    return {"status": status, "outcome": "processed", "resource_id": resource_id, "issue": None}


def _park(kind: str, resource_id: str, details: dict, *, retry: bool = False, proposal_id: str | None = None) -> dict:
    return {"status": "review", "outcome": "review", "resource_id": resource_id[:64],
            "issue": (kind, resource_id[:64], {"details": details, "auto_retry": retry, "proposal_id": proposal_id})}


def _temporary(db: Session, kind: str, resource_id: str, exc: Exception):
    issues.report(db, kind, resource_id, details={"code": str(exc)[:80]}, auto_retry=True)
    if getattr(exc, "configuration", False):
        issues.report(db, "paypal_configuration", "paypal", details={"code": str(exc)[:80]})
    db.commit()
    raise ServiceError(503, "lookup_failed", "PayPal could not be queried; please redeliver.")


def _capture_event(db: Session, etype: str, resource: dict) -> dict:
    try:
        order_id = resource["supplementary_data"]["related_ids"]["order_id"]
    except (KeyError, TypeError):
        order_id = None
    if not refunds.valid_id(order_id):
        return _park("webhook_invalid", str(resource.get("id") or etype), {"code": "no_order_id", "event_type": etype})
    po = db.scalars(select(PaymentOrder).where(PaymentOrder.paypal_order_id == order_id)).first()
    if po is None:
        return _park("capture_unmatched", order_id, {"event_type": etype})
    if service.transaction_for(db, po.proposal_id):
        return _done(order_id)  # a recorded capture is never overwritten by a capture event
    try:
        service.reconcile(db, po, actor="paypal_webhook", strict=True)
    except ServiceError as exc:
        if exc.code == "lookup_failed":
            raise  # not stored: PayPal redelivers, and the order also stays in the sweeper's lane
    if service.transaction_for(db, po.proposal_id):
        return _done(order_id, "reconciled")
    if etype == "PAYMENT.CAPTURE.COMPLETED" and order_for(db, po.proposal_id).status != "MISMATCH":
        db.commit()
        raise ServiceError(503, "capture_not_visible", "The capture is not visible yet; please redeliver.")
    return _done(order_id)


def _refund_event(db: Session, resource: dict) -> dict:
    refund_id, capture_id = resource.get("id"), refunds.capture_from_links(resource)
    if not refunds.valid_id(refund_id):
        t = refunds.transaction_for_capture(db, capture_id) if capture_id else None
        if t:
            try:
                refunds.sync_payment(db, t.proposal_id, actor="paypal_webhook")
            except refunds.Transient as exc:
                _temporary(db, "refund_lookup_failed", capture_id, exc)
        return _park("refund_invalid", capture_id or "unknown", {"code": "missing_refund_id", "observed": refunds.observed(resource)},
                     proposal_id=t.proposal_id if t else None)
    try:
        refunds.sync_refund(db, refund_id, actor="paypal_webhook")
    except refunds.Invalid as exc:
        t = refunds.transaction_for_capture(db, capture_id) if capture_id else None  # link it to the payment when possible
        return _park("refund_invalid", refund_id, {"code": exc.code, "observed": exc.observed}, retry=True,
                     proposal_id=t.proposal_id if t else None)
    except refunds.NotFound:
        return _park("refund_not_found", refund_id, {"code": "not_found"}, retry=True)
    except refunds.Unmatched as exc:
        return _park("refund_unmatched", refund_id, {"capture_id": str(exc)}, retry=True)
    except refunds.Transient as exc:
        _temporary(db, "refund_lookup_failed", refund_id, exc)
    return _done(refund_id)


def _reversal_event(db: Session, resource: dict) -> dict:
    """Fail closed: never changes the transaction.

    PayPal's capture statuses (COMPLETED, DECLINED, PARTIALLY_REFUNDED, PENDING, REFUNDED, FAILED) have no value meaning
    "reversed", so no lookup can tell a reversal from a refund or anything else. The report is parked for a person to review.
    The payload is unconfirmed until sandbox testing, so every plausible place for the capture id is checked."""
    related = ((resource.get("supplementary_data") or {}).get("related_ids") or {}) if isinstance(
        resource.get("supplementary_data"), dict) else {}
    t = None
    for candidate in (resource.get("id"), refunds.capture_from_links(resource), related.get("capture_id")):
        if refunds.valid_id(candidate):
            t = refunds.transaction_for_capture(db, candidate)
            if t:
                break
    if t is None:
        return _park("reversal_unmatched", str(resource.get("id") or "unknown"), {"observed": refunds.observed(resource)})
    return _park("reversal_unconfirmed", t.paypal_capture_id,
                 {"code": "reversal_reported", "capture_id": t.paypal_capture_id,
                  "action": "Review this capture in the PayPal business account"}, proposal_id=t.proposal_id)
