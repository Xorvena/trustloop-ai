"""Provenance of stored risk scores. Phase 1 stored scores that could include Gemini advisory points; Phase 2 scores are rule-based only.
A pre-Phase-2 ("legacy") assessment must never be labelled deterministic, and must never be silently rewritten."""
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.database.session import SessionLocal
from app.models import AuditLog, RiskAssessment
from app.risk import provenance
from app.schemas.schemas import RiskOut
from tests.conftest import reprice
from tests.test_budget_governance import pay

PHASE1_AI = [{"code": "pressure wording", "severity": "high", "detail": "Urgent wording in the request", "points": 8, "source": "gemini_advisory"},
             {"code": "odd rationale", "severity": "medium", "detail": "Rationale does not match the item", "points": 5, "source": "gemini_advisory"}]
PHASE1_SIGNALS = [{"code": "large_purchase", "severity": "medium", "detail": "Large purchase", "points": 15, "source": "rule"}]


def make_phase1_style(pid, *, score=28, level="medium", ai=None, basis=None):
    """Rewrite one stored assessment into what Phase 1 wrote: score = rule points (15) + capped AI points (13), no provenance marker."""
    with SessionLocal() as db:
        r = db.scalars(select(RiskAssessment).where(RiskAssessment.proposal_id == pid)).one()
        r.score, r.level, r.signals, r.ai_signals, r.ai_used = score, level, PHASE1_SIGNALS, PHASE1_AI if ai is None else ai, True
        r.score_basis = basis
        db.commit()


def stored(pid):
    with SessionLocal() as db:
        r = db.scalars(select(RiskAssessment).where(RiskAssessment.proposal_id == pid)).one()
        return {"score": r.score, "level": r.level, "signals": r.signals, "ai_signals": r.ai_signals, "ai_used": r.ai_used, "score_basis": r.score_basis}


def risk_objects(ctx, pid):
    """Every place the API returns a stored risk assessment for this proposal."""
    c, h = ctx.c, ctx.h
    tx = c.get(f"/api/transactions/{pid}", headers=h).json()
    return {
        "GET /proposals/{id}": c.get(f"/api/proposals/{pid}", headers=h).json(),
        "GET /proposals (list)": next(p for p in c.get("/api/proposals", headers=h).json() if p["id"] == pid),
        "GET /transactions/{id}": tx["proposal"],
        "GET /evaluations/{id}": {"risk": c.get(f"/api/evaluations/{pid}", headers=h).json()["risk"], "governance": None},
    }


