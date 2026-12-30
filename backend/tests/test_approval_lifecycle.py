"""Milestone 3: approval lifecycle, replay protection, revalidation and atomic transitions. PayPal is the in-memory FakePayPal."""
import threading
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.database.session import SessionLocal
from app.models import Approval, AuditLog, Policy, PurchaseProposal, utcnow
from tests.conftest import expire_approvals, make_user, reprice

D = Decimal


def pending_approval(ctx, p):
    ap = [a for a in ctx.c.get("/api/approvals/pending", headers=ctx.h).json() if a["proposal_id"] == p["id"]]
    assert ap, "no pending approval"
    return ap[0]


def decide(ctx, approval_id, decision="approve", headers=None):
    return ctx.c.post(f"/api/approvals/{approval_id}/decision", headers=headers or ctx.h, json={"decision": decision})


def proposal(ctx, p):
    return ctx.c.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()


def approval_rows(pid):
    with SessionLocal() as db:
        return [(a.status, a.consumed_at is not None) for a in db.scalars(select(Approval).where(Approval.proposal_id == pid).order_by(Approval.created_at))]


def actions(pid):
    with SessionLocal() as db:
        return [a.action for a in db.scalars(select(AuditLog).where(AuditLog.proposal_id == pid).order_by(AuditLog.timestamp))]


def reserved(ctx):
    return D(ctx.c.get("/api/budget", headers=ctx.h).json()["reserved"])


def order(ctx, p):
    return ctx.c.post("/api/payments/create-order", headers=ctx.h, json={"proposal_id": p["id"]})


def run_threads(fns):
    out, errors, gate = [None] * len(fns), [], threading.Barrier(len(fns))

    def work(i):
        try:
            gate.wait(timeout=10)
            out[i] = fns[i]()
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=work, args=(i,)) for i in range(len(fns))]
    [t.start() for t in ts]
    [t.join(timeout=120) for t in ts]
    assert not errors, errors
    return out


