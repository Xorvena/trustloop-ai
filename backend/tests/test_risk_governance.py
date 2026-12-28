"""Milestone 1: the deterministic risk engine is the ONLY authority for numeric authorization decisions.

Gemini is MOCKED here (patched `generate_structured`): these are not live-integration tests."""
from decimal import Decimal

import pytest

from app.agents import gemini
from app.policies import engine
from app.risk import engine as risk
from app.services.proposals import AIRisk, AIRiskSignal


def high(n=3):
    return AIRisk(signals=[AIRiskSignal(signal=f"suspicious {i}", severity="high", explanation="looks off") for i in range(n)])


@pytest.fixture
def fake_gemini(monkeypatch):
    """Configure a scripted Gemini. `behaviour` is an AIRisk, an Exception, or a callable; the call counter is exposed."""
    state = {"calls": 0, "behaviour": AIRisk(signals=[])}
    monkeypatch.setattr(gemini, "is_configured", lambda: True)

    def fake(system, user, schema):
        state["calls"] += 1
        b = state["behaviour"]
        if isinstance(b, Exception):
            raise b
        return b() if callable(b) else b
    monkeypatch.setattr(gemini, "generate_structured", fake)
    return state


def strict_policy(ctx, review=15, block=20, **extra):
    """Policy whose thresholds a single deterministic 'large_purchase' signal (15 points) lands exactly on."""
    body = {"name": "tight risk", "max_budget": "75000", "approval_threshold": "25000", "risk_review_threshold": review, "risk_block_threshold": block, **extra}
    r = ctx.c.post("/api/policies", headers=ctx.h, json=body)
    assert r.status_code == 201, r.text


def checks(p):
    return {c["rule"]: c for c in p["decision_explanation"]["checks"]}


# ---------------------------------------------------------------- unit level: the score never contains Gemini points
def test_assess_score_ignores_ai_signals():
    inp = risk.RiskInputs(amount=Decimal(90000), agent_max_transaction=Decimal(100000), approval_threshold=Decimal(25000), merchant_approved=False,
                          duplicate_exists=False, agent_active=True, category_permitted=True, recent_attempts_same_product=2,
                          recent_attempts_agent=6, frequency_limit=5)
    base = risk.assess(inp, None)
    for ai in ([], [{"signal": "x", "severity": "high", "explanation": "y"}] * 5, [{"signal": "x", "severity": "medium"}], ["garbage", 5, None]):
        r = risk.assess(inp, ai)
        assert (r.score, r.level, r.signals) == (base.score, base.level, base.signals)
        assert all(s["points"] == 0 and s["source"] == "gemini_advisory" for s in r.ai_signals)
    assert base.score == 75


def test_documented_finding_75_stays_review_and_never_becomes_blocked():
    """The Phase 1 finding: deterministic 75 + two 'high' Gemini signals used to be 90 => BLOCKED. Now Gemini cannot move it."""
    inp = risk.RiskInputs(amount=Decimal(90000), agent_max_transaction=Decimal(100000), approval_threshold=Decimal(25000), merchant_approved=False,
                          duplicate_exists=False, agent_active=True, category_permitted=True, recent_attempts_same_product=2,
                          recent_attempts_agent=6, frequency_limit=5)
    agent = engine.AgentFacts(True, True, "active", Decimal(100000), "INR", ("electronics",))
    pol = engine.PolicyFacts(True, "INR", Decimal(500000), Decimal(25000), True, True)
    prop = engine.ProposalFacts(Decimal(90000), "INR", "M", "electronics", "p")
    decisions = set()
    for ai in (None, [], [{"signal": "a", "severity": "high"}, {"signal": "b", "severity": "high"}]):
        rr = risk.assess(inp, ai)
        decisions.add((rr.score, engine.evaluate(agent, pol, prop, engine.ContextFacts(Decimal(0), frozenset(), False, rr.score)).decision))
    assert decisions == {(75, "REVIEW")}


@pytest.mark.parametrize("score,decision", [(0, "REQUIRES_APPROVAL"), (59, "REQUIRES_APPROVAL"), (60, "REVIEW"), (89, "REVIEW"), (90, "BLOCKED"), (100, "BLOCKED")])
def test_deterministic_threshold_boundaries(score, decision):
    agent = engine.AgentFacts(True, True, "active", Decimal(100000), "INR", ("electronics",))
    pol = engine.PolicyFacts(True, "INR", Decimal(500000), Decimal(25000), False, True)
    prop = engine.ProposalFacts(Decimal(30000), "INR", "M", "electronics", "p")   # above threshold => needs approval at minimum
    assert engine.evaluate(agent, pol, prop, engine.ContextFacts(Decimal(0), frozenset(), False, score)).decision == decision


