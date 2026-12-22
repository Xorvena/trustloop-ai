"""Gemini failure containment (Phase 1): unexpected SDK exceptions and malformed responses must never crash a core workflow,
leak secrets, or be presented as Gemini output. MOCKED client: this is not a live-integration test."""
import json
from types import SimpleNamespace

import pytest

from app.agents import gemini
from app.agents.shopping import Explanation
from app.core.config import get_settings

FAKE_KEY = "AIzaSyFAKEFAKEFAKEFAKEFAKEFAKE1234567"


@pytest.fixture
def gem(monkeypatch):
    s = get_settings()
    old = (s.gemini_api_key, s.gemini_model, s.gemini_fallback_model)
    s.gemini_api_key, s.gemini_model, s.gemini_fallback_model = FAKE_KEY, "gemini-3.8-flash", "gemini-3.5-flash-lite"
    monkeypatch.setattr(gemini, "_sleep", lambda secs: None)

    def install(generate_content):
        monkeypatch.setattr(gemini, "_client", lambda: SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))
    yield install
    s.gemini_api_key, s.gemini_model, s.gemini_fallback_model = old


def raises(exc):
    def f(**kw):
        raise exc
    return f


def returns(value):
    return lambda **kw: value


class ExplodingText:
    @property
    def text(self):
        raise RuntimeError(f"cannot read candidate (key={FAKE_KEY})")


UNEXPECTED_EXCEPTIONS = {
    "runtime": RuntimeError(f"sdk blew up key={FAKE_KEY}"), "key": KeyError("candidates"), "attr": AttributeError("'NoneType' has no attribute 'x'"),
    "type": TypeError("unsupported operand"), "os": OSError("socket closed"), "value": ValueError("bad value"),
    "zero": ZeroDivisionError("division by zero"), "unicode": UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
}
MALFORMED_RESPONSES = {
    "none": None, "no_text_attr": SimpleNamespace(), "text_property_raises": ExplodingText(), "text_is_none": SimpleNamespace(text=None),
    "text_is_number": SimpleNamespace(text=123), "empty": SimpleNamespace(text=""), "json_null": SimpleNamespace(text="null"),
    "json_list": SimpleNamespace(text="[]"), "truncated": SimpleNamespace(text='{"summary": "abc'), "prose": SimpleNamespace(text="Sure! Here is your answer."),
    "wrong_type": SimpleNamespace(text=json.dumps({"summary": ["not", "a", "string"]})), "missing_field": SimpleNamespace(text="{}"),
    "markdown_fenced": SimpleNamespace(text='```json\n{"summary": "x"}\n```'),
}


# ---------------------------------------------------------------- wrapper level
@pytest.mark.parametrize("name", UNEXPECTED_EXCEPTIONS)
def test_unexpected_sdk_exceptions_become_geminiunavailable(gem, name):
    gem(raises(UNEXPECTED_EXCEPTIONS[name]))
    with pytest.raises(gemini.GeminiUnavailable) as ei:
        gemini.generate_structured("sys", "hello", Explanation)
    assert FAKE_KEY not in str(ei.value) and ei.value.code


@pytest.mark.parametrize("name", MALFORMED_RESPONSES)
def test_malformed_responses_become_geminibadoutput(gem, name):
    gem(returns(MALFORMED_RESPONSES[name]))
    with pytest.raises(gemini.GeminiBadOutput) as ei:
        gemini.generate_structured("sys", "hello", Explanation)
    assert FAKE_KEY not in str(ei.value)


@pytest.mark.parametrize("exc", [ImportError("No module named 'google'"), ValueError("Missing key inputs"), RuntimeError(f"client init failed {FAKE_KEY}")])
def test_client_construction_failure_is_contained(gem, monkeypatch, exc):
    def broken():
        raise exc
    monkeypatch.setattr(gemini, "_client", broken)
    with pytest.raises(gemini.GeminiUnavailable) as ei:
        gemini.generate_structured("sys", "hello", Explanation)
    assert FAKE_KEY not in str(ei.value) and ei.value.code == "unknown_error"


