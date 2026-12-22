"""Authentication, token revocation (logout) and authorization tests (Phase 1)."""
import re
import time

import jwt
import pytest
from sqlalchemy import select

from app.core import security
from app.core.config import get_settings
from app.database.session import SessionLocal
from app.models import AuditLog, User
from tests.conftest import make_user

# The ONLY endpoints that may be called without a token. Anything new must be added here deliberately.
PUBLIC = {("POST", "/api/auth/register"), ("POST", "/api/auth/login"), ("GET", "/api/health"), ("POST", "/api/payments/webhook")}


def _routes(client):
    """Every (METHOD, path) of the API, read from the OpenAPI schema (stable across FastAPI versions, unlike app.routes)."""
    return [(m.upper(), path) for path, ops in client.app.openapi()["paths"].items() if path.startswith("/api")
            for m in ops if m.upper() in {"GET", "POST", "PATCH", "PUT", "DELETE"}]


def _call(client, method, path, headers=None):
    url = re.sub(r"\{[^}]+\}", "x", path)
    return client.request(method, url, headers=headers or {}, json={} if method in ("POST", "PATCH", "PUT") else None)


def _token(claims=None, secret=None, alg="HS256", drop=()):
    base = {"sub": "someone", "exp": int(time.time()) + 600, "tv": 0}
    base.update(claims or {})
    for k in drop:
        base.pop(k, None)
    return jwt.encode(base, secret if secret is not None else get_settings().jwt_secret, algorithm=alg)


def _bearer(t):
    return {"Authorization": f"Bearer {t}"}


def _login(client, email="a@example.com", password="password123"):
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _audit(action):
    with SessionLocal() as db:
        return list(db.scalars(select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.timestamp)))


# ------------------------------------------------------------------ every route is protected
def test_every_route_requires_a_token_except_the_explicit_public_list(client):
    routes = _routes(client)
    assert len(routes) > 30  # sanity: the sweep really enumerated the API
    open_routes = {(m, p) for m, p in routes if _call(client, m, p).status_code != 401}
    assert open_routes == PUBLIC


def test_garbage_token_is_rejected_on_every_protected_route(client):
    for m, p in _routes(client):
        if (m, p) not in PUBLIC:
            assert _call(client, m, p, _bearer("not-a-jwt")).status_code == 401, (m, p)


@pytest.mark.parametrize("name", ["wrong_secret", "expired", "alg_none", "missing_sub", "missing_exp", "int_sub", "unknown_user", "bad_tv_type", "bool_tv"])
def test_invalid_tokens_are_401_never_500(client, name):
    make_user(client)
    with SessionLocal() as db:
        uid = db.scalars(select(User.id)).first()
    tokens = {
        "wrong_secret": _token({"sub": uid}, secret="x" * 32),
        "expired": _token({"sub": uid, "exp": int(time.time()) - 5}),
        "alg_none": jwt.encode({"sub": uid, "exp": int(time.time()) + 600, "tv": 0}, None, algorithm="none"),
        "missing_sub": _token({"sub": uid}, drop=("sub",)),
        "missing_exp": _token({"sub": uid}, drop=("exp",)),
        "int_sub": _token({"sub": 123}),
        "unknown_user": _token({"sub": "f" * 32}),
        "bad_tv_type": _token({"sub": uid, "tv": "0"}),
        "bool_tv": _token({"sub": uid, "tv": False}),
    }
    r = client.get("/api/auth/me", headers=_bearer(tokens[name]))
    assert r.status_code == 401, (name, r.text)


def test_non_bearer_scheme_is_rejected(client):
    assert client.get("/api/auth/me", headers={"Authorization": "Basic YTpi"}).status_code == 401
    assert client.get("/api/auth/me", headers={"Authorization": "Bearer"}).status_code in (401, 403)


# ------------------------------------------------------------------ registration / login basics
def test_register_validation_and_duplicates(client):
    assert client.post("/api/auth/register", json={"email": "x@example.com", "name": "X", "password": "short"}).status_code == 422
    assert client.post("/api/auth/register", json={"email": "not-an-email", "name": "X", "password": "password123"}).status_code == 422
    make_user(client, "dup@example.com")
    r = client.post("/api/auth/register", json={"email": "DUP@example.com", "name": "Y", "password": "password123"})
    assert r.status_code == 409  # e-mail is case-insensitive


