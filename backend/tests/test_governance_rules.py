"""Milestone 4: agent- and merchant-specific governance, precedence, validation and policy expiry."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.database.session import SessionLocal
from app.models import AuditLog, Policy, utcnow
from app.policies import engine as pe
from tests.conftest import make_user

D = Decimal


def checks(p):
    return {c["rule"]: c for c in p["decision_explanation"]["checks"]}


def pol(ctx):
    return ctx.c.get("/api/policies", headers=ctx.h).json()[0]


def patch(ctx, body, headers=None):
    return ctx.c.patch(f"/api/policies/{pol(ctx)['id']}", headers=headers or ctx.h, json=body)


def future(days=30):
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


# ------------------------------------------------------------------ pure engine: precedence and fail-closed behaviour
AGENT = pe.AgentFacts(True, True, "active", D(100000), "INR", ("electronics",))
POLICY = pe.PolicyFacts(True, "INR", D(500000), D(25000), True, True)
PROPOSAL = pe.ProposalFacts(D(10000), "INR", "Acme Store", "electronics", "p1")


def ev(agent=AGENT, policy=POLICY, proposal=PROPOSAL, **ctx):
    base = dict(committed_spend=D(0), approved_merchants=frozenset({"acme store"}), duplicate_exists=False, risk_score=0)
    return pe.evaluate(agent, policy, proposal, pe.ContextFacts(**{**base, **ctx}))


def failed(e):
    return {c.rule for c in e.failed()}


def test_blocklist_beats_allowlist_even_if_both_lists_name_the_merchant():
    e = ev(approved_merchants=frozenset({"Acme Store"}), blocked_merchants=frozenset({"  ACME   store"}) if False else frozenset({"acme store"}))
    assert e.decision == "BLOCKED" and "blocked_merchant" in failed(e)


def test_blocklist_applies_without_a_policy_and_is_case_insensitive():
    e = pe.evaluate(AGENT, None, PROPOSAL, pe.ContextFacts(D(0), frozenset(), False, 0, blocked_merchants=frozenset({"ACME STORE"})))
    assert e.decision == "BLOCKED" and {"policy_valid", "blocked_merchant"} <= failed(e)


def test_no_blocklist_adds_no_extra_rule_and_other_merchants_pass():
    assert "blocked_merchant" not in {c.rule for c in ev().checks}
    e = ev(blocked_merchants=frozenset({"someone else"}))
    assert e.decision == "APPROVED" and "blocked_merchant" in {c.rule for c in e.checks} and not e.failed()


@pytest.mark.parametrize("spent,expected", [(D("0"), "APPROVED"), (D("30000.00"), "APPROVED"), (D("30000.01"), "BLOCKED")])
def test_agent_daily_limit_boundary_is_exact(spent, expected):
    agent = pe.AgentFacts(True, True, "active", D(100000), "INR", ("electronics",), daily_limit=D(40000))
    assert ev(agent=agent, agent_spend_daily=spent).decision == expected


def test_limits_are_independent_ceilings_each_one_can_block():
    pol = pe.PolicyFacts(True, "INR", D(500000), D(25000), True, True, daily_limit=D(20000), weekly_limit=D(30000))
    agent = pe.AgentFacts(True, True, "active", D(100000), "INR", ("electronics",), daily_limit=D(50000), weekly_limit=D(50000))
    assert failed(ev(agent=agent, policy=pol, window_spend_daily=D(15000))) == {"daily_limit"}
    assert failed(ev(agent=agent, policy=pol, window_spend_weekly=D(25000))) == {"weekly_limit"}
    assert failed(ev(agent=agent, policy=pol, agent_spend_daily=D(45000))) == {"agent_daily_limit"}
    assert failed(ev(agent=agent, policy=pol, agent_spend_weekly=D(45000))) == {"agent_weekly_limit"}
    assert ev(agent=agent, policy=pol).decision == "APPROVED"


@pytest.mark.parametrize("lifecycle", ["expired", "inactive"])
def test_non_active_policy_fails_closed(lifecycle):
    pol = pe.PolicyFacts(True, "INR", D(500000), D(25000), True, True, lifecycle=lifecycle)
    e = ev(policy=pol)
    assert e.decision == "BLOCKED" and "policy_valid" in failed(e)


def test_missing_agent_or_policy_fails_closed():
    unknown_agent = pe.AgentFacts(False, False, "inactive", D(0), "", ())     # how a missing/foreign agent reaches the engine
    e = pe.evaluate(unknown_agent, POLICY, PROPOSAL, pe.ContextFacts(D(0), frozenset(), False, 0))
    assert e.decision == "BLOCKED" and "agent_identity" in failed(e)
    assert pe.evaluate(AGENT, None, PROPOSAL, pe.ContextFacts(D(0), frozenset(), False, 0)).decision == "BLOCKED"


def test_policy_level_rules_cannot_be_loosened_by_agent_settings():
    """A generous agent limit adds no allowance: the policy ceiling still applies on its own."""
    pol = pe.PolicyFacts(True, "INR", D(500000), D(25000), True, True, daily_limit=D(5000))
    agent = pe.AgentFacts(True, True, "active", D(100000), "INR", ("electronics",), daily_limit=D(1000000))
    assert ev(agent=agent, policy=pol).decision == "BLOCKED"


# ------------------------------------------------------------------ API: merchant lists
def test_blocked_merchant_cannot_be_purchased_from(ctx):
    r = patch(ctx, {"approved_merchants": [], "blocked_merchants": ["ElectroHub"]})
    assert r.status_code == 200 and r.json()["blocked_merchants"] == ["ElectroHub"] and r.json()["approved_merchants"] == []
    p = ctx.propose("laptop", "KB-MECH").json()                          # sold by ElectroHub
    assert p["decision"] == "BLOCKED" and checks(p)["blocked_merchant"]["passed"] is False
    assert "blocklist" in checks(p)["blocked_merchant"]["detail"]
    assert patch(ctx, {"approved_merchants": ["ElectroHub"]}).status_code == 422                       # cannot approve a blocked merchant
    other = ctx.propose("laptop", "HP-WAVE").json()                      # another merchant is unaffected
    assert "blocked_merchant" in checks(other) and checks(other)["blocked_merchant"]["passed"] is True


def test_conflicting_lists_are_rejected_on_create_and_patch(ctx):
    both = {"name": "x", "max_budget": "1000", "approval_threshold": "500", "approved_merchants": ["Acme"], "blocked_merchants": ["acme  "]}
    r = ctx.c.post("/api/policies", headers=ctx.h, json=both)
    assert r.status_code == 422 and "both approved and blocked" in r.text
    first = pol(ctx)["approved_merchants"][0]
    r = patch(ctx, {"blocked_merchants": [first.upper()]})                # clashes with the stored allowlist, case-insensitively
    assert r.status_code == 422
    assert first in pol(ctx)["approved_merchants"] and pol(ctx)["blocked_merchants"] == []   # nothing was half-applied
    assert ctx.c.post("/api/merchants", headers=ctx.h, json={"name": "Brand New"}).status_code in (200, 201)


def test_approving_a_blocked_merchant_through_the_merchants_endpoint_is_refused(ctx):
    patch(ctx, {"approved_merchants": [], "blocked_merchants": ["Shady Shop"]})
    r = ctx.c.post("/api/merchants", headers=ctx.h, json={"name": "shady  SHOP"})
    assert r.status_code == 409 and "blocklist" in r.json()["detail"]


def test_merchant_list_input_is_normalised_and_bounded(ctx):
    r = patch(ctx, {"blocked_merchants": ["  Foo   Bar ", "foo bar", "", "Baz"]})
    assert r.status_code == 200 and r.json()["blocked_merchants"] == ["Baz", "Foo Bar"]
    assert patch(ctx, {"blocked_merchants": ["m%d" % i for i in range(51)]}).status_code == 422


def test_blocklists_are_per_user(ctx, client):
    patch(ctx, {"approved_merchants": [], "blocked_merchants": ["ElectroHub"]})
    other = make_user(client, "b@example.com")
    client.post("/api/demo/seed", headers=other)
    agent = client.get("/api/agents", headers=other).json()[0]["agent_id"]
    prods = {x["sku"]: x["id"] for x in client.get("/api/products", headers=other).json()}
    r = client.post("/api/proposals", headers=other, json={"agent_id": agent, "product_id": prods["KB-MECH"]}).json()
    assert checks(r).get("blocked_merchant") is None and r["decision"] != "BLOCKED"


# ------------------------------------------------------------------ API: policy validation
@pytest.mark.parametrize("bad", [
    {"daily_limit": "0"}, {"daily_limit": "-1"}, {"weekly_limit": "0"}, {"daily_limit": "abc"}, {"daily_limit": "10.001"},
    {"daily_limit": "80000"},                               # above max_budget (75,000)
    {"weekly_limit": "80000"},
    {"daily_limit": "50000", "weekly_limit": "40000"},      # daily above weekly
    {"max_budget": None}, {"name": None}, {"approval_threshold": "99999999"},
    {"expires_at": "2030-01-01T00:00:00"},                  # no timezone
    {"expires_at": "2001-01-01T00:00:00+00:00"},            # in the past
    {"expires_at": "not-a-date"},
])
def test_invalid_policy_patches_are_rejected_without_side_effects(ctx, bad):
    before = pol(ctx)
    r = patch(ctx, bad)
    assert r.status_code == 422, (bad, r.text)
    after = pol(ctx)
    assert {k: after[k] for k in before if k != "updated_at"} == {k: before[k] for k in before if k != "updated_at"}


def test_patch_validates_the_resulting_combination(ctx):
    assert patch(ctx, {"daily_limit": "30000", "weekly_limit": "60000"}).status_code == 200
    assert patch(ctx, {"max_budget": "20000", "approval_threshold": "10000"}).status_code == 422       # would put both limits above the budget
    assert patch(ctx, {"weekly_limit": "20000"}).status_code == 422                                      # now below the stored daily limit
    assert patch(ctx, {"daily_limit": None, "weekly_limit": None}).status_code == 200                    # explicit null removes limits
    r = pol(ctx)
    assert r["daily_limit"] is None and r["weekly_limit"] is None


def test_create_policy_validates_limits_and_expiry(ctx):
    base = {"name": "p", "max_budget": "1000", "approval_threshold": "500"}
    for extra in ({"daily_limit": "2000"}, {"daily_limit": "900", "weekly_limit": "800"}, {"expires_at": "2001-01-01T00:00:00+00:00"},
                  {"expires_at": "2099-01-01T00:00:00"}, {"weekly_limit": "0"}):
        assert ctx.c.post("/api/policies", headers=ctx.h, json={**base, **extra}).status_code == 422, extra
    ok = ctx.c.post("/api/policies", headers=ctx.h, json={**base, "daily_limit": "300", "weekly_limit": "800", "expires_at": future()})
    assert ok.status_code == 201 and ok.json()["lifecycle"] == "active" and D(ok.json()["daily_limit"]) == D("300")


def test_other_users_cannot_change_my_limits_blocklist_or_expiry(ctx, client):
    other = make_user(client, "b@example.com")
    pid, code = pol(ctx)["id"], ctx.agents["laptop"]
    for body in ({"daily_limit": "1"}, {"blocked_merchants": ["x"]}, {"expires_at": future()}):
        assert client.patch(f"/api/policies/{pid}", headers=other, json=body).status_code == 404
    assert client.patch(f"/api/agents/{code}", headers=other, json={"daily_limit": "1"}).status_code == 404
    after = pol(ctx)
    assert after["daily_limit"] is None and after["blocked_merchants"] == [] and after["expires_at"] is None


# ------------------------------------------------------------------ API: policy expiry (scheduled activation is deferred)
def test_policy_expiry_lifecycle(ctx):
    r = patch(ctx, {"expires_at": future(1)})
    assert r.status_code == 200 and r.json()["lifecycle"] == "active"
    assert ctx.propose("laptop", "HP-WAVE").json()["decision"] == "APPROVED"
    with SessionLocal() as db:                                           # time passes: the policy's expiry is now behind us
        db.scalars(select(Policy)).first().expires_at = utcnow() - timedelta(seconds=1)
        db.commit()
    assert pol(ctx)["lifecycle"] == "expired"
    blocked = ctx.propose("laptop", "KB-MECH").json()
    assert blocked["decision"] == "BLOCKED" and "expired" in checks(blocked)["policy_valid"]["detail"]
    assert patch(ctx, {"is_active": True}).status_code == 422             # an expired policy cannot be re-activated as is
    assert patch(ctx, {"expires_at": future(7)}).status_code == 200      # a new future expiry revives it
    assert pol(ctx)["lifecycle"] == "active" and ctx.propose("laptop", "KB-MECH").json()["decision"] == "APPROVED"
    assert patch(ctx, {"expires_at": None}).json()["expires_at"] is None


def test_expiry_is_timezone_aware(ctx):
    plus_5h = timezone(timedelta(hours=5, minutes=30))
    soon = (datetime.now(plus_5h) + timedelta(hours=2)).isoformat()     # 2 h from now, written in +05:30
    r = patch(ctx, {"expires_at": soon})
    assert r.status_code == 200
    stored = datetime.fromisoformat(r.json()["expires_at"].replace("Z", "+00:00"))
    if stored.tzinfo is None:                                           # SQLite hands back naive UTC
        stored = stored.replace(tzinfo=timezone.utc)
    delta = stored - datetime.now(timezone.utc)
    assert timedelta(hours=1, minutes=55) < delta < timedelta(hours=2, minutes=5)


def test_policy_and_agent_changes_are_audited(ctx):
    patch(ctx, {"daily_limit": "30000", "blocked_merchants": ["Nope"], "approved_merchants": []})
    ctx.c.patch(f"/api/agents/{ctx.agents['laptop']}", headers=ctx.h, json={"daily_limit": "9000"})
    with SessionLocal() as db:
        rows = list(db.scalars(select(AuditLog).where(AuditLog.action.in_(["policy.modified", "agent.permissions_changed"])).order_by(AuditLog.timestamp)))
    pm = next(r for r in rows if r.action == "policy.modified")
    assert pm.details["blocked_merchants_replaced"] is True and pm.details["after"]["daily_limit"] == "30000"
    au = next(r for r in rows if r.action == "agent.permissions_changed")
    assert au.details["after"]["daily_limit"] in ("9000", "9000.00") and au.details["before"]["daily_limit"] is None
