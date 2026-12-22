"""create_order must survive duplicate/concurrent/interrupted requests (reported error: payment_orders_paypal_order_id_key).

These run against SQLite (and PostgreSQL when TEST_DATABASE_URL points at one) with the FakePayPal test double:
they prove the application's handling, not PayPal's behaviour."""
import threading
import time
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DataError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.session import SessionLocal
from app.models import Approval, AuditLog, PaymentOrder, ProposalState as S, PurchaseProposal
from app.services import state_machine as sm
from tests.test_security_and_integrations import pay_flow


def authorized(ctx, sku="LT-LITE13"):
    p = ctx.propose("laptop", sku).json()
    if p["state"] == "PENDING_APPROVAL":
        assert ctx.approve(p["id"]).status_code == 200
    return p


def create(ctx, pid):
    return ctx.c.post("/api/payments/create-order", headers=ctx.h, json={"proposal_id": pid})


def orders(pid=None):
    with SessionLocal() as db:
        q = select(PaymentOrder) if pid is None else select(PaymentOrder).where(PaymentOrder.proposal_id == pid)
        return list(db.scalars(q))


def audit_actions(pid):
    with SessionLocal() as db:
        return [a.action for a in db.scalars(select(AuditLog).where(AuditLog.proposal_id == pid))]


def commit_competing_order(pid, paypal_order_id, user_id):
    """What a concurrent twin request does: link an order to the proposal and commit, before our request gets to."""
    with SessionLocal() as db2:
        p2 = db2.get(PurchaseProposal, pid)
        db2.add(PaymentOrder(proposal_id=pid, user_id=user_id, paypal_order_id=paypal_order_id, charge_amount=Decimal("385.42"), charge_currency="USD"))
        sm.transition(db2, p2, S.PAYPAL_ORDER_CREATED, actor="competing-request")
        db2.commit()


def user_id_of(pid):
    with SessionLocal() as db:
        return db.get(PurchaseProposal, pid).user_id


# ---------------------------------------------------------------- repeated requests
def test_repeated_create_order_returns_the_same_order(ctx, fake_pp):
    p = authorized(ctx)
    first, second, third = create(ctx, p["id"]), create(ctx, p["id"]), create(ctx, p["id"])
    assert first.status_code == second.status_code == third.status_code == 200
    assert first.json() == second.json() == third.json()
    assert len(fake_pp.orders) == 1 and len(orders(p["id"])) == 1


def test_order_exists_error_is_preserved_for_non_reusable_orders(ctx, fake_pp):
    p, order = pay_flow(ctx)
    oid = order.json()["paypal_order_id"]
    assert ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": oid}).status_code == 200
    again = create(ctx, p["id"])
    assert again.status_code == 409 and again.json()["error"] == "invalid_state"   # unchanged behaviour: proposal is CAPTURED


# ---------------------------------------------------------------- the reported race: a competing request wins the insert
def test_losing_the_insert_race_returns_the_winning_order_not_a_500(ctx, fake_pp, monkeypatch):
    p = authorized(ctx)
    uid = user_id_of(p["id"])
    real = fake_pp.create_order

    def create_then_lose_race(**kw):
        out = real(**kw)
        commit_competing_order(p["id"], out["id"], uid)      # same PayPal order id: violates payment_orders_paypal_order_id_key
        return out
    monkeypatch.setattr(fake_pp, "create_order", create_then_lose_race)

    r = create(ctx, p["id"])
    assert r.status_code == 200, r.text
    assert r.json()["paypal_order_id"] == next(iter(fake_pp.orders))
    assert len(orders(p["id"])) == 1 and len(fake_pp.orders) == 1
    assert ctx.c.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()["state"] == "PAYPAL_ORDER_CREATED"
    # the returned order is usable: the buyer can approve and the server captures exactly once
    monkeypatch.setattr(fake_pp, "create_order", real)
    cap = ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": r.json()["paypal_order_id"]})
    assert cap.status_code == 200 and fake_pp.capture_calls == 1


def test_different_paypal_order_for_same_proposal_keeps_the_stored_one_and_flags_the_orphan(ctx, fake_pp, monkeypatch):
    p = authorized(ctx)
    uid = user_id_of(p["id"])
    real = fake_pp.create_order

    def create_then_lose_race(**kw):
        out = real(**kw)
        commit_competing_order(p["id"], "STORED-ORDER-1", uid)   # violates payment_orders_proposal_id_key only
        return out
    monkeypatch.setattr(fake_pp, "create_order", create_then_lose_race)

    r = create(ctx, p["id"])
    assert r.status_code == 200 and r.json()["paypal_order_id"] == "STORED-ORDER-1"
    assert [o.paypal_order_id for o in orders(p["id"])] == ["STORED-ORDER-1"]
    assert "payment.orphan_order_detected" in audit_actions(p["id"])


