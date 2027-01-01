"""Refund recording. PayPal lookups are the only evidence; webhooks merely say where to look.

All PayPal calls happen with no database transaction open. All financial writes take the M1 proposal lock, re-read, and only move
forward: a refund leaves PENDING once; a transaction goes COMPLETED -> PARTIALLY_REFUNDED -> REFUNDED -> REVERSED.
There is no PayPal call that lists a capture's refunds, so completeness is checked against the capture's own status."""
import logging
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlparse

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.audit import service as audit
from app.core.config import get_settings
from app.core.errors import ServiceError
from app.models import PaymentOrder, Refund, Transaction, utcnow
from app.payments import issues, paypal
from app.payments.state import lock_proposal

log = logging.getLogger("trustloop.refunds")

_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_MONEY = re.compile(r"\d{1,12}(\.\d{1,2})?")  # Numeric(14,2); more precision is refused, never rounded
_CURRENCY = re.compile(r"[A-Z]{3}")
_CAPTURE_PATH = re.compile(r"/v2/payments/captures/([A-Za-z0-9-]{1,64})")
STATUSES = ("PENDING", "COMPLETED", "FAILED", "CANCELLED")
RANK = {"COMPLETED": 0, "PARTIALLY_REFUNDED": 1, "REFUNDED": 2, "REVERSED": 3}
MAX_LOOKUPS = 10
# issues that a successful refund lookup settles
REFUND_PROBLEMS = ("refund_invalid", "refund_not_found", "refund_unmatched", "refund_lookup_failed")


class Invalid(Exception):
    """PayPal answered, but the data cannot be used."""
    def __init__(self, code: str, observed: dict | None = None):
        super().__init__(code)
        self.code, self.observed = code, observed or {}


class Transient(Exception):
    """PayPal could not be asked, or is not consistent yet. Retry later."""
    def __init__(self, reason: str, *, configuration: bool = False):
        super().__init__(reason)
        self.configuration = configuration


class NotFound(Transient):
    pass


class Unmatched(Exception):
    """A real refund that belongs to no payment of ours."""


def valid_id(value) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def money(obj) -> tuple[Decimal, str]:
    try:
        value, currency = obj["value"], obj["currency_code"]
    except (KeyError, TypeError):
        raise Invalid("missing_amount")
    if not isinstance(currency, str) or not _CURRENCY.fullmatch(currency):
        raise Invalid("invalid_currency")
    if not isinstance(value, str) or not _MONEY.fullmatch(value) or Decimal(value) <= 0:
        raise Invalid("invalid_amount")
    return Decimal(value), currency


def capture_from_links(resource) -> str | None:
    """The `up` link names the capture. Only its path is parsed; the URL itself is never requested."""
    try:
        for link in resource.get("links") or []:
            if link.get("rel") == "up":
                match = _CAPTURE_PATH.fullmatch(urlparse(link.get("href", "")).path)
                return match.group(1) if match else None
    except (AttributeError, TypeError, ValueError):
        return None
    return None


def observed(obj) -> dict:
    """Allow-listed, truncated fields only: never payer details."""
    if not isinstance(obj, dict):
        return {"type": type(obj).__name__}
    out = {k: str(obj[k])[:80] for k in ("id", "status") if k in obj}
    if isinstance(obj.get("amount"), dict):
        out["amount"] = {k: str(obj["amount"].get(k))[:20] for k in ("value", "currency_code")}
    capture = capture_from_links(obj)
    if capture:
        out["capture_id"] = capture
    return out


def parse_refund(obj, expected_id: str) -> dict:
    try:
        if not isinstance(obj, dict) or obj.get("id") != expected_id:
            raise Invalid("unexpected_structure")
        if obj.get("status") not in STATUSES:
            raise Invalid("unknown_status")
        amount, currency = money(obj.get("amount"))
        capture_id = capture_from_links(obj)
        if capture_id is None:
            raise Invalid("no_capture_link")
    except Invalid as exc:
        raise Invalid(exc.code, observed(obj)) from None
    return {"id": expected_id, "status": obj["status"], "amount": amount, "currency": currency, "capture_id": capture_id}