def test_password_is_stored_hashed_and_token_carries_version(client):
    h = make_user(client)
    with SessionLocal() as db:
        u = db.scalars(select(User)).one()
        assert u.password_hash.startswith("$2") and "password123" not in u.password_hash and u.token_version == 0
    claims = jwt.decode(h["Authorization"].split()[1], get_settings().jwt_secret, algorithms=["HS256"])
    assert claims["tv"] == 0 and claims["sub"] == u.id and "exp" in claims


def test_login_success_and_wrong_password(client):
    make_user(client)
    assert client.get("/api/auth/me", headers=_bearer(_login(client))).json()["email"] == "a@example.com"
    assert client.post("/api/auth/login", json={"email": "a@example.com", "password": "wrong-password"}).status_code == 401


def test_login_is_rate_limited_when_enabled(client):
    s = get_settings()
    security.reset_rate_limits()
    s.rate_limit_enabled = True
    try:
        codes = [client.post("/api/auth/login", json={"email": "n@example.com", "password": "x"}).status_code for _ in range(12)]
    finally:
        s.rate_limit_enabled = False
        security.reset_rate_limits()
    assert codes[:10] == [401] * 10 and 429 in codes[10:]


# ------------------------------------------------------------------ logout / token revocation
def test_logout_revokes_the_token_server_side(client):
    h = make_user(client)
    assert client.get("/api/auth/me", headers=h).status_code == 200
    assert client.post("/api/auth/logout", headers=h).status_code == 200
    assert client.get("/api/auth/me", headers=h).status_code == 401           # the very same token no longer works
    assert client.get("/api/agents", headers=h).status_code == 401
    assert client.post("/api/auth/logout", headers=h).status_code == 401       # and cannot be used to log out again


def test_logout_revokes_all_sessions_but_a_new_login_works(client):
    h1 = make_user(client)
    h2 = _bearer(_login(client))                                              # a second device
    assert client.post("/api/auth/logout", headers=h1).status_code == 200
    assert client.get("/api/auth/me", headers=h2).status_code == 401
    h3 = _bearer(_login(client))
    assert client.get("/api/auth/me", headers=h3).status_code == 200
    with SessionLocal() as db:
        assert db.scalars(select(User)).one().token_version == 1


def test_logout_does_not_affect_other_users(client):
    ha, hb = make_user(client, "a@example.com"), make_user(client, "b@example.com")
    client.post("/api/auth/logout", headers=ha)
    assert client.get("/api/auth/me", headers=hb).status_code == 200


def test_logout_requires_authentication(client):
    assert client.post("/api/auth/logout").status_code == 401


def test_tokens_issued_before_token_version_existed_still_work_until_logout(client):
    h = make_user(client)
    with SessionLocal() as db:
        uid = db.scalars(select(User.id)).one()
    legacy = _bearer(_token({"sub": uid}, drop=("tv",)))                       # no `tv` claim, as issued before migration 0003
    assert client.get("/api/auth/me", headers=legacy).status_code == 200
    client.post("/api/auth/logout", headers=h)
    assert client.get("/api/auth/me", headers=legacy).status_code == 401


def test_logout_is_audited_without_secrets(client):
    h = make_user(client)
    client.post("/api/auth/logout", headers=h)
    rows = _audit("user.logout")
    assert len(rows) == 1 and rows[0].details == {} and rows[0].actor.startswith("user:")
    assert h["Authorization"].split()[1] not in str(rows[0].details)


