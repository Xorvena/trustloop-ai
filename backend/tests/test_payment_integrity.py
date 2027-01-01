"""Phase 3 / M1: payment state integrity. PayPal is always the in-memory fake; no network."""
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.database.session import SessionLocal, engine
from app.models import AuditLog, PaymentOrder, PurchaseProposal, Transaction
from app.payments import paypal
from tests.conftest import expire_approvals
from tests.test_budget_governance import run_threads


def pay_setup(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    assert ctx.approve(p["id"]).status_code == 200
    r = ctx.c.post("/api/payments/create-order", headers=ctx.h, json={"proposal_id": p["id"]})
    assert r.status_code == 200, r.text
    return p["id"], r.json()["paypal_order_id"]


def snap(pid):
    with SessionLocal() as db:
        po = db.scalars(select(PaymentOrder).where(PaymentOrder.proposal_id == pid)).one()
        n = len(db.scalars(select(Transaction).where(Transaction.proposal_id == pid)).all())
        return db.get(PurchaseProposal, pid).state, po.status, n


def audits(pid, action):
    with SessionLocal() as db:
        return [a.details for a in db.scalars(select(AuditLog).where(AuditLog.proposal_id == pid, AuditLog.action == action))]


def capture(ctx, oid):
    return ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": oid})


def reconcile(ctx, oid):
    return ctx.c.post("/api/payments/reconcile", headers=ctx.h, json={"paypal_order_id": oid})


def cancel(ctx, pid):
    return ctx.c.post(f"/api/proposals/{pid}/cancel", headers=ctx.h)


def completed_webhook(ctx, oid, eid="WH-C", etype="PAYMENT.CAPTURE.COMPLETED"):
    return ctx.c.post("/api/payments/webhook", json={"id": eid, "event_type": etype, "resource": {
        "id": f"CAP{oid}", "supplementary_data": {"related_ids": {"order_id": oid}}}})


def raising(exc):
    def f(*a, **k):
        raise exc
    return f


def capture_then_lose_response(fake, monkeypatch, exc=None):
    """PayPal takes the money, but we never see the answer."""
    real = fake.capture_order

    def f(order_id, request_id):
        real(order_id, request_id)
        raise exc or paypal.PayPalError(0, "network error: ReadTimeout")
    monkeypatch.setattr(fake, "capture_order", f)


def make_due():
    """Stand-in for waiting out the backoff."""
    with SessionLocal() as db:
        for po in db.scalars(select(PaymentOrder)):
            po.next_check_at = None
        db.commit()


def sweep():
    from app.payments import sweeper
    make_due()
    return sweeper.sweep_once()


@pytest.fixture
def no_grace(monkeypatch):
    monkeypatch.setattr(get_settings(), "payment_capture_grace_seconds", 0)


ERRORS = [paypal.PayPalError(0, "network error: ReadTimeout"), paypal.PayPalError(500, {}), paypal.PayPalError(429, {}),
          paypal.PayPalError(400, {}), ValueError("garbage body"), RuntimeError("boom")]


@pytest.mark.parametrize("exc", ERRORS, ids=["timeout", "500", "429", "400", "ValueError", "RuntimeError"])
def test_uncertain_outcome_is_unknown_not_failed(ctx, fake_pp, monkeypatch, exc):
    pid, oid = pay_setup(ctx)
    monkeypatch.setattr(fake_pp, "capture_order", raising(exc))
    r = capture(ctx, oid)
    assert r.status_code == 202 and r.json()["payment_status"] == "PENDING"
    assert snap(pid) == ("PAYPAL_ORDER_CREATED", "UNKNOWN", 0)
    assert audits(pid, "payment.capture_unknown")


def test_timeout_after_paypal_captured_is_recorded_by_immediate_lookup(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    capture_then_lose_response(fake_pp, monkeypatch)
    assert capture(ctx, oid).status_code == 200
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1)


def lose_lookup_too(fake, monkeypatch):
    real = fake.get_order
    monkeypatch.setattr(fake, "get_order", raising(paypal.PayPalError(503, {})))
    return lambda: monkeypatch.setattr(fake, "get_order", real)


@pytest.mark.parametrize("recover", ["webhook", "sweeper", "reconcile", "retry"])
def test_timeout_is_eventually_recorded_exactly_once(ctx, fake_pp, monkeypatch, recover):
    pid, oid = pay_setup(ctx)
    capture_then_lose_response(fake_pp, monkeypatch)
    restore = lose_lookup_too(fake_pp, monkeypatch)
    assert capture(ctx, oid).status_code == 202
    restore()
    {"webhook": lambda: completed_webhook(ctx, oid), "sweeper": sweep,
     "reconcile": lambda: reconcile(ctx, oid), "retry": lambda: capture(ctx, oid)}[recover]()
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1)
    sweep(), reconcile(ctx, oid), completed_webhook(ctx, oid, "WH-2"), capture(ctx, oid)
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1) and fake_pp.capture_calls == 1
    assert len(audits(pid, "payment.captured")) == 1