# ------------------------------------------------------------------ approvals can only be used once, in the right state
def test_rejected_approval_cannot_be_approved_later(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ap = pending_approval(ctx, p)
    assert decide(ctx, ap["id"], "reject").status_code == 200
    r = decide(ctx, ap["id"], "approve")
    assert r.status_code == 409 and r.json()["error"] == "approval_already_decided"
    assert proposal(ctx, p)["state"] == "REJECTED" and order(ctx, p).status_code == 409
    assert "approval.decision_refused" in actions(p["id"])


def test_approved_approval_cannot_be_decided_again(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ap = pending_approval(ctx, p)
    assert decide(ctx, ap["id"]).status_code == 200
    for again in ("approve", "reject"):
        r = decide(ctx, ap["id"], again)
        assert r.status_code == 409 and r.json()["error"] == "approval_already_decided"
    assert proposal(ctx, p)["state"] == "AUTHORIZED"
    assert actions(p["id"]).count("approval.approved") == 1


def test_expired_approval_is_refused_and_releases_the_reservation(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ap = pending_approval(ctx, p)
    assert reserved(ctx) == D("31990")
    expire_approvals(p["id"])
    r = decide(ctx, ap["id"])
    assert r.status_code == 410 and r.json()["error"] == "approval_expired"
    assert proposal(ctx, p)["state"] == "EXPIRED" and reserved(ctx) == 0
    assert decide(ctx, ap["id"]).status_code == 409                        # and it is not revivable
    assert order(ctx, p).status_code == 409
    assert "approval.expired" in actions(p["id"])


def test_cancelled_proposal_invalidates_its_approval(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ap = pending_approval(ctx, p)
    assert ctx.c.post(f"/api/proposals/{p['id']}/cancel", headers=ctx.h).status_code == 200
    assert approval_rows(p["id"]) == [("INVALIDATED", False)]
    r = decide(ctx, ap["id"])
    assert r.status_code == 409 and r.json()["error"] == "approval_already_decided"
    assert proposal(ctx, p)["state"] == "CANCELLED" and reserved(ctx) == 0


def test_consumed_approval_cannot_authorize_a_second_payment(ctx, fake_pp):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ap = pending_approval(ctx, p)
    decide(ctx, ap["id"])
    o = order(ctx, p).json()
    assert approval_rows(p["id"]) == [("APPROVED", True)]                  # consumed when the PayPal order was created
    assert ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": o["paypal_order_id"]}).status_code == 200
    assert decide(ctx, ap["id"]).status_code == 409
    again = order(ctx, p)
    assert again.status_code == 409 and again.json()["error"] == "invalid_state"
    assert fake_pp.capture_calls == 1 and len(fake_pp.orders) == 1


def test_authorization_that_expires_before_payment_releases_budget_and_cannot_pay(ctx):
    p = ctx.propose("laptop", "HP-WAVE").json()                            # auto-approved: AUTHORIZED, holding 15,000
    assert p["state"] == "AUTHORIZED" and reserved(ctx) == D("15000")
    expire_approvals(p["id"])
    assert reserved(ctx) == 0                                              # the budget endpoint expires it lazily
    assert proposal(ctx, p)["state"] == "EXPIRED"
    assert order(ctx, p).status_code == 409
    assert "authorization.expired" in actions(p["id"])


def test_payment_refuses_an_authorization_that_expired_even_if_nobody_swept_it(ctx):
    p = ctx.propose("laptop", "HP-WAVE").json()
    expire_approvals(p["id"])
    r = order(ctx, p)
    assert r.status_code == 409 and r.json()["error"] in {"approval_expired", "invalid_state"}


# ------------------------------------------------------------------ stale approvals cannot authorize changed proposals
def test_amendment_invalidates_the_old_approval(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    old = pending_approval(ctx, p)
    reprice("LT-LITE13", "30000")
    r = ctx.c.post(f"/api/proposals/{p['id']}/amend", headers=ctx.h)
    assert r.status_code == 200 and r.json()["state"] == "PENDING_APPROVAL"
    assert [s for s, _ in approval_rows(p["id"])] == ["INVALIDATED", "PENDING"]
    stale = decide(ctx, old["id"])
    assert stale.status_code == 409 and stale.json()["error"] == "approval_already_decided"
    assert proposal(ctx, p)["state"] == "PENDING_APPROVAL"                 # still waiting for a decision on the NEW approval
    assert reserved(ctx) == D("30000")                                     # reservation follows the amended amount


def test_changed_details_invalidate_a_pending_approval(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ap = pending_approval(ctx, p)
    with SessionLocal() as db:
        db.get(PurchaseProposal, p["id"]).amount = D("1.00")               # tampering with the stored proposal behind the approval's back
        db.commit()
    r = decide(ctx, ap["id"])
    assert r.status_code == 409 and r.json()["error"] == "approval_invalidated"
    assert approval_rows(p["id"]) == [("INVALIDATED", False)] and "approval.invalidated" in actions(p["id"])


@pytest.mark.parametrize("body", [{"amount": "1.00"}, {"merchant": "Elsewhere"}])
def test_amend_rejects_client_supplied_financial_values(ctx, body):
    p = ctx.propose("laptop", "LT-LITE13").json()
    r = ctx.c.post(f"/api/proposals/{p['id']}/amend", headers=ctx.h, json=body)
    assert r.status_code == 422
    assert proposal(ctx, p)["amount"] == p["amount"] and approval_rows(p["id"]) == [("PENDING", False)]


@pytest.mark.parametrize("kwargs", [{}, {"json": {}}])
def test_amend_takes_the_price_from_the_catalog(ctx, kwargs):
    p = ctx.propose("laptop", "LT-LITE13").json()
    reprice("LT-LITE13", "30000")
    r = ctx.c.post(f"/api/proposals/{p['id']}/amend", headers=ctx.h, **kwargs)
    assert r.status_code == 200 and D(r.json()["amount"]) == D("30000")
    assert ctx.approve(p["id"]).status_code == 200 and reserved(ctx) == D("30000")


# ------------------------------------------------------------------ revalidation of policy and budget before payment
def block_merchant(ctx, name):
    pid = ctx.c.get("/api/policies", headers=ctx.h).json()[0]["id"]
    r = ctx.c.patch(f"/api/policies/{pid}", headers=ctx.h, json={"approved_merchants": [], "blocked_merchants": [name]})
    assert r.status_code == 200, r.text


def policy_change(ctx, **fields):
    pid = ctx.c.get("/api/policies", headers=ctx.h).json()[0]["id"]
    r = ctx.c.patch(f"/api/policies/{pid}", headers=ctx.h, json=fields)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("change", ["blocklist", "budget", "daily", "agent_paused", "policy_off"])
def test_payment_is_revalidated_against_the_current_rules(ctx, fake_pp, change):
    p = ctx.propose("laptop", "LT-LITE13").json()
    assert ctx.approve(p["id"]).status_code == 200                         # authorized under the rules of that moment
    if change == "blocklist":
        block_merchant(ctx, p["merchant"])
    elif change == "budget":
        policy_change(ctx, max_budget="30000", approval_threshold="20000")
    elif change == "daily":
        policy_change(ctx, daily_limit="30000")
    elif change == "agent_paused":
        assert ctx.c.patch(f"/api/agents/{ctx.agents['laptop']}", headers=ctx.h, json={"status": "inactive"}).status_code == 200
    else:
        policy_change(ctx, is_active=False)
    r = order(ctx, p)
    assert r.status_code == 409 and r.json()["error"] == "revalidation_failed", r.text
    assert proposal(ctx, p)["state"] == "BLOCKED" and not fake_pp.orders   # PayPal was never contacted
    assert reserved(ctx) == 0 and "payment.rejected_revalidation" in actions(p["id"])


def test_capture_is_revalidated_too(ctx, fake_pp):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ctx.approve(p["id"])
    o = order(ctx, p).json()
    block_merchant(ctx, p["merchant"])                                      # rules change between order creation and capture
    r = ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": o["paypal_order_id"]})
    assert r.status_code == 409 and r.json()["error"] == "revalidation_failed" and fake_pp.capture_calls == 0
    assert proposal(ctx, p)["state"] == "FAILED" and reserved(ctx) == 0                      # an order existed, so FAILED (not BLOCKED)
    assert "payment.rejected_revalidation" in actions(p["id"])
    again = ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": o["paypal_order_id"]})
    assert again.status_code in (404, 409) and fake_pp.capture_calls == 0                     # the retired order can never be captured


def test_expired_policy_fails_closed_everywhere(ctx, fake_pp):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ctx.approve(p["id"])
    with SessionLocal() as db:                                              # the API refuses past dates, so age it in the database
        for pol in db.scalars(select(Policy)):
            pol.expires_at = utcnow() - timedelta(minutes=1)
        db.commit()
    r = order(ctx, p)
    assert r.status_code == 409 and r.json()["error"] == "revalidation_failed" and not fake_pp.orders
    new = ctx.propose("laptop", "KB-MECH").json()
    assert new["decision"] == "BLOCKED"
    rule = {c["rule"]: c for c in new["decision_explanation"]["checks"]}["policy_valid"]
    assert rule["passed"] is False and "expired" in rule["detail"]
    assert ctx.c.get("/api/budget", headers=ctx.h).json()["policy_lifecycle"] == "expired"


# ------------------------------------------------------------------ atomicity under concurrency
def test_concurrent_approvals_of_one_request_succeed_exactly_once(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ap = pending_approval(ctx, p)
    rs = run_threads([lambda: decide(ctx, ap["id"])] * 6)
    codes = sorted(r.status_code for r in rs)
    assert codes == [200] + [409] * 5, [(r.status_code, r.text) for r in rs]
    assert proposal(ctx, p)["state"] == "AUTHORIZED" and approval_rows(p["id"]) == [("APPROVED", False)]
    assert actions(p["id"]).count("approval.approved") == 1


def test_concurrent_approve_and_reject_yield_one_consistent_outcome(ctx):
    for sku in ("LT-LITE13", "LT-AERO14"):
        p = ctx.propose("laptop", sku).json()
        ap = pending_approval(ctx, p)
        rs = run_threads([lambda: decide(ctx, ap["id"], "approve"), lambda: decide(ctx, ap["id"], "reject"),
                          lambda: decide(ctx, ap["id"], "approve"), lambda: decide(ctx, ap["id"], "reject")])
        assert all(r.status_code in (200, 409) for r in rs), [(r.status_code, r.text) for r in rs]
        winners = [r for r in rs if r.status_code == 200]
        assert len(winners) == 1
        state, (status, _) = proposal(ctx, p)["state"], approval_rows(p["id"])[0]
        assert (state, status) in {("AUTHORIZED", "APPROVED"), ("REJECTED", "REJECTED")}
        ctx.c.post(f"/api/proposals/{p['id']}/cancel", headers=ctx.h)


def test_concurrent_approve_and_cancel_never_leave_an_approved_approval_on_a_cancelled_proposal(ctx):
    for sku in ("LT-LITE13", "LT-AERO14", "LT-ASUS-VB16"):
        p = ctx.propose("laptop", sku).json()
        ap = pending_approval(ctx, p)
        rs = run_threads([lambda: decide(ctx, ap["id"]), lambda: ctx.c.post(f"/api/proposals/{p['id']}/cancel", headers=ctx.h)])
        assert all(r.status_code < 500 for r in rs), [(r.status_code, r.text) for r in rs]
        state, (status, _) = proposal(ctx, p)["state"], approval_rows(p["id"])[0]
        assert (state, status) in {("AUTHORIZED", "APPROVED"), ("CANCELLED", "INVALIDATED")}, (state, status)
        if state == "CANCELLED":
            assert order(ctx, p).status_code == 409                          # nothing can be paid after a cancel
        ctx.c.post(f"/api/proposals/{p['id']}/cancel", headers=ctx.h)


def test_concurrent_decision_and_expiry_sweep_never_overwrite_each_other(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ap = pending_approval(ctx, p)
    rs = run_threads([lambda: decide(ctx, ap["id"]), lambda: ctx.c.get("/api/budget", headers=ctx.h), lambda: ctx.c.get("/api/approvals/pending", headers=ctx.h)])
    assert all(r.status_code < 500 for r in rs)
    state, (status, _) = proposal(ctx, p)["state"], approval_rows(p["id"])[0]
    assert (state, status) == ("AUTHORIZED", "APPROVED")


# ------------------------------------------------------------------ errors, ownership, audit
def test_invalid_transitions_use_consistent_error_bodies(ctx, fake_pp):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ctx.c.post(f"/api/proposals/{p['id']}/cancel", headers=ctx.h)
    responses = [ctx.c.post(f"/api/proposals/{p['id']}/cancel", headers=ctx.h), ctx.c.post(f"/api/proposals/{p['id']}/amend", headers=ctx.h, json={}),
                 order(ctx, p), ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": "ORDER0001"})]
    for r in responses:
        assert r.status_code in (404, 409) and set(r.json()) >= {"error", "detail"}, (r.status_code, r.text)
    assert all(r.status_code == 409 for r in responses[:3])


def test_other_users_cannot_decide_my_approval(ctx, client):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ap = pending_approval(ctx, p)
    other = make_user(client, "b@example.com")
    assert decide(ctx, ap["id"], headers=other).status_code == 404
    assert approval_rows(p["id"]) == [("PENDING", False)] and proposal(ctx, p)["state"] == "PENDING_APPROVAL"


def test_approval_audit_trail_is_complete(ctx, fake_pp):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ctx.approve(p["id"])
    o = order(ctx, p).json()
    ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": o["paypal_order_id"]})
    a = actions(p["id"])
    for needed in ("proposal.created", "approval.approved", "payment.order_created", "payment.captured"):
        assert needed in a, (needed, a)
    assert a.index("approval.approved") < a.index("payment.order_created") < a.index("payment.captured")