def client() -> paypal.PayPalClient:
    try:
        return paypal.get_client()
    except ServiceError as exc:
        raise Transient("PayPal is not configured", configuration=True) from exc


def lookup(call, resource_id: str):
    try:
        return call(resource_id)
    except paypal.PayPalError as exc:
        if exc.status == 404:
            raise NotFound("not found at PayPal") from exc
        configuration = isinstance(exc, paypal.PayPalNotSent) or exc.status in (401, 403)
        raise Transient(f"PayPal HTTP {exc.status}", configuration=configuration) from exc
    except Exception as exc:
        raise Transient(type(exc).__name__) from exc


def transaction_for_capture(db: Session, capture_id: str) -> Transaction | None:
    return db.scalars(select(Transaction).where(Transaction.paypal_capture_id == capture_id)
                      .execution_options(populate_existing=True)).first()


def completed_total(db: Session, transaction_id: str, *, excluding: str | None = None) -> Decimal:
    rows = db.execute(select(Refund.paypal_refund_id, Refund.amount)
                      .where(Refund.transaction_id == transaction_id, Refund.status == "COMPLETED"))
    return sum((Decimal(str(amount)).quantize(Decimal("0.01")) for rid, amount in rows if rid != excluding), Decimal("0.00"))


def raise_status(db: Session, t: Transaction, status: str, *, actor: str, reason: str) -> None:
    """Forward only: an older answer can never undo a newer one."""
    if RANK.get(status, 0) <= RANK.get(t.payment_status, 0):
        return
    audit.record(db, action="transaction.payment_status_changed", actor=actor, user_id=t.user_id, proposal_id=t.proposal_id,
                 details={"from": t.payment_status, "payment_status": status, "reason": reason})
    t.payment_status = status


def apply_refund(db: Session, proposal_id: str, data: dict, *, actor: str) -> None:
    """Record one VERIFIED refund under the proposal lock, then commit."""
    lock_proposal(db, proposal_id)
    t = db.scalars(select(Transaction).where(Transaction.proposal_id == proposal_id).execution_options(populate_existing=True)).one()
    if data["capture_id"] != t.paypal_capture_id:
        db.rollback()
        raise Invalid("capture_mismatch", {"id": data["id"], "capture_id": data["capture_id"]})
    row = db.scalars(select(Refund).where(Refund.paypal_refund_id == data["id"]).execution_options(populate_existing=True)).first()
    if row is not None and row.transaction_id != t.id:
        db.rollback()
        raise Invalid("refund_linked_elsewhere", {"id": data["id"]})

    status = data["status"]
    if data["currency"] != t.charge_currency:
        status = "MISMATCH"
    elif status == "COMPLETED" and completed_total(db, t.id, excluding=data["id"]) + data["amount"] > t.charge_amount:
        status = "MISMATCH"
    seen = {"id": data["id"], "status": data["status"], "amount": str(data["amount"]), "currency": data["currency"]}

    changed = False
    if row is None:
        db.add(Refund(transaction_id=t.id, paypal_refund_id=data["id"], amount=data["amount"], currency=data["currency"],
                      status=status, next_check_at=utcnow() + timedelta(seconds=60) if status == "PENDING" else None))
        changed = True
    elif (row.amount, row.currency) != (data["amount"], data["currency"]):
        issues.report(db, "refund_conflict", data["id"], proposal_id=proposal_id, details=seen)
    elif row.status != status:
        if row.status == "PENDING":
            changed = db.execute(update(Refund).where(Refund.id == row.id, Refund.status == "PENDING")
                                 .values(status=status, updated_at=utcnow(), next_check_at=None, check_attempts=0, claim_token=None)
                                 .execution_options(synchronize_session=False)).rowcount == 1
        elif status != "PENDING":  # PENDING is simply an older answer
            issues.report(db, "refund_conflict", data["id"], proposal_id=proposal_id, details={**seen, "stored": row.status})
    db.flush()
    if changed:
        audit.record(db, action="refund.recorded", actor=actor, user_id=t.user_id, proposal_id=proposal_id,
                     details={**seen, "recorded_as": status})
        if status == "MISMATCH":
            issues.report(db, "refund_mismatch", data["id"], proposal_id=proposal_id,
                          details={**seen, "captured": str(t.charge_amount), "captured_currency": t.charge_currency})
    total = completed_total(db, t.id)
    if total > 0:
        raise_status(db, t, "REFUNDED" if total >= t.charge_amount else "PARTIALLY_REFUNDED", actor=actor, reason="completed refunds")
    issues.resolve(db, kinds=REFUND_PROBLEMS, resource_id=data["id"])
    db.commit()