def test_webhook_is_not_consumed_when_lookup_fails(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    fake_pp.capture_order(oid, "x")
    restore = lose_lookup_too(fake_pp, monkeypatch)
    assert completed_webhook(ctx, oid).status_code == 503
    restore()
    assert completed_webhook(ctx, oid).json()["status"] == "reconciled"       # same event id, redelivered
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1)


def during_capture(ctx, fake, monkeypatch, hook):
    pid, oid = pay_setup(ctx)
    real, seen = fake.capture_order, {}

    def f(order_id, request_id):
        res = real(order_id, request_id)
        seen["hook"] = hook(pid, oid)
        seen["mid"] = snap(pid)
        return res
    monkeypatch.setattr(fake, "capture_order", f)
    return pid, capture(ctx, oid), seen


def test_cancel_cannot_overwrite_an_in_flight_capture(ctx, fake_pp, monkeypatch):
    pid, r, seen = during_capture(ctx, fake_pp, monkeypatch, lambda p, o: cancel(ctx, p))
    assert seen["hook"].status_code == 409 and seen["hook"].json()["error"] == "payment_in_flight"
    assert r.status_code == 200 and snap(pid) == ("CAPTURED", "COMPLETED", 1)


def test_expiry_sweep_skips_an_in_flight_capture(ctx, fake_pp, monkeypatch):
    def hook(p, o):
        expire_approvals(p)
        return ctx.c.get("/api/budget", headers=ctx.h)
    pid, r, seen = during_capture(ctx, fake_pp, monkeypatch, hook)
    assert seen["mid"] == ("PAYPAL_ORDER_CREATED", "CAPTURING", 0)
    assert r.status_code == 200 and snap(pid) == ("CAPTURED", "COMPLETED", 1)


def test_concurrent_second_capture_and_create_order_are_refused(ctx, fake_pp, monkeypatch):
    def hook(p, o):
        return capture(ctx, o), ctx.c.post("/api/payments/create-order", headers=ctx.h, json={"proposal_id": p}), reconcile(ctx, o)
    pid, r, seen = during_capture(ctx, fake_pp, monkeypatch, hook)
    second, create, rec = seen["hook"]
    assert second.json()["error"] == "capture_in_progress" and create.json()["error"] == "payment_in_flight"
    assert r.status_code == 200 and fake_pp.capture_calls == 1 and snap(pid) == ("CAPTURED", "COMPLETED", 1)