# ------------------------------------------------------------------ failed logins: audit + no enumeration
def test_failed_login_is_audited_without_password_or_email(client):
    make_user(client)
    assert client.post("/api/auth/login", json={"email": "a@example.com", "password": "SuperSecret-wrong"}).status_code == 401
    assert client.post("/api/auth/login", json={"email": "ghost@example.com", "password": "SuperSecret-ghost"}).status_code == 401
    rows = _audit("auth.login_failed")
    assert len(rows) == 2
    blob = " ".join(f"{r.actor} {r.user_id} {r.details}" for r in rows).lower()
    for forbidden in ("supersecret", "a@example.com", "ghost@example.com", "ghost"):
        assert forbidden not in blob
    for r in rows:
        assert set(r.details) == {"reason", "email_ref"} and r.details["reason"] == "invalid_credentials" and len(r.details["email_ref"]) == 16
    known, unknown = rows
    assert known.user_id is not None and unknown.user_id is None
    assert known.details["email_ref"] != unknown.details["email_ref"]


def test_owner_sees_failed_logins_on_own_account_only(client):
    ha, hb = make_user(client, "a@example.com"), make_user(client, "b@example.com")
    client.post("/api/auth/login", json={"email": "a@example.com", "password": "nope-nope-nope"})
    client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "nope-nope-nope"})
    mine = client.get("/api/audit-logs?action=auth.login_failed", headers=ha).json()
    assert len(mine) == 1 and mine[0]["actor"] == "anonymous"
    assert client.get("/api/audit-logs?action=auth.login_failed", headers=hb).json() == []


def test_unknown_email_and_wrong_password_are_indistinguishable(client):
    make_user(client)
    a = client.post("/api/auth/login", json={"email": "a@example.com", "password": "wrong-password"})
    b = client.post("/api/auth/login", json={"email": "ghost@example.com", "password": "wrong-password"})
    assert (a.status_code, a.json()) == (b.status_code, b.json()) == (401, {"detail": "Invalid email or password."})


def test_unknown_email_costs_the_same_bcrypt_check_as_a_wrong_password(client, monkeypatch):
    """Deterministic stand-in for a timing measurement: one bcrypt verification in both cases."""
    make_user(client)
    calls = []
    real = security.bcrypt.checkpw
    monkeypatch.setattr(security.bcrypt, "checkpw", lambda pw, h: (calls.append(1), real(pw, h))[1])
    client.post("/api/auth/login", json={"email": "a@example.com", "password": "wrong-password"})
    known = len(calls)
    calls.clear()
    client.post("/api/auth/login", json={"email": "ghost@example.com", "password": "wrong-password"})
    assert known == 1 and len(calls) == 1


def _bcrypt_cost(h: str) -> int:
    assert len(h) == 60 and h.startswith("$2"), "not a valid bcrypt hash"
    return int(h.split("$")[2])


def test_dummy_hash_is_a_valid_precomputed_hash_with_the_same_cost_as_real_password_hashes():
    dummy = security._DUMMY_HASH
    assert _bcrypt_cost(dummy) == _bcrypt_cost(security.hash_password("whatever-password"))   # equal work factor
    assert security.bcrypt.checkpw(b"anything", dummy.encode()) is False                      # well-formed: verifies, never raises
    assert security.bcrypt.checkpw(b"x" * 72, dummy.encode()) is False


def test_first_unknown_email_login_does_no_hash_generation(client, monkeypatch):
    """The first request after startup must cost one verification, exactly like every later one (no lazy hashpw on first use)."""
    make_user(client)
    def forbidden(*a, **kw):
        raise AssertionError("bcrypt hash generation during login")
    checks = []
    real = security.bcrypt.checkpw
    monkeypatch.setattr(security.bcrypt, "hashpw", forbidden)
    monkeypatch.setattr(security.bcrypt, "checkpw", lambda pw, h: (checks.append(_bcrypt_cost(h.decode())), real(pw, h))[1])
    r = client.post("/api/auth/login", json={"email": "ghost@example.com", "password": "wrong-password"})   # the very first unknown-email login
    assert r.status_code == 401 and len(checks) == 1
    known = client.post("/api/auth/login", json={"email": "a@example.com", "password": "wrong-password"})
    assert known.status_code == 401 and len(checks) == 2 and checks[0] == checks[1]               # same cost for the real account