# ---------------------------------------------------------------- an order id that belongs to someone else is never linked
def test_paypal_order_id_already_linked_to_another_proposal_is_rejected(ctx, fake_pp, monkeypatch):
    p1, p2 = authorized(ctx, "LT-LITE13"), authorized(ctx, "HP-WAVE")
    uid = user_id_of(p1["id"])
    with SessionLocal() as db:
        db.add(PaymentOrder(proposal_id=p2["id"], user_id=uid, paypal_order_id="COLLIDE", charge_amount=Decimal("1.00"), charge_currency="USD"))
        db.commit()
    monkeypatch.setattr(fake_pp, "create_order", lambda **kw: {"id": "COLLIDE", "status": "CREATED"})

    r = create(ctx, p1["id"])
    assert r.status_code == 409 and r.json()["error"] == "order_conflict"
    assert orders(p1["id"]) == []                                            # nothing linked to the wrong proposal
    assert [o.paypal_order_id for o in orders(p2["id"])] == ["COLLIDE"]      # the other proposal's order is untouched
    assert ctx.c.get(f"/api/proposals/{p1['id']}", headers=ctx.h).json()["state"] == "AUTHORIZED"
    assert "payment.order_conflict" in audit_actions(p1["id"])


def test_existing_order_of_another_user_is_never_returned(ctx, fake_pp):
    from app.core.errors import ServiceError
    from app.payments import service
    p = authorized(ctx)
    foreign = PaymentOrder(proposal_id=p["id"], user_id="someone-else", paypal_order_id="X1", charge_amount=Decimal("1"), charge_currency="USD", status="CREATED")
    with SessionLocal() as db:
        prop = db.get(PurchaseProposal, p["id"])
        with pytest.raises(ServiceError) as ei:
            service._reuse_existing_order(db, prop, prop.user_id, foreign)
    assert ei.value.code == "order_conflict"


# ---------------------------------------------------------------- interrupted persistence: rollback, then a safe retry
def test_commit_failure_rolls_back_and_a_retry_reuses_the_same_paypal_order(ctx, fake_pp, monkeypatch):
    p = authorized(ctx)
    real_commit = Session.commit
    state = {"armed": True}

    def flaky_commit(self):
        if state["armed"]:
            state["armed"] = False
            raise OperationalError("COMMIT", {}, Exception("connection lost"))
        return real_commit(self)
    monkeypatch.setattr(Session, "commit", flaky_commit)

    r = create(ctx, p["id"])
    assert r.status_code == 503 and r.json()["error"] == "order_persist_failed"
    assert orders(p["id"]) == [] and len(fake_pp.orders) == 1                # PayPal order exists, ours was rolled back
    assert ctx.c.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()["state"] == "AUTHORIZED"

    retry = create(ctx, p["id"])
    assert retry.status_code == 200 and retry.json()["paypal_order_id"] == next(iter(fake_pp.orders))
    assert len(fake_pp.orders) == 1 and len(orders(p["id"])) == 1             # PayPal-Request-Id idempotency: still one order


FLUSH_FAILURES = {
    "operational": OperationalError("INSERT INTO payment_orders", {}, Exception("connection lost")),
    "data": DataError("INSERT INTO payment_orders", {}, Exception("value too long")),
    "generic": SQLAlchemyError("unexpected persistence failure"),
}


def fail_first_order_flush(monkeypatch, exc):
    """Make the first flush that contains a new PaymentOrder (the initial insert in create_order) raise `exc`, once."""
    real_flush, real_rollback = Session.flush, Session.rollback
    state = {"armed": True, "rollbacks": 0}

    def flaky_flush(self, *a, **kw):
        if state["armed"] and any(isinstance(o, PaymentOrder) for o in self.new):
            state["armed"] = False
            raise exc
        return real_flush(self, *a, **kw)

    def counting_rollback(self, *a, **kw):
        state["rollbacks"] += 1
        return real_rollback(self, *a, **kw)
    monkeypatch.setattr(Session, "flush", flaky_flush)
    monkeypatch.setattr(Session, "rollback", counting_rollback)
    return state