def test_unknown_blocks_cancel_and_expiry_and_keeps_budget(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    monkeypatch.setattr(fake_pp, "capture_order", raising(paypal.PayPalError(500, {})))
    capture(ctx, oid)
    expire_approvals(pid)
    budget = ctx.c.get("/api/budget", headers=ctx.h).json()
    assert budget["reserved"] == "31990.00" and budget["items"][0]["cancellable"] is False
    assert cancel(ctx, pid).json()["error"] == "payment_in_flight"
    assert snap(pid) == ("PAYPAL_ORDER_CREATED", "UNKNOWN", 0)


def test_not_captured_is_released_only_after_the_grace_period(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    monkeypatch.setattr(fake_pp, "capture_order", raising(paypal.PayPalError(500, {})))
    capture(ctx, oid)
    sweep()
    assert snap(pid)[1] == "UNKNOWN"
    monkeypatch.setattr(get_settings(), "payment_capture_grace_seconds", 0)
    sweep()
    assert snap(pid) == ("PAYPAL_ORDER_CREATED", "CREATED", 0)
    assert cancel(ctx, pid).status_code == 200


def test_crash_leaving_capturing_is_recovered(ctx, fake_pp, no_grace):
    pid, oid = pay_setup(ctx)
    with SessionLocal() as db:                       # process died right after the claim; PayPal did capture
        db.scalars(select(PaymentOrder)).one().status = "CAPTURING"
        db.commit()
    fake_pp.capture_order(oid, "x")
    sweep()
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1)


def test_fresh_capturing_is_left_alone_by_the_sweeper(ctx, fake_pp, monkeypatch):
    pid, r, seen = during_capture(ctx, fake_pp, monkeypatch, lambda p, o: sweep())
    assert seen["mid"] == ("PAYPAL_ORDER_CREATED", "CAPTURING", 0) and snap(pid)[2] == 1


@pytest.mark.parametrize("issue,status", [("INSTRUMENT_DECLINED", 402), ("ORDER_NOT_APPROVED", 409)])
def test_definitive_refusals_stay_payable_and_use_a_new_request_id(ctx, fake_pp, monkeypatch, issue, status):
    pid, oid = pay_setup(ctx)
    real, ids = fake_pp.capture_order, []

    def f(order_id, request_id):
        ids.append(request_id)
        if len(ids) == 1:
            raise paypal.PayPalError(422, {"details": [{"issue": issue}]})
        return real(order_id, request_id)
    monkeypatch.setattr(fake_pp, "capture_order", f)
    assert capture(ctx, oid).status_code == status
    assert snap(pid) == ("PAYPAL_ORDER_CREATED", "CREATED", 0)
    assert capture(ctx, oid).status_code == 200 and ids[0] != ids[1]


def test_failure_before_the_request_is_sent_is_retryable(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    monkeypatch.setattr(fake_pp, "capture_order", raising(paypal.PayPalNotSent(0, "oauth failed")))
    assert capture(ctx, oid).status_code == 502
    assert snap(pid) == ("PAYPAL_ORDER_CREATED", "CREATED", 0)


def test_already_captured_is_looked_up_and_recorded(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    capture_then_lose_response(fake_pp, monkeypatch, paypal.PayPalError(422, {"details": [{"issue": "ORDER_ALREADY_CAPTURED"}]}))
    assert capture(ctx, oid).status_code == 200 and snap(pid) == ("CAPTURED", "COMPLETED", 1)


def mutate(fake, monkeypatch, change):
    real = fake._captured_view

    def view(order_id):
        res = real(order_id)
        change(res)
        return res
    monkeypatch.setattr(fake, "_captured_view", view)


def unit(r):
    return r["purchase_units"][0]


def cap(r):
    return unit(r)["payments"]["captures"][0]


MISMATCHES = {
    "amount": lambda r: cap(r)["amount"].update(value="1.00"),
    "currency": lambda r: cap(r)["amount"].update(currency_code="EUR"),
    "reference": lambda r: unit(r).update(reference_id="someone-else"),
    "custom_id": lambda r: cap(r).update(custom_id="someone-else"),
    "order_id": lambda r: r.update(id="OTHER"),
    "two_units": lambda r: r["purchase_units"].append(dict(unit(r))),
    "two_captures": lambda r: unit(r)["payments"]["captures"].append(dict(cap(r), id="CAP-2")),
}


@pytest.mark.parametrize("kind", MISMATCHES)
def test_mismatch_holds_budget_and_is_never_retried(ctx, fake_pp, monkeypatch, no_grace, kind):
    pid, oid = pay_setup(ctx)
    mutate(fake_pp, monkeypatch, MISMATCHES[kind])
    r = capture(ctx, oid)
    assert r.status_code == 502 and r.json()["error"] == "verification_failed"
    assert snap(pid) == ("PAYPAL_ORDER_CREATED", "MISMATCH", 0)
    d = audits(pid, "payment.mismatch")[0]
    assert d["expected"]["reference_id"] == pid and d["observed"]["captures"]
    sweep(), reconcile(ctx, oid), completed_webhook(ctx, oid), capture(ctx, oid)
    expire_approvals(pid)
    assert ctx.c.get("/api/budget", headers=ctx.h).json()["reserved"] == "31990.00"
    assert cancel(ctx, pid).status_code == 409
    assert snap(pid) == ("PAYPAL_ORDER_CREATED", "MISMATCH", 0) and fake_pp.capture_calls == 1


def test_incomplete_response_is_resolved_by_lookup_not_called_a_mismatch(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    real = fake_pp.capture_order

    def minimal(order_id, request_id):
        real(order_id, request_id)
        return {"id": order_id, "status": "COMPLETED"}
    monkeypatch.setattr(fake_pp, "capture_order", minimal)
    assert capture(ctx, oid).status_code == 200 and snap(pid) == ("CAPTURED", "COMPLETED", 1)


def test_pending_capture_stays_unknown_then_completes(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    real = fake_pp._captured_view
    mutate(fake_pp, monkeypatch, lambda r: cap(r).update(status="PENDING"))
    assert capture(ctx, oid).status_code == 202 and snap(pid) == ("PAYPAL_ORDER_CREATED", "UNKNOWN", 0)
    monkeypatch.setattr(fake_pp, "_captured_view", real)
    sweep()
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1)


def test_declined_capture_status_fails_and_releases(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    mutate(fake_pp, monkeypatch, lambda r: cap(r).update(status="DECLINED"))
    assert capture(ctx, oid).status_code == 502
    assert snap(pid) == ("FAILED", "FAILED", 0)


@pytest.mark.parametrize("previous", ["CANCELLED", "EXPIRED", "FAILED"])
def test_late_capture_is_recorded_once_and_audits_the_previous_state(ctx, fake_pp, previous):
    pid, oid = pay_setup(ctx)
    with SessionLocal() as db:                       # a row left behind by the old code
        db.get(PurchaseProposal, pid).state = previous
        db.scalars(select(PaymentOrder)).one().status = "CANCELLED" if previous == "CANCELLED" else "FAILED"
        db.commit()
    fake_pp.capture_order(oid, "x")
    assert reconcile(ctx, oid).status_code == 200
    completed_webhook(ctx, oid), reconcile(ctx, oid)
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1)
    assert [d["previous_state"] for d in audits(pid, "payment.late_capture_recorded")] == [previous]


def test_late_mismatch_reserves_budget_again(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    assert cancel(ctx, pid).status_code == 200
    fake_pp.capture_order(oid, "x")
    mutate(fake_pp, monkeypatch, MISMATCHES["amount"])
    reconcile(ctx, oid)
    assert snap(pid) == ("PAYPAL_ORDER_CREATED", "MISMATCH", 0)
    assert ctx.c.get("/api/budget", headers=ctx.h).json()["reserved"] == "31990.00"


@pytest.mark.parametrize("etype", ["PAYMENT.CAPTURE.DENIED", "PAYMENT.CAPTURE.COMPLETED"])
def test_later_events_cannot_overwrite_a_successful_capture(ctx, fake_pp, etype):
    pid, oid = pay_setup(ctx)
    assert capture(ctx, oid).status_code == 200
    completed_webhook(ctx, oid, "WH-LATE", etype)
    with SessionLocal() as db:
        assert db.scalars(select(Transaction)).one().payment_status == "COMPLETED"
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1) and cancel(ctx, pid).status_code == 409


def test_reconcile_is_owner_only(ctx, client, fake_pp):
    from tests.conftest import make_user
    _, oid = pay_setup(ctx)
    other = make_user(client, "b@example.com")
    assert client.post("/api/payments/reconcile", headers=other, json={"paypal_order_id": oid}).status_code == 404


@pytest.mark.parametrize("n", [6])
def test_concurrent_reconciliation_records_exactly_once(ctx, fake_pp, n):
    pid, oid = pay_setup(ctx)
    with SessionLocal() as db:
        db.scalars(select(PaymentOrder)).one().status = "UNKNOWN"
        db.commit()
    fake_pp.capture_order(oid, "x")
    rs = run_threads(n, lambda i: sweep() if i % 3 == 0 else reconcile(ctx, oid) if i % 3 == 1 else completed_webhook(ctx, oid, f"WH-{i}"))
    assert all(not hasattr(r, "status_code") or r.status_code == 200 for r in rs), [getattr(r, "text", r) for r in rs]
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1) and len(audits(pid, "payment.captured")) == 1


def test_concurrent_capture_cancel_and_expiry_stay_consistent(ctx, fake_pp):
    pid, oid = pay_setup(ctx)
    rs = run_threads(4, lambda i: capture(ctx, oid) if i < 2 else cancel(ctx, pid) if i == 2 else ctx.c.get("/api/budget", headers=ctx.h))
    assert all(r.status_code < 500 for r in rs), [r.text for r in rs]
    state, order, n = snap(pid)
    assert fake_pp.capture_calls <= 1
    assert (state, order, n) in {("CAPTURED", "COMPLETED", 1), ("CANCELLED", "CANCELLED", 0)}
    assert (n == 1) == (fake_pp.capture_calls == 1)


def test_sweeper_starts_and_stops_with_the_application(monkeypatch):
    import threading
    from fastapi.testclient import TestClient
    from app.main import create_app
    from app.payments import sweeper
    ran = threading.Event()
    monkeypatch.setattr(sweeper, "sweep_once", lambda *a: ran.set())
    monkeypatch.setattr(get_settings(), "payment_sweeper_enabled", True)
    monkeypatch.setattr(get_settings(), "paypal_client_id", "test")
    monkeypatch.setattr(get_settings(), "paypal_client_secret", "test")
    monkeypatch.setattr(get_settings(), "payment_sweeper_interval_seconds", 0.01)
    with TestClient(create_app()):
        assert ran.wait(2)
    ran.clear()
    assert not ran.wait(0.1)


def test_lookup_during_a_live_capture_does_not_disturb_it(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    seen = {}

    def declined_after_a_lookup(order_id, request_id):
        seen["lookup"] = reconcile(ctx, oid).status_code, snap(pid)[1]
        raise paypal.PayPalError(422, {"details": [{"issue": "INSTRUMENT_DECLINED"}]})
    monkeypatch.setattr(fake_pp, "capture_order", declined_after_a_lookup)
    r = capture(ctx, oid)
    assert seen["lookup"] == (202, "CAPTURING")
    assert r.status_code == 402 and snap(pid) == ("PAYPAL_ORDER_CREATED", "CREATED", 0)


def test_completed_webhook_is_redelivered_until_paypal_shows_the_capture(ctx, fake_pp):
    pid, oid = pay_setup(ctx)
    assert completed_webhook(ctx, oid).status_code == 503          # lookup still says "not captured"
    fake_pp.capture_order(oid, "x")
    assert completed_webhook(ctx, oid).json()["status"] == "reconciled"
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1)


def test_failed_lookup_of_an_idle_order_is_not_reported_as_pending(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    monkeypatch.setattr(fake_pp, "get_order", raising(paypal.PayPalError(503, {})))
    r = reconcile(ctx, oid)
    assert r.status_code == 503 and snap(pid)[1] == "CREATED"


def test_database_failure_after_capture_is_recovered(ctx, fake_pp, monkeypatch, no_grace):
    from sqlalchemy.exc import OperationalError
    from app.services import trust
    pid, oid = pay_setup(ctx)
    real = trust.snapshot
    monkeypatch.setattr(trust, "snapshot", raising(OperationalError("x", {}, Exception("connection lost"))))
    assert capture(ctx, oid).status_code == 202 and snap(pid) == ("PAYPAL_ORDER_CREATED", "CAPTURING", 0)
    monkeypatch.setattr(trust, "snapshot", real)
    sweep()
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1) and fake_pp.capture_calls == 1


@pytest.mark.parametrize("status", ["REFUNDED", "PARTIALLY_REFUNDED"])
def test_late_capture_that_was_refunded_is_recorded_with_that_status(ctx, fake_pp, monkeypatch, status):
    pid, oid = pay_setup(ctx)
    fake_pp.capture_order(oid, "x")
    mutate(fake_pp, monkeypatch, lambda r: cap(r).update(status=status))
    assert reconcile(ctx, oid).json()["payment_status"] == status
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1)
    assert ctx.c.get("/api/budget", headers=ctx.h).json()["spent"] == "31990.00"   # refunds do not release budget


# ------------------------------------------------------------------ deterministic interleavings (PostgreSQL row locks)
needs_pg = pytest.mark.skipif(engine.dialect.name != "postgresql",
                              reason="interleaving test: requires PostgreSQL row-level locking (set TEST_DATABASE_URL)")


def interleave(monkeypatch, at_status, first, second):
    """Pause `first` just before it commits order status `at_status`, start `second`, and require that it waits for the lock."""
    import threading
    from app.payments import service
    real, reached, resume, out = service.set_status, threading.Event(), threading.Event(), {}

    def paused(db, po, status, **kw):
        real(db, po, status, **kw)
        if status == at_status and not reached.is_set():
            reached.set()
            assert resume.wait(10)
    monkeypatch.setattr(service, "set_status", paused)
    a = threading.Thread(target=lambda: out.update(first=first()))
    b = threading.Thread(target=lambda: out.update(second=second()))
    a.start()
    assert reached.wait(10)
    b.start()
    b.join(0.7)
    waited = b.is_alive()
    resume.set()
    a.join(20), b.join(20)
    assert waited, "the second request did not wait for the proposal lock"
    return out["first"], out["second"]


@needs_pg
def test_cancel_arriving_while_a_capture_is_being_claimed(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    first, second = interleave(monkeypatch, "CAPTURING", lambda: capture(ctx, oid), lambda: cancel(ctx, pid))
    assert first.status_code == 200 and second.status_code == 409
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1)


@needs_pg
def test_expiry_arriving_while_a_capture_is_being_claimed(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)

    def expire_then_sweep():
        expire_approvals(pid)
        return ctx.c.get("/api/budget", headers=ctx.h)
    first, second = interleave(monkeypatch, "CAPTURING", lambda: capture(ctx, oid), expire_then_sweep)
    assert first.status_code == 200 and second.status_code == 200
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1)


@needs_pg
def test_two_recorders_of_one_capture(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    with SessionLocal() as db:
        db.scalars(select(PaymentOrder)).one().status = "UNKNOWN"
        db.commit()
    fake_pp.capture_order(oid, "x")
    first, second = interleave(monkeypatch, "COMPLETED", lambda: reconcile(ctx, oid), lambda: reconcile(ctx, oid))
    assert first.status_code == second.status_code == 200 and second.json()["already_captured"] is True
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1) and len(audits(pid, "payment.captured")) == 1


@pytest.mark.parametrize("stale_view", ["APPROVED", "VOIDED"])
def test_negative_answer_fetched_before_a_newer_attempt_is_discarded(ctx, fake_pp, monkeypatch, no_grace, stale_view):
    from app.audit import service as audit
    pid, oid = pay_setup(ctx)
    real = fake_pp.get_order

    def slow_lookup(order_id):
        old = {**real(order_id), "status": stale_view}
        with SessionLocal() as db:                       # while we waited for PayPal, a new capture attempt started
            audit.record(db, action="payment.capture_started", actor="payments", proposal_id=pid, details={})
            db.scalars(select(PaymentOrder)).one().status = "CAPTURING"
            db.commit()
        return old
    monkeypatch.setattr(fake_pp, "get_order", slow_lookup)
    reconcile(ctx, oid)
    assert snap(pid) == ("PAYPAL_ORDER_CREATED", "CAPTURING", 0)
