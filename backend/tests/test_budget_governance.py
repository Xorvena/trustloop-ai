"""Milestone 2: daily/weekly limits, budget reservations and concurrency safety. PayPal is the in-memory FakePayPal."""
import threading
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.database.session import SessionLocal
from app.models import AuditLog, Transaction, PurchaseProposal, utcnow
from tests.conftest import expire_approvals, make_user, reprice

D = Decimal


def checks(p):
    return {c["rule"]: c for c in p["decision_explanation"]["checks"]}


def policy_id(ctx):
    return ctx.c.get("/api/policies", headers=ctx.h).json()[0]["id"]


def patch_policy(ctx, **fields):
    r = ctx.c.patch(f"/api/policies/{policy_id(ctx)}", headers=ctx.h, json=fields)
    assert r.status_code == 200, r.text
    return r.json()


def new_policy(ctx, **fields):
    body = {"name": "test", "max_budget": "75000", "approval_threshold": "25000", **fields}
    r = ctx.c.post("/api/policies", headers=ctx.h, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def budget(ctx):
    return ctx.c.get("/api/budget", headers=ctx.h).json()


def state(ctx, p):
    return ctx.c.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()["state"]


def pay(ctx, p):
    """Approve if needed, create the order and capture. Returns the capture response."""
    if p["state"] == "PENDING_APPROVAL":
        assert ctx.approve(p["id"]).status_code == 200
    o = ctx.c.post("/api/payments/create-order", headers=ctx.h, json={"proposal_id": p["id"]})
    assert o.status_code == 200, o.text
    return ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": o.json()["paypal_order_id"]})


def age_purchase(proposal_id, delta):
    """Pretend the purchase happened `delta` ago (affects both the proposal and its capture time)."""
    with SessionLocal() as db:
        p = db.get(PurchaseProposal, proposal_id)
        p.created_at = utcnow() - delta
        for t in db.scalars(select(Transaction).where(Transaction.proposal_id == proposal_id)):
            t.created_at = utcnow() - delta
        db.commit()


# ------------------------------------------------------------------ reservations: pending proposals hold budget
def test_pending_proposal_reserves_budget(ctx):
    a = ctx.propose("laptop", "LT-AERO14").json()                 # 62,990, needs approval, still PENDING
    assert a["state"] == "PENDING_APPROVAL"
    b = ctx.propose("laptop", "LT-ASUS-VB16").json()              # 52,990 would exceed 75,000 - 62,990 reserved
    assert b["decision"] == "BLOCKED" and checks(b)["budget_remaining"]["passed"] is False
    assert "already committed 62990" in checks(b)["budget_remaining"]["detail"]
    bs = budget(ctx)
    assert (D(bs["reserved"]), D(bs["spent"]), D(bs["committed"]), D(bs["remaining"])) == (D("62990"), D(0), D("62990"), D("12010"))
    assert bs["items"][0]["holds_budget_as"] == "reserved" and bs["items"][0]["state"] == "PENDING_APPROVAL"


@pytest.mark.parametrize("how", ["reject", "cancel", "expire"])
def test_reservation_is_released_when_proposal_is_rejected_cancelled_or_expires(ctx, how):
    a = ctx.propose("laptop", "LT-AERO14").json()
    if how == "reject":
        assert ctx.approve(a["id"], "reject").status_code == 200
    elif how == "cancel":
        assert ctx.c.post(f"/api/proposals/{a['id']}/cancel", headers=ctx.h).status_code == 200
    else:
        expire_approvals(a["id"])
    b = ctx.propose("laptop", "LT-ASUS-VB16").json()
    assert checks(b)["budget_remaining"]["passed"] is True and b["decision"] == "REQUIRES_APPROVAL"
    assert D(budget(ctx)["reserved"]) == D("52990")                # only the new proposal holds budget


def test_reservation_is_kept_when_the_capture_response_mismatches(ctx, fake_pp):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ctx.approve(p["id"])
    o = ctx.c.post("/api/payments/create-order", headers=ctx.h, json={"proposal_id": p["id"]}).json()
    assert D(budget(ctx)["reserved"]) == D("31990")
    fake_pp.tamper_amount = True                                  # PayPal response fails our verification => held for review
    r = ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": o["paypal_order_id"]})
    assert r.status_code == 502 and state(ctx, p) == "PAYPAL_ORDER_CREATED"
    bs = budget(ctx)
    assert (D(bs["reserved"]), D(bs["spent"]), D(bs["committed"])) == (D("31990"), 0, D("31990"))


def test_blocked_proposals_hold_nothing(ctx):
    ctx.propose("laptop", "LT-TITAN16")                           # BLOCKED (exceeds agent max)
    assert D(budget(ctx)["committed"]) == 0


def test_capture_moves_reserved_to_spent_without_double_counting(ctx, fake_pp):
    p = ctx.propose("laptop", "LT-LITE13").json()
    ctx.approve(p["id"])
    o = ctx.c.post("/api/payments/create-order", headers=ctx.h, json={"proposal_id": p["id"]}).json()
    before = budget(ctx)
    assert (D(before["reserved"]), D(before["spent"])) == (D("31990"), D(0))
    assert ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": o["paypal_order_id"]}).status_code == 200
    after = budget(ctx)
    assert (D(after["reserved"]), D(after["spent"]), D(after["committed"]), D(after["remaining"])) == (D(0), D("31990"), D("31990"), D("43010"))
    again = ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": o["paypal_order_id"]})   # duplicate capture request
    assert again.status_code == 200 and D(budget(ctx)["committed"]) == D("31990") and fake_pp.capture_calls == 1


# ------------------------------------------------------------------ overall budget, exact boundaries
@pytest.mark.parametrize("budget_value,decision", [("31990.00", "REQUIRES_APPROVAL"), ("31989.99", "BLOCKED")])
def test_overall_budget_boundary(ctx, budget_value, decision):
    new_policy(ctx, max_budget=budget_value)
    assert ctx.propose("laptop", "LT-LITE13").json()["decision"] == decision


@pytest.mark.parametrize("limit,decision", [("31990.00", "REQUIRES_APPROVAL"), ("31989.99", "BLOCKED")])
@pytest.mark.parametrize("window", ["daily_limit", "weekly_limit"])
def test_daily_and_weekly_limit_boundaries(ctx, window, limit, decision):
    patch_policy(ctx, **{window: limit})
    p = ctx.propose("laptop", "LT-LITE13").json()
    assert p["decision"] == decision
    assert checks(p)[window]["passed"] is (decision != "BLOCKED")
    if decision == "BLOCKED":
        assert "exceeds the" in checks(p)[window]["detail"]


def test_limits_apply_alongside_the_overall_budget(ctx):
    patch_policy(ctx, daily_limit="70000", weekly_limit="75000")
    a = ctx.propose("laptop", "LT-AERO14").json()                   # 62,990: within everything
    assert a["decision"] == "REQUIRES_APPROVAL"
    b = ctx.propose("laptop", "KB-MECH").json()                     # 6,490 -> 69,480: fits daily (70,000) and overall
    assert b["decision"] == "APPROVED"
    c = ctx.propose("laptop", "MN-27QHD").json()                    # would exceed the 70,000 daily limit
    assert c["decision"] == "BLOCKED" and checks(c)["daily_limit"]["passed"] is False
    patch_policy(ctx, daily_limit="75000")                          # same ceiling as the overall budget: both are checked
    d = ctx.propose("laptop", "MN-27QHD").json()
    assert d["decision"] == "BLOCKED" and checks(d)["budget_remaining"]["passed"] is False    # the overall budget is enforced alongside the window


def test_rolling_windows_age_out_but_overall_budget_does_not(ctx, fake_pp):
    patch_policy(ctx, daily_limit="40000", weekly_limit="60000")
    first = ctx.propose("laptop", "LT-LITE13").json()
    assert pay(ctx, first).status_code == 200                         # 31,990 captured just now
    hp = ctx.propose("laptop", "HP-WAVE").json()                      # 15,000 > 40,000 - 31,990
    assert hp["decision"] == "BLOCKED" and checks(hp)["daily_limit"]["passed"] is False and checks(hp)["weekly_limit"]["passed"] is True
    age_purchase(first["id"], timedelta(hours=25))                    # captured yesterday: out of the 24 h window, inside the week
    hp2 = ctx.propose("laptop", "HP-WAVE").json()
    assert hp2["decision"] == "APPROVED" and checks(hp2)["daily_limit"]["passed"] is True
    ctx.c.post(f"/api/proposals/{hp2['id']}/cancel", headers=ctx.h)
    age_purchase(first["id"], timedelta(days=8))                      # out of the weekly window too, but still part of the overall budget
    bs = budget(ctx)
    assert bs["limits"]["daily"]["used"] == "0.00" and bs["limits"]["weekly"]["used"] == "0.00"
    assert D(bs["committed"]) == D("31990") and D(bs["remaining"]) == D("43010")


def test_capture_time_not_proposal_time_places_a_purchase_in_the_window(ctx, fake_pp):
    """Proposed 2 days ago, captured now: it counts toward today's daily limit."""
    patch_policy(ctx, daily_limit="35000")
    p = ctx.propose("laptop", "LT-LITE13").json()
    ctx.approve(p["id"])
    o = ctx.c.post("/api/payments/create-order", headers=ctx.h, json={"proposal_id": p["id"]}).json()
    ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": o["paypal_order_id"]})
    with SessionLocal() as db:
        db.get(PurchaseProposal, p["id"]).created_at = utcnow() - timedelta(days=2)
        db.commit()
    assert D(budget(ctx)["limits"]["daily"]["used"]) == D("31990")
    assert ctx.propose("laptop", "KB-MECH").json()["decision"] == "BLOCKED"        # 6,490 > 35,000 - 31,990


# ------------------------------------------------------------------ agent-specific limits and precedence
def test_agent_limit_blocks_only_that_agent_and_can_be_cleared(ctx):
    code = ctx.agents["laptop"]
    r = ctx.c.patch(f"/api/agents/{code}", headers=ctx.h, json={"daily_limit": "10000", "weekly_limit": "20000"})
    assert r.status_code == 200 and D(r.json()["daily_limit"]) == D("10000")
    ok = ctx.propose("laptop", "KB-MECH").json()                      # 6,490 <= 10,000
    assert ok["decision"] == "APPROVED"
    over = ctx.propose("laptop", "HP-WAVE").json()                    # 15,000 > 10,000 - 6,490
    assert over["decision"] == "BLOCKED" and checks(over)["agent_daily_limit"]["passed"] is False
    other = ctx.propose("furniture", "FR-CHAIR") if "FR-CHAIR" in ctx.products else None
    if other is not None:
        assert checks(other.json()).get("agent_daily_limit") is None   # the other agent has no agent limit
    cleared = ctx.c.patch(f"/api/agents/{code}", headers=ctx.h, json={"daily_limit": None}).json()
    assert cleared["daily_limit"] is None and D(cleared["weekly_limit"]) == D("20000")    # clearing one limit leaves the other untouched
    assert ctx.c.patch(f"/api/agents/{code}", headers=ctx.h, json={"weekly_limit": None}).json()["weekly_limit"] is None
    final = ctx.propose("laptop", "HP-WAVE").json()
    assert final["decision"] == "APPROVED", [(r, c["detail"]) for r, c in checks(final).items() if not c["passed"]]


@pytest.mark.parametrize("policy_daily,agent_daily,blocking_rule", [
    ("50000", "10000", "agent_daily_limit"),    # agent limit is stricter: it wins
    ("10000", "50000", "daily_limit"),          # policy limit is stricter: an agent limit can never loosen it
])
def test_most_restrictive_limit_wins(ctx, policy_daily, agent_daily, blocking_rule):
    patch_policy(ctx, daily_limit=policy_daily)
    ctx.c.patch(f"/api/agents/{ctx.agents['laptop']}", headers=ctx.h, json={"daily_limit": agent_daily})
    p = ctx.propose("laptop", "HP-WAVE").json()                       # 15,000
    assert p["decision"] == "BLOCKED"
    failed = {r for r, c in checks(p).items() if not c["passed"]}
    assert failed == {blocking_rule}


def test_agent_limit_validation(ctx):
    code = ctx.agents["laptop"]
    for bad in ({"daily_limit": "0"}, {"daily_limit": "-5"}, {"weekly_limit": "abc"}, {"daily_limit": "10.123"}):
        assert ctx.c.patch(f"/api/agents/{code}", headers=ctx.h, json=bad).status_code == 422, bad
    assert ctx.c.patch(f"/api/agents/{code}", headers=ctx.h, json={"daily_limit": "9000", "weekly_limit": "5000"}).status_code == 422
    ctx.c.patch(f"/api/agents/{code}", headers=ctx.h, json={"weekly_limit": "5000"})
    assert ctx.c.patch(f"/api/agents/{code}", headers=ctx.h, json={"daily_limit": "9000"}).status_code == 422   # resulting state is checked too


# ------------------------------------------------------------------ duplicates and retries
def test_duplicate_submission_does_not_double_reserve(ctx):
    first = ctx.propose("laptop", "LT-LITE13").json()
    second = ctx.propose("laptop", "LT-LITE13").json()               # a retry of the same request
    assert first["state"] == "PENDING_APPROVAL" and second["decision"] == "BLOCKED" and checks(second)["duplicate_purchase"]["passed"] is False
    assert D(budget(ctx)["reserved"]) == D("31990")


def test_with_duplicate_check_off_every_copy_is_still_budgeted(ctx):
    patch_policy(ctx, duplicate_purchase_check=False)
    states = [ctx.propose("laptop", "LT-LITE13").json() for _ in range(3)]
    assert [s["state"] for s in states] == ["PENDING_APPROVAL", "PENDING_APPROVAL", "BLOCKED"]      # 2 x 31,990 fit in 75,000; a third does not
    assert D(budget(ctx)["reserved"]) == D("63980")


# ------------------------------------------------------------------ concurrency
def run_threads(n, fn):
    out, errors = [None] * n, []
    gate = threading.Barrier(n)

    def work(i):
        try:
            gate.wait(timeout=10)
            out[i] = fn(i)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    ts = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join(timeout=120) for t in ts]
    assert not errors, errors
    return out