def test_fresh_process_first_dummy_verification_generates_no_hash():
    """Real first-use check in a brand-new interpreter (no warm-up from earlier tests)."""
    import os
    import subprocess
    import sys
    code = (
        "import bcrypt\n"
        "calls = {'hashpw': 0, 'checkpw': 0}\n"
        "rh, rc = bcrypt.hashpw, bcrypt.checkpw\n"
        "bcrypt.hashpw = lambda *a, **k: (calls.__setitem__('hashpw', calls['hashpw'] + 1), rh(*a, **k))[1]\n"
        "bcrypt.checkpw = lambda *a, **k: (calls.__setitem__('checkpw', calls['checkpw'] + 1), rc(*a, **k))[1]\n"
        "from app.core import security\n"
        "security.dummy_verify('first-ever-attempt')\n"
        "print(calls)\n"
    )
    env = {**os.environ, "JWT_SECRET": "test-secret-test-secret-1234", "DATABASE_URL": "sqlite:///:memory:"}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=60, cwd=os.path.dirname(os.path.dirname(__file__)))
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines()[-1] == "{'hashpw': 0, 'checkpw': 1}"


# ------------------------------------------------------------------ authorization: users cannot touch each other's data
def test_other_users_cannot_read_or_change_my_resources(client, ctx, fake_pp):
    p = ctx.propose("laptop", "LT-AERO14").json()                              # pending approval
    other = make_user(client, "b@example.com")
    agent_code = ctx.agents["laptop"]
    with SessionLocal() as db:
        from app.models import Agent
        agent_pk = db.scalars(select(Agent.id).where(Agent.agent_code == agent_code)).one()
    policy_id = client.get("/api/policies", headers=ctx.h).json()[0]["id"]

    for ident in (agent_code, agent_pk):
        assert client.get(f"/api/agents/{ident}", headers=other).status_code == 404
        assert client.get(f"/api/agents/{ident}/trust", headers=other).status_code == 404
        assert client.patch(f"/api/agents/{ident}", headers=other, json={"status": "revoked"}).status_code == 404
    assert client.get(f"/api/policies/{policy_id}", headers=other).status_code == 404
    assert client.patch(f"/api/policies/{policy_id}", headers=other, json={"max_budget": "1.00"}).status_code == 404
    assert client.get(f"/api/evaluations/{p['id']}", headers=other).status_code == 404
    assert client.post("/api/evaluations", headers=other, json={"proposal_id": p["id"]}).status_code == 404
    assert client.post(f"/api/proposals/{p['id']}/amend", headers=other, json={"amount": "1.00"}).status_code == 404
    assert client.post(f"/api/proposals/{p['id']}/cancel", headers=other).status_code == 404
    assert client.post("/api/payments/capture", headers=other, json={"paypal_order_id": "ORDER0001"}).status_code == 404

    # nothing leaked into the other user's lists, and nothing of mine changed
    for path in ("/api/agents", "/api/policies", "/api/proposals", "/api/transactions", "/api/approvals/pending"):
        assert client.get(path, headers=other).json() == [], path
    assert client.get("/api/merchants", headers=other).json() == {"approved_merchants": []}
    assert [a["action"] for a in client.get("/api/audit-logs", headers=other).json()] == ["user.registered"]  # only their own sign-up
    mine = client.get(f"/api/proposals/{p['id']}", headers=ctx.h).json()
    assert mine["state"] == "PENDING_APPROVAL"
    assert client.get(f"/api/agents/{agent_code}", headers=ctx.h).json()["status"] == "active"


def test_revoked_session_cannot_decide_an_approval(client, ctx, fake_pp):
    p = ctx.propose("laptop", "LT-AERO14").json()
    ap = client.get("/api/approvals/pending", headers=ctx.h).json()[0]
    client.post("/api/auth/logout", headers=ctx.h)
    r = client.post(f"/api/approvals/{ap['id']}/decision", headers=ctx.h, json={"decision": "approve"})
    assert r.status_code == 401
    fresh = _bearer(_login(client))
    assert client.get(f"/api/proposals/{p['id']}", headers=fresh).json()["state"] == "PENDING_APPROVAL"