def sync_refund(db: Session, refund_id: str, *, actor: str) -> str:
    """Look one refund up and record it. Returns the proposal id. Raises Invalid / Transient / Unmatched."""
    if not valid_id(refund_id):
        raise Invalid("missing_refund_id")
    db.commit()
    api = client()
    data = parse_refund(lookup(api.get_refund, refund_id), refund_id)
    t = transaction_for_capture(db, data["capture_id"])
    if t is None:  # the refund arrived before we recorded the capture: find the order and record the capture first
        db.commit()
        capture = lookup(api.get_capture, data["capture_id"])
        try:
            order_id = capture["supplementary_data"]["related_ids"]["order_id"]
        except (KeyError, TypeError):
            raise Unmatched(data["capture_id"])
        po = db.scalars(select(PaymentOrder).where(PaymentOrder.paypal_order_id == order_id)).first()
        if po is None:
            raise Unmatched(data["capture_id"])
        from app.payments import service
        try:
            service.reconcile(db, po, actor=actor)
        except ServiceError as exc:
            log.warning("capture for refund %s not recorded (%s)", refund_id, exc.code)
        t = transaction_for_capture(db, data["capture_id"])
        if t is None:
            raise Transient("the capture is not recorded yet")
    apply_refund(db, t.proposal_id, data, actor=actor)
    return t.proposal_id


