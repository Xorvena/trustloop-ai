"""Alembic checks that run on a throw-away SQLite file (PostgreSQL migration runs are recorded in docs/migrations.md)."""
import os
import sqlite3
import subprocess
import sys

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND = os.path.dirname(os.path.dirname(__file__))


def script():
    cfg = Config(os.path.join(BACKEND, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(BACKEND, "migrations"))
    return ScriptDirectory.from_config(cfg)


@pytest.fixture
def db_url(tmp_path):
    return f"sqlite:///{tmp_path / 'migrate.db'}", str(tmp_path / "migrate.db")


def alembic(url, *args):
    env = {**os.environ, "DATABASE_URL": url, "JWT_SECRET": "test-secret-test-secret-1234"}
    r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=BACKEND, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout + r.stderr


def columns(path, table):
    with sqlite3.connect(path) as c:
        return {r[1]: r for r in c.execute(f"PRAGMA table_info({table})")}


def test_single_head_and_unbroken_chain():
    s = script()
    assert s.get_heads() == ["0005"]
    chain = [r.revision for r in s.walk_revisions()][::-1]
    assert chain == ["0001", "0002", "0003", "0004", "0005"]
    assert {r.revision: r.down_revision for r in s.walk_revisions()} == {"0001": None, "0002": "0001", "0003": "0002", "0004": "0003", "0005": "0004"}


def test_upgrade_downgrade_reupgrade(db_url):
    url, path = db_url
    alembic(url, "upgrade", "head")
    assert {"daily_limit", "weekly_limit", "expires_at"} <= set(columns(path, "policies"))
    assert {"daily_limit", "weekly_limit"} <= set(columns(path, "agents"))
    assert "score_basis" in columns(path, "risk_assessments")
    assert "blocked_merchants" in {r[0] for r in sqlite3.connect(path).execute("select name from sqlite_master where type='table'")}
    alembic(url, "downgrade", "0003")
    assert not ({"daily_limit", "weekly_limit", "expires_at"} & set(columns(path, "policies")))
    assert "score_basis" not in columns(path, "risk_assessments")
    assert "token_version" in columns(path, "users")                          # revision 0003 untouched by downgrading 0004
    alembic(url, "upgrade", "head")
    assert "expires_at" in columns(path, "policies")
    assert "0005" in alembic(url, "current")
    alembic(url, "downgrade", "0004")                                         # 0005 alone: only score_basis goes away
    assert "score_basis" not in columns(path, "risk_assessments") and "expires_at" in columns(path, "policies")
    alembic(url, "upgrade", "head")


def insert_row(path, table, **overrides):
    """Insert one row satisfying every NOT NULL column (generic, so the test does not depend on unrelated columns)."""
    cols = columns(path, table)
    values = {}
    for name, (_, _, typ, notnull, default, pk) in cols.items():
        if name in overrides:
            values[name] = overrides[name]
        elif notnull and default is None:
            t = typ.upper()
            values[name] = ("x" + name[:8] if "CHAR" in t else "[]" if "JSON" in t else "2026-01-01 00:00:00" if "DATE" in t
                            else 1 if any(k in t for k in ("INT", "BOOL", "NUMERIC", "DECIMAL")) else "x")
    with sqlite3.connect(path) as c:
        c.execute(f"insert into {table} ({','.join(values)}) values ({','.join('?' * len(values))})", list(values.values()))
    return values


def test_existing_rows_survive_0004_and_get_null_limits(db_url):
    url, path = db_url
    alembic(url, "upgrade", "0003")
    insert_row(path, "users", id="u" * 32, email="old@example.com")
    insert_row(path, "agents", id="a" * 32, user_id="u" * 32, agent_code="AG-OLD")
    insert_row(path, "policies", id="p" * 32, user_id="u" * 32, name="legacy policy")
    alembic(url, "upgrade", "head")
    with sqlite3.connect(path) as c:
        assert c.execute("select daily_limit, weekly_limit from agents where id=?", ("a" * 32,)).fetchone() == (None, None)
        assert c.execute("select daily_limit, weekly_limit, expires_at, name from policies where id=?", ("p" * 32,)).fetchone() == (None, None, None, "legacy policy")
        assert c.execute("select count(*) from blocked_merchants").fetchone() == (0,)
    alembic(url, "downgrade", "0003")
    with sqlite3.connect(path) as c:                                          # data of earlier revisions is intact after a downgrade
        assert c.execute("select name from policies where id=?", ("p" * 32,)).fetchone() == ("legacy policy",)
        assert c.execute("select email from users").fetchone() == ("old@example.com",)


def test_models_and_migrations_agree(db_url):
    url, _ = db_url
    alembic(url, "upgrade", "head")
    assert "No new upgrade operations detected" in alembic(url, "check")


def test_existing_risk_assessments_keep_their_scores_and_get_no_provenance_label(db_url):
    """Phase 1 assessments (which may include Gemini points) are not backfilled, relabelled or recalculated by the migration."""
    url, path = db_url
    alembic(url, "upgrade", "0003")
    insert_row(path, "risk_assessments", id="r" * 32, proposal_id="q" * 32, score=38, level="medium")
    with sqlite3.connect(path) as c:
        c.execute("update risk_assessments set ai_signals=?, ai_used=1 where id=?", ('[{"code":"x","points":8,"source":"gemini_advisory"}]', "r" * 32))
    alembic(url, "upgrade", "head")
    with sqlite3.connect(path) as c:
        assert c.execute("select score, level, score_basis, ai_used from risk_assessments").fetchone() == (38, "medium", None, 1)
        assert "gemini_advisory" in c.execute("select ai_signals from risk_assessments").fetchone()[0]
    alembic(url, "downgrade", "0003")
    with sqlite3.connect(path) as c:
        assert c.execute("select score, level from risk_assessments").fetchone() == (38, "medium")


def test_database_already_at_0004_gets_score_basis_by_a_plain_upgrade(db_url):
    """Someone who ran 0004 from an earlier delivery of this phase must not need a manual step: 0005 is a separate revision."""
    url, path = db_url
    alembic(url, "upgrade", "0004")
    assert "score_basis" not in columns(path, "risk_assessments") and "daily_limit" in columns(path, "policies")
    insert_row(path, "users", id="u" * 32, email="mid@example.com")
    insert_row(path, "policies", id="p" * 32, user_id="u" * 32, name="saved at 0004")
    insert_row(path, "risk_assessments", id="r" * 32, proposal_id="q" * 32, score=61, level="high")
    with sqlite3.connect(path) as c:
        c.execute("update policies set daily_limit=1234.50 where id=?", ("p" * 32,))
    alembic(url, "upgrade", "head")
    assert "0005" in alembic(url, "current")
    with sqlite3.connect(path) as c:
        assert c.execute("select score, level, score_basis from risk_assessments").fetchone() == (61, "high", None)
        assert c.execute("select name, daily_limit from policies").fetchone() == ("saved at 0004", 1234.5)