# ------------------------------------------------------------------ new assessments are explicitly deterministic
def test_new_assessments_are_explicitly_marked_deterministic(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    assert stored(p["id"])["score_basis"] == "deterministic"
    assert p["risk"]["score_basis"] == "deterministic" and (p["risk"]["advisory_points_on_file"], p["risk"]["advisory_points_max_included"]) == (0, 0)
    g = p["governance"]
    assert g["risk"]["source"] == "deterministic" and g["risk"]["score_basis"] == "deterministic" and g["risk"]["note"] is None
    assert g["decided_by"] == "deterministic_policy_engine"
    for name, obj in risk_objects(ctx, p["id"]).items():
        assert obj["risk"]["score_basis"] == "deterministic", name


def test_what_if_evaluation_is_fresh_deterministic_and_not_stored(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    make_phase1_style(p["id"])
    before = stored(p["id"])
    r = ctx.c.post("/api/evaluations", headers=ctx.h, json={"proposal_id": p["id"]}).json()
    assert r["persisted"] is False and r["risk"]["score_basis"] == "deterministic" and (r["risk"]["advisory_points_on_file"], r["risk"]["advisory_points_max_included"]) == (0, 0)
    assert stored(p["id"]) == before                                  # the what-if never touched the historical row


# ------------------------------------------------------------------ a Phase 1-style assessment is legacy everywhere
def test_phase1_assessment_with_gemini_points_is_reported_as_legacy_on_every_surface(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    make_phase1_style(p["id"], score=28)
    for name, obj in risk_objects(ctx, p["id"]).items():
        risk = obj["risk"]
        assert (risk["score"], risk["level"]) == (28, "medium"), name                  # the stored number is shown unchanged
        assert risk["score_basis"] == "legacy", name
        assert (risk["advisory_points_on_file"], risk["advisory_points_max_included"]) == (13, 13), name   # 8 + 5 raw points; under the cap of 15
        assert "deterministic" not in json.dumps({k: v for k, v in risk.items() if k not in ("ai_signals", "signals")}).lower().replace("legacy", ""), name
    g = ctx.c.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()["governance"]
    assert g["risk"]["source"] == "legacy_unverified" and g["risk"]["score_basis"] == "legacy" and (g["risk"]["advisory_points_on_file"], g["risk"]["advisory_points_max_included"]) == (13, 13)
    assert g["risk"]["score"] == 28 and "predates Phase 2" not in (g["risk"]["note"] or "") and "Recorded before Phase 2" in g["risk"]["note"]
    assert g["decided_by"] == "policy_engine_with_legacy_risk_score"
    assert "predates Phase 2" in g["advisory"]["note"] and "never change the score" not in g["advisory"]["note"]
    ap = ctx.c.get("/api/approvals/pending", headers=ctx.h).json()[0]
    assert ap["risk"]["score_basis"] == "legacy" and ap["governance"]["risk"]["source"] == "legacy_unverified"
    tx = ctx.c.get(f"/api/transactions/{p['id']}", headers=ctx.h).json()["proposal"]["governance"]
    assert tx["risk"]["source"] == "legacy_unverified"


def test_legacy_assessment_without_ai_points_is_still_legacy_not_deterministic(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    make_phase1_style(p["id"], score=15, level="low", ai=[])           # nothing on file says the AI added points, but nothing proves it either
    g = ctx.c.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()
    assert g["risk"]["score_basis"] == "legacy" and (g["risk"]["advisory_points_on_file"], g["risk"]["advisory_points_max_included"]) == (0, 0)
    assert g["governance"]["risk"]["source"] == "legacy_unverified" and g["governance"]["decided_by"] == "policy_engine_with_legacy_risk_score"


@pytest.mark.parametrize("basis", [None, "", "Deterministic", "DETERMINISTIC", "det", "yes", "legacy", "1"])
def test_only_the_exact_value_deterministic_counts(ctx, basis):
    p = ctx.propose("laptop", "LT-LITE13").json()
    make_phase1_style(p["id"], basis=basis)
    assert ctx.c.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()["risk"]["score_basis"] == "legacy"


def test_unit_helpers_and_schema_handle_odd_stored_data():
    row = SimpleNamespace(score_basis=None, ai_signals=[{"points": 8}, {"points": True}, {"points": -3}, {"points": "5"}, "junk", None, {"x": 1}, {"points": 2}])
    assert provenance.basis_of(row) == "legacy" and (provenance.advisory_points_on_file(row), provenance.advisory_points_max_included(row)) == (10, 10)
    assert provenance.basis_of(None) == "legacy" and (provenance.advisory_points_on_file(None), provenance.advisory_points_max_included(None)) == (0, 0)
    assert provenance.basis_of(SimpleNamespace(score_basis="deterministic", ai_signals=[{"points": 9}])) == "deterministic"
    det = SimpleNamespace(score_basis="deterministic", ai_signals=[{"points": 9}])
    assert (provenance.advisory_points_on_file(det), provenance.advisory_points_max_included(det)) == (0, 0)
    out = RiskOut.model_validate(SimpleNamespace(score=9, level="low", signals=[], ai_signals=[{"points": 4}], ai_used=True, score_basis=None))
    assert (out.score_basis, out.advisory_points_on_file, out.advisory_points_max_included) == ("legacy", 4, 4)


# ------------------------------------------------------------------ history is never silently rewritten
def test_normal_use_of_a_legacy_proposal_never_rewrites_its_assessment_or_decision(ctx, fake_pp):
    p = ctx.propose("laptop", "LT-LITE13").json()
    make_phase1_style(p["id"], score=28)
    before = stored(p["id"])
    decision_before = ctx.c.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()["decision"]
    risk_objects(ctx, p["id"])                                                                      # every read
    ctx.c.post("/api/evaluations", headers=ctx.h, json={"proposal_id": p["id"]})                    # what-if
    ctx.c.get("/api/budget", headers=ctx.h); ctx.c.get("/api/approvals/pending", headers=ctx.h); ctx.c.get("/api/analytics/overview", headers=ctx.h)
    assert pay(ctx, p).status_code == 200                                                            # approval + revalidation + order + capture
    assert stored(p["id"]) == before
    assert ctx.c.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()["decision"] == decision_before


def test_amending_recomputes_explicitly_and_audits_what_it_replaced(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    make_phase1_style(p["id"], score=28)
    reprice("LT-LITE13", "30000")
    r = ctx.c.post(f"/api/proposals/{p['id']}/amend", headers=ctx.h)
    assert r.status_code == 200
    assert stored(p["id"])["score_basis"] == "deterministic" and r.json()["risk"]["score_basis"] == "deterministic"
    with SessionLocal() as db:
        ev = db.scalars(select(AuditLog).where(AuditLog.proposal_id == p["id"], AuditLog.action == "proposal.amended")).one()
    assert ev.details["risk_before"] == {"score": 28, "level": "medium", "score_basis": "legacy", "advisory_points_on_file": 13, "advisory_points_max_included": 13}


def test_dashboard_risk_alerts_carry_the_basis(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    make_phase1_style(p["id"], score=82, level="high")
    alerts = ctx.c.get("/api/analytics/overview", headers=ctx.h).json()["risk_alerts"]
    assert [a["score_basis"] for a in alerts if a["proposal_id"] == p["id"]] == ["legacy"]


# ------------------------------------------------------------------ review finding: never report more AI points than Phase 1 could have added
def remarks(*points):
    return [{"code": f"r{i}", "severity": "high", "detail": f"remark {i}", "points": p, "source": "gemini_advisory"} for i, p in enumerate(points)]


@pytest.mark.parametrize("pts,raw,most", [([], 0, 0), ([5], 5, 5), ([8, 5], 13, 13), ([8, 7], 15, 15), ([8, 8], 16, 15), ([8, 8, 8], 24, 15), ([8, 8, 8, 8, 8], 40, 15)])
def test_max_included_is_capped_at_the_phase1_limit_but_raw_points_are_reported_as_stored(pts, raw, most):
    row = SimpleNamespace(score_basis=None, ai_signals=remarks(*pts))
    assert provenance.LEGACY_AI_CAP == 15
    assert (provenance.advisory_points_on_file(row), provenance.advisory_points_max_included(row)) == (raw, most)
    out = RiskOut.model_validate(SimpleNamespace(score=30, level="medium", signals=[], ai_signals=remarks(*pts), ai_used=True, score_basis=None))
    assert (out.advisory_points_on_file, out.advisory_points_max_included) == (raw, most)
    assert out.advisory_points_max_included <= 15 and out.advisory_points_max_included <= out.advisory_points_on_file


def test_deterministic_assessments_report_zero_even_if_remarks_carry_points():
    row = SimpleNamespace(score_basis="deterministic", ai_signals=remarks(8, 8, 8))
    assert (provenance.advisory_points_on_file(row), provenance.advisory_points_max_included(row)) == (0, 0)
    out = RiskOut.model_validate(SimpleNamespace(score=0, level="low", signals=[], ai_signals=remarks(8, 8, 8), ai_used=True, score_basis="deterministic"))
    assert (out.advisory_points_on_file, out.advisory_points_max_included) == (0, 0)


def test_legacy_assessment_with_more_than_15_raw_points_is_reported_honestly_on_every_surface(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    make_phase1_style(p["id"], score=30, ai=remarks(8, 8, 8))              # 24 raw points on file; Phase 1 could have added at most 15
    for name, obj in risk_objects(ctx, p["id"]).items():
        risk = obj["risk"]
        assert (risk["score"], risk["score_basis"]) == (30, "legacy"), name
        assert risk["advisory_points_on_file"] == 24 and risk["advisory_points_max_included"] == 15, name
        assert "advisory_points_included" not in risk, name                  # the ambiguous field no longer exists
    g = ctx.c.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()["governance"]["risk"]
    assert (g["advisory_points_on_file"], g["advisory_points_max_included"]) == (24, 15)
    assert "24 raw point(s)" in g["note"] and "at most 15" in g["note"]
    assert stored(p["id"])["score"] == 30                                    # nothing was recalculated or capped in storage


def test_amend_audit_records_both_numbers_for_a_legacy_assessment_with_more_than_15_raw_points(ctx):
    p = ctx.propose("laptop", "LT-LITE13").json()
    make_phase1_style(p["id"], score=30, ai=remarks(8, 8, 8))
    reprice("LT-LITE13", "30000")
    assert ctx.c.post(f"/api/proposals/{p['id']}/amend", headers=ctx.h).status_code == 200
    with SessionLocal() as db:
        ev = db.scalars(select(AuditLog).where(AuditLog.proposal_id == p["id"], AuditLog.action == "proposal.amended")).one()
    assert ev.details["risk_before"] == {"score": 30, "level": "medium", "score_basis": "legacy", "advisory_points_on_file": 24, "advisory_points_max_included": 15}