# ---------------------------------------------------------------- end to end: changing Gemini output cannot change the decision
SCENARIOS = {
    "gemini_off": None,
    "no_remarks": AIRisk(signals=[]),
    "three_high_remarks": high(3),
    "one_medium_remark": AIRisk(signals=[AIRiskSignal(signal="odd wording", severity="medium", explanation="hmm")]),
    "gemini_unavailable": gemini.GeminiUnavailable("down", "network_error"),
    "gemini_bad_output": gemini.GeminiBadOutput("garbage"),
    "unexpected_exception": RuntimeError("boom"),
}


@pytest.mark.parametrize("name", SCENARIOS)
def test_gemini_output_cannot_change_decision_or_score(ctx, fake_gemini, name):
    strict_policy(ctx)                       # review at 15, block at 20: the old +15 would have turned REVIEW into BLOCKED
    fake_gemini["behaviour"] = SCENARIOS[name] if SCENARIOS[name] is not None else AIRisk(signals=[])
    if SCENARIOS[name] is None:
        fake_gemini["calls"] = 0
    p = ctx.propose("laptop", "LT-AERO14").json()   # 62,990 >= 80% of the agent's 75,000 max => large_purchase (15 points)
    assert [s["code"] for s in p["risk"]["signals"]] == ["large_purchase"]
    assert p["risk"]["score"] == 15
    assert p["decision"] == "REVIEW" and p["state"] == "PENDING_APPROVAL"
    assert checks(p)["risk_review"]["passed"] is False and checks(p)["risk_block"]["passed"] is True
    assert p["governance"]["risk"]["score"] == 15 and p["governance"]["risk"]["source"] == "deterministic"


def test_gemini_cannot_unblock_or_auto_approve(ctx, fake_gemini):
    fake_gemini["behaviour"] = AIRisk(signals=[])               # Gemini saying "all clear" changes nothing
    blocked = ctx.propose("laptop", "LT-TITAN16").json()         # 82,990 > agent max: a hard deterministic BLOCK
    assert blocked["decision"] == "BLOCKED" and blocked["state"] == "BLOCKED"
    needs_human = ctx.propose("laptop", "LT-LITE13").json()      # above the approval threshold: a human must approve
    assert needs_human["decision"] == "REQUIRES_APPROVAL" and needs_human["state"] == "PENDING_APPROVAL"


def test_advisory_remarks_are_preserved_and_clearly_labelled(ctx, fake_gemini):
    fake_gemini["behaviour"] = high(2)
    p = ctx.propose("laptop", "HP-WAVE").json()
    assert p["decision"] == "APPROVED" and p["risk"]["score"] == 0 and p["risk"]["ai_used"] is True
    assert [s["source"] for s in p["risk"]["ai_signals"]] == ["gemini_advisory"] * 2 and all(s["points"] == 0 for s in p["risk"]["ai_signals"])
    adv = p["governance"]["advisory"]
    assert adv["source"] == "gemini_advisory" and adv["used"] is True and len(adv["signals"]) == 2 and "never change" in adv["note"]
    assert p["governance"]["decided_by"] == "deterministic_policy_engine"
    stored = ctx.c.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()
    assert len(stored["governance"]["advisory"]["signals"]) == 2           # persisted, not just returned once


# ---------------------------------------------------------------- revalidation is deterministic and never calls Gemini
def test_revalidation_never_queries_gemini_and_is_stable(ctx, fake_gemini, fake_pp):
    strict_policy(ctx, review=60, block=90)
    fake_gemini["behaviour"] = high(3)
    p = ctx.propose("laptop", "LT-LITE13").json()
    assert fake_gemini["calls"] == 1                              # once, at creation, for display
    fake_gemini["behaviour"] = RuntimeError("Gemini exploded after the proposal was created")
    assert ctx.approve(p["id"]).status_code == 200               # approval-time revalidation
    order = ctx.c.post("/api/payments/create-order", headers=ctx.h, json={"proposal_id": p["id"]})   # payment-time revalidation
    assert order.status_code == 200, order.text
    cap = ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": order.json()["paypal_order_id"]})
    assert cap.status_code == 200, cap.text
    assert fake_gemini["calls"] == 1                              # approval, order creation and capture made NO Gemini call


def test_repeated_revalidation_gives_identical_results(ctx, fake_gemini):
    from app.database.session import SessionLocal
    from app.models import PurchaseProposal
    from app.services import proposals as svc
    p = ctx.propose("laptop", "LT-LITE13").json()
    calls_before = fake_gemini["calls"]
    with SessionLocal() as db:
        prop = db.get(PurchaseProposal, p["id"])
        runs = [svc.revalidation_failures(db, prop) for _ in range(3)]
        fake_gemini["behaviour"] = high(3)
        runs.append(svc.revalidation_failures(db, prop))
    assert runs[0] == runs[1] == runs[2] == runs[3] == []
    assert fake_gemini["calls"] == calls_before


def test_stored_score_matches_what_the_engine_used(ctx, fake_gemini):
    fake_gemini["behaviour"] = high(3)
    p = ctx.propose("laptop", "LT-AERO14").json()
    rule = checks(p)["risk_block"]["detail"]
    assert f"Risk score {p['risk']['score']} " in rule          # the explanation quotes the same deterministic number the UI shows