def sync_payment(db: Session, proposal_id: str, *, actor: str, renew=lambda: True) -> bool:
    """Check one captured payment for refunds. True only if PayPal and our records agree and nothing is open."""
    t = db.scalars(select(Transaction).where(Transaction.proposal_id == proposal_id).execution_options(populate_existing=True)).one()
    capture_id, order_id, charge, currency = t.paypal_capture_id, t.paypal_order_id, t.charge_amount, t.charge_currency
    rows = list(db.scalars(select(Refund).where(Refund.transaction_id == t.id).execution_options(populate_existing=True)))
    final = {r.paypal_refund_id for r in rows if r.status != "PENDING"}
    pending = [r.paypal_refund_id for r in rows if r.status == "PENDING"]
    db.commit()
    api = client()

    def owned():
        if not renew():
            raise Transient("another worker owns this check")

    def problem(kind: str, resource: str, details: dict, retry: bool = False):
        issues.report(db, kind, resource, proposal_id=proposal_id, details=details, auto_retry=retry)
        db.commit()

    owned()
    capture = lookup(api.get_capture, capture_id)
    try:
        if not isinstance(capture, dict) or capture.get("id") != capture_id or money(capture.get("amount")) != (charge, currency):
            raise Invalid("capture_mismatch")
        capture_status = capture.get("status")
        if capture_status not in ("COMPLETED", "PARTIALLY_REFUNDED", "REFUNDED"):
            raise Invalid("unexpected_capture_status")
    except Invalid as exc:
        problem("capture_invalid", capture_id, {"code": exc.code, "observed": observed(capture)})
        return False
    owned()
    order = lookup(api.get_order, order_id)
    listed: list[str] = []
    try:
        for unit in order["purchase_units"]:
            for item in (unit.get("payments") or {}).get("refunds") or []:
                if not valid_id(item.get("id")):
                    problem("refund_invalid", capture_id, {"code": "missing_refund_id", "observed": observed(item)})
                elif item["id"] not in final:
                    listed.append(item["id"])
    except (KeyError, TypeError, AttributeError):
        problem("order_invalid", order_id, {"code": "unexpected_structure"})
    wanted = list(dict.fromkeys(listed + pending))
    for refund_id in wanted[:MAX_LOOKUPS]:
        owned()
        try:
            apply_refund(db, proposal_id, parse_refund(lookup(api.get_refund, refund_id), refund_id), actor=actor)
        except Invalid as exc:  # one bad refund does not stop the others
            problem("refund_invalid", refund_id, {"code": exc.code, "observed": exc.observed}, retry=True)
        except NotFound:
            problem("refund_not_found", refund_id, {"code": "not_found"}, retry=True)

    lock_proposal(db, proposal_id)
    t = db.scalars(select(Transaction).where(Transaction.proposal_id == proposal_id).execution_options(populate_existing=True)).one()
    still_pending = db.scalars(select(Refund.id).where(Refund.transaction_id == t.id, Refund.status == "PENDING")).first() is not None
    consistent = False
    if not still_pending and len(wanted) <= MAX_LOOKUPS:
        raise_status(db, t, capture_status, actor=actor, reason="capture status at PayPal")
        total = completed_total(db, t.id)
        consistent = {"COMPLETED": total == 0, "PARTIALLY_REFUNDED": 0 < total < charge, "REFUNDED": total >= charge}[capture_status]
        if t.payment_status != "REVERSED" and RANK.get(t.payment_status, 0) > RANK[capture_status]:
            consistent = False
        if consistent:
            issues.resolve(db, kinds=("refund_details_missing", "capture_invalid", "order_invalid"), proposal_id=proposal_id)
        else:
            issues.report(db, "refund_details_missing", capture_id, proposal_id=proposal_id,
                          details={"capture_status": capture_status, "recorded_total": str(total), "status": t.payment_status})
    issues.resolve(db, kinds=("refund_watch_failing",), proposal_id=proposal_id)
    db.flush()
    clean = consistent and not issues.has_open(db, proposal_id)
    db.commit()
    return clean


def watch_deadline(create_time: str | None) -> datetime:
    """Start: PayPal's capture time if usable, else now."""
    now = utcnow()
    try:
        start = datetime.fromisoformat(str(create_time).replace("Z", "+00:00"))
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        start = min(start, now)
    except ValueError:
        start = now
    return start + timedelta(days=get_settings().refund_watch_days)


def close_watch_if_done(db: Session, proposal_id: str, clean: bool) -> None:
    """Closing needs positive evidence: a clean check that is either past the deadline or shows everything refunded."""
    if not clean:
        return
    _, po = lock_proposal(db, proposal_id)
    t = db.scalars(select(Transaction).where(Transaction.proposal_id == proposal_id).execution_options(populate_existing=True)).one()
    past = po is not None and po.refund_watch_until is not None and utcnow() >= po.refund_watch_until.replace(
        tzinfo=po.refund_watch_until.tzinfo or timezone.utc)
    fully = t.payment_status == "REFUNDED"
    if po is not None and po.refund_watch_closed_at is None and (past or fully) and not issues.has_open(db, proposal_id):
        po.refund_watch_closed_at = utcnow()
        audit.record(db, action="refund_watch.closed", actor="system", user_id=t.user_id, proposal_id=proposal_id,
                     details={"reason": "fully_refunded" if fully else "deadline_passed", "payment_status": t.payment_status})
    db.commit()