@pytest.mark.parametrize("constraint", ["overall_budget", "daily_limit"])
def test_concurrent_proposals_cannot_exceed_the_limit(ctx, constraint):
    patch_policy(ctx, duplicate_purchase_check=False, **({"daily_limit": "75000"} if constraint == "daily_limit" else {}))
    rs = run_threads(8, lambda i: ctx.propose("laptop", "LT-LITE13"))   # each holds 31,990; only two fit within 75,000
    assert all(r.status_code == 201 for r in rs), [r.text for r in rs if r.status_code != 201]
    states = sorted(r.json()["state"] for r in rs)
    assert states.count("PENDING_APPROVAL") == 2 and states.count("BLOCKED") == 6, states
    bs = budget(ctx)
    assert D(bs["reserved"]) == D("63980") and D(bs["remaining"]) == D("11020")
    assert len([i for i in bs["items"] if i["holds_budget_as"] == "reserved"]) == 2


def test_concurrent_amendments_cannot_jointly_exceed_the_budget(ctx):
    """Two authorized proposals (15,000 + 6,490) are both amended to 40,000 at once: only one can hold that much of 75,000."""
    a = ctx.propose("laptop", "HP-WAVE").json()
    b = ctx.propose("laptop", "KB-MECH").json()
    assert a["state"] == b["state"] == "AUTHORIZED"
    reprice("HP-WAVE", "40000")
    reprice("KB-MECH", "40000")
    rs = run_threads(2, lambda i: ctx.c.post(f"/api/proposals/{(a, b)[i]['id']}/amend", headers=ctx.h))
    assert all(r.status_code == 200 for r in rs), [r.text for r in rs]
    assert sorted(r.json()["state"] for r in rs) == ["BLOCKED", "PENDING_APPROVAL"]
    assert D(budget(ctx)["reserved"]) <= D("75000")