@pytest.mark.parametrize("name", FLUSH_FAILURES)
def test_non_integrity_error_on_the_initial_flush_gives_503_and_a_safe_retry(ctx, fake_pp, monkeypatch, name):
    p = authorized(ctx)
    state = fail_first_order_flush(monkeypatch, FLUSH_FAILURES[name])

    r = create(ctx, p["id"])
    assert r.status_code == 503 and r.json()["error"] == "order_persist_failed", r.text
    assert state["rollbacks"] >= 1                                            # the session was rolled back, not reused
    assert orders(p["id"]) == [] and len(fake_pp.orders) == 1                 # PayPal order exists; nothing of ours was saved
    assert ctx.c.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()["state"] == "AUTHORIZED"
    with SessionLocal() as db:                                                # the approval was NOT consumed by the failed attempt
        assert all(a.consumed_at is None for a in db.scalars(select(Approval).where(Approval.proposal_id == p["id"])))
    assert "payment.order_created" not in audit_actions(p["id"])

    retry = create(ctx, p["id"])                                              # idempotent retry: same PayPal order, linked now
    assert retry.status_code == 200 and retry.json()["paypal_order_id"] == next(iter(fake_pp.orders))
    assert len(fake_pp.orders) == 1 and len(orders(p["id"])) == 1
    again = create(ctx, p["id"])
    assert again.status_code == 200 and again.json() == retry.json()


def test_initial_flush_failure_leaves_the_session_usable(ctx, fake_pp, monkeypatch):
    from app.core.errors import ServiceError
    from app.payments import service
    p = authorized(ctx)
    uid = user_id_of(p["id"])
    fail_first_order_flush(monkeypatch, FLUSH_FAILURES["operational"])
    with SessionLocal() as db:
        with pytest.raises(ServiceError) as ei:
            service.create_order(db, uid, p["id"])
        assert ei.value.status_code == 503 and ei.value.code == "order_persist_failed"
        assert not any(isinstance(o, PaymentOrder) for o in db.new)            # the pending row was discarded by the rollback
        assert db.scalars(select(PurchaseProposal).where(PurchaseProposal.id == p["id"])).one().state == "AUTHORIZED"
        assert service.create_order(db, uid, p["id"])["paypal_order_id"] == next(iter(fake_pp.orders))   # same session, retry works


def test_integrity_error_race_resolution_is_unaffected_by_the_broader_handler(ctx, fake_pp, monkeypatch):
    """IntegrityError is a SQLAlchemyError subclass: it must still be resolved as a race (200), not reported as a 503."""
    p = authorized(ctx)
    uid = user_id_of(p["id"])
    real = fake_pp.create_order

    def create_then_lose_race(**kw):
        out = real(**kw)
        commit_competing_order(p["id"], out["id"], uid)
        return out
    monkeypatch.setattr(fake_pp, "create_order", create_then_lose_race)
    assert create(ctx, p["id"]).status_code == 200


def test_paypal_error_still_records_failure_and_creates_no_order(ctx, fake_pp, monkeypatch):
    from app.payments import paypal
    p = authorized(ctx)

    def boom(**kw):
        raise paypal.PayPalError(422, {"details": [{"issue": "AMOUNT_MISMATCH"}]})
    monkeypatch.setattr(fake_pp, "create_order", boom)
    r = create(ctx, p["id"])
    assert r.status_code == 502 and orders(p["id"]) == [] and "payment.order_failed" in audit_actions(p["id"])


# ---------------------------------------------------------------- real concurrency
def test_concurrent_create_order_requests_yield_one_order(ctx, fake_pp, monkeypatch):
    p = authorized(ctx)
    real = fake_pp.create_order

    def slow_create(**kw):
        time.sleep(0.05)                                                     # widen the window so the requests genuinely overlap
        return real(**kw)
    monkeypatch.setattr(fake_pp, "create_order", slow_create)
    results = []

    def go():
        r = create(ctx, p["id"])
        results.append((r.status_code, r.json()))
    ts = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]

    codes = [c for c, _ in results]
    assert 500 not in codes and 200 in codes, results
    for c, body in results:      # every non-200 is a clean, retryable domain error (SQLite may report lock contention as a 503)
        assert c == 200 or body.get("error") in {"order_persist_failed", "concurrent_modification", "order_exists"}, (c, body)
    ids = {b["paypal_order_id"] for c, b in results if c == 200}
    assert len(ids) == 1 and len(fake_pp.orders) == 1 and len(orders(p["id"])) == 1
    assert create(ctx, p["id"]).json()["paypal_order_id"] in ids              # a later retry returns the same order