def test_a_bad_primary_response_falls_back_to_the_second_model(gem):
    calls = []

    def handler(**kw):
        calls.append(kw["model"])
        return SimpleNamespace(text=None) if len(calls) == 1 else SimpleNamespace(text=json.dumps({"summary": "fine"}))
    gem(handler)
    assert gemini.generate_structured("sys", "hi", Explanation).summary == "fine"
    assert calls == ["gemini-3.8-flash", "gemini-3.5-flash-lite"] and gemini.used_model() == ("gemini-3.5-flash-lite", True)


# ---------------------------------------------------------------- core workflows keep working (end to end)
BROKEN = {**{f"exc_{k}": raises(v) for k, v in UNEXPECTED_EXCEPTIONS.items()}, **{f"resp_{k}": returns(v) for k, v in MALFORMED_RESPONSES.items()}}


@pytest.mark.parametrize("name", ["exc_runtime", "exc_key", "resp_none", "resp_text_property_raises", "resp_prose", "resp_truncated"])
def test_search_degrades_to_labelled_non_gemini_results(ctx, gem, name):
    gem(BROKEN[name])
    r = ctx.c.post("/api/products/search", headers=ctx.h, json={"query": "laptop under 50000"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["summary_source"] == "template" and body["intent_source"] == "heuristic"
    assert body["summary_fallback_reason"] and body["intent_fallback_reason"]
    assert FAKE_KEY not in r.text and "Traceback" not in r.text


@pytest.mark.parametrize("name", ["exc_runtime", "exc_attr", "resp_none", "resp_text_is_number", "resp_json_null", "resp_prose"])
def test_policy_parse_falls_back_to_labelled_heuristic(ctx, gem, name):
    gem(BROKEN[name])
    r = ctx.c.post("/api/policies/parse", headers=ctx.h, json={"text": "Never spend above 75000. Ask me above 25000."})
    assert r.status_code == 200, r.text
    assert r.json()["draft"]["source"] == "heuristic_fallback" and r.json()["fallback_reason"] and FAKE_KEY not in r.text


@pytest.mark.parametrize("name", ["exc_runtime", "exc_type", "resp_none", "resp_text_property_raises", "resp_truncated", "resp_markdown_fenced"])
def test_proposals_and_approvals_work_when_gemini_misbehaves(ctx, gem, name):
    baseline = ctx.propose("laptop", "LT-LITE13").json()                      # Gemini not configured: deterministic baseline
    assert ctx.c.post(f"/api/proposals/{baseline['id']}/cancel", headers=ctx.h).status_code == 200
    gem(BROKEN[name])
    r = ctx.propose("laptop", "LT-LITE13")
    assert r.status_code == 201, r.text
    p = r.json()
    assert p["decision"] == baseline["decision"] and p["risk"]["ai_used"] is False and p["risk"]["ai_signals"] == []
    assert p["risk"]["score"] == baseline["risk"]["score"]                    # a broken Gemini changes nothing deterministic
    if p["state"] == "PENDING_APPROVAL":
        assert ctx.approve(p["id"]).status_code == 200                        # revalidation at approval time also survives it


def test_unexpected_exception_escaping_generate_structured_cannot_break_proposals(ctx, gem, monkeypatch):
    gem(returns(None))
    monkeypatch.setattr(gemini, "generate_structured", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("not even wrapped")))
    r = ctx.propose("laptop", "LT-LITE13")
    assert r.status_code == 201 and r.json()["risk"]["ai_used"] is False


def test_valid_gemini_risk_output_is_still_used_and_labelled(ctx, gem):
    gem(returns(SimpleNamespace(text=json.dumps({"signals": [{"signal": "pressure wording", "severity": "medium", "explanation": "urgent tone"}]}))))
    p = ctx.propose("laptop", "LT-LITE13").json()
    assert p["risk"]["ai_used"] is True and [s["source"] for s in p["risk"]["ai_signals"]] == ["gemini_advisory"]