def test_concurrent_proposals_from_two_users_do_not_interfere(ctx, client):
    other_h = make_user(client, "b@example.com")
    client.post("/api/demo/seed", headers=other_h)
    other_agent = client.get("/api/agents", headers=other_h).json()[0]["agent_id"]
    prods = {p["sku"]: p["id"] for p in client.get("/api/products", headers=other_h).json()}

    def go(i):
        if i % 2 == 0:
            return ctx.propose("laptop", "LT-AERO14")
        return client.post("/api/proposals", headers=other_h, json={"agent_id": other_agent, "product_id": prods["LT-AERO14"]})
    rs = run_threads(4, go)
    assert all(r.status_code == 201 for r in rs)
    mine = [r.json()["state"] for i, r in enumerate(rs) if i % 2 == 0]
    theirs = [r.json()["state"] for i, r in enumerate(rs) if i % 2 == 1]
    assert sorted(mine) == ["BLOCKED", "PENDING_APPROVAL"] and sorted(theirs) == ["BLOCKED", "PENDING_APPROVAL"]   # one reservation each, per user


# ------------------------------------------------------------------ isolation and reporting
def test_other_users_reservations_are_invisible_and_do_not_consume_my_budget(ctx, client):
    ctx.propose("laptop", "LT-AERO14")
    other = make_user(client, "b@example.com")
    bs = client.get("/api/budget", headers=other).json()
    assert bs["policy_active"] is False and bs["items"] == [] and D(bs["reserved"]) == 0


def test_budget_endpoint_reports_every_limit(ctx):
    patch_policy(ctx, daily_limit="40000", weekly_limit="60000")
    ctx.propose("laptop", "LT-LITE13")
    lim = budget(ctx)["limits"]
    assert lim["overall"] == {"limit": "75000.00", "used": "31990.00", "remaining": "43010.00"}
    assert lim["daily"] == {"limit": "40000.00", "used": "31990.00", "remaining": "8010.00"}
    assert lim["weekly"] == {"limit": "60000.00", "used": "31990.00", "remaining": "28010.00"}


def test_status_changes_that_release_budget_are_audited(ctx):
    a = ctx.propose("laptop", "LT-AERO14").json()
    ctx.c.post(f"/api/proposals/{a['id']}/cancel", headers=ctx.h)
    with SessionLocal() as db:
        moves = [(x.details["from"], x.details["to"]) for x in db.scalars(select(AuditLog).where(AuditLog.proposal_id == a["id"], AuditLog.action == "transaction.status_changed"))]
    assert ("PENDING_APPROVAL", "CANCELLED") in moves
