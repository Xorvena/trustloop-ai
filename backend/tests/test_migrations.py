"""Alembic checks on throw-away SQLite files; the 0006 round trip also runs on PostgreSQL when TEST_DATABASE_URL is set."""
import os
import re
import sqlite3
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest
import sqlalchemy as sa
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
    assert s.get_heads() == ["0006"]
    chain = [r.revision for r in s.walk_revisions()][::-1]
    assert chain == ["0001", "0002", "0003", "0004", "0005", "0006"]
    assert {r.revision: r.down_revision for r in s.walk_revisions()} == {"0001": None, "0002": "0001", "0003": "0002", "0004": "0003", "0005": "0004", "0006": "0005"}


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
    assert "0006" in alembic(url, "current")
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
    assert "0006" in alembic(url, "current")
    with sqlite3.connect(path) as c:
        assert c.execute("select score, level, score_basis from risk_assessments").fetchone() == (61, "high", None)
        assert c.execute("select name, daily_limit from policies").fetchone() == ("saved at 0004", 1234.5)


# ------------------------------------------------------------------ 0006 on SQLite and PostgreSQL
NEW_TABLES = {"refunds", "reconciliation_issues", "notification_outbox"}


@contextmanager
def disposable_database(server_url, name: str | None = None):
    """A new PostgreSQL database next to `server_url`, dropped afterwards. Only a database THIS call created is ever dropped:
    there is no DROP before CREATE, and if CREATE fails (for example the name exists) nothing is dropped."""
    name = name or f"tl_migtest_{uuid.uuid4().hex}"
    if not re.fullmatch(r"[a-z0-9_]{1,63}", name) or name == server_url.database:
        raise RuntimeError(f"refusing to use {name!r} as a disposable database")
    admin = sa.create_engine(server_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as c:
            c.exec_driver_sql(f'CREATE DATABASE "{name}"')
        try:
            yield server_url.set(database=name)
        finally:
            with admin.connect() as c:
                c.exec_driver_sql(f'DROP DATABASE "{name}" WITH (FORCE)')
    finally:
        admin.dispose()


def _postgres_url():
    from app.database.session import engine
    if engine.dialect.name != "postgresql":
        pytest.skip("set TEST_DATABASE_URL to run the PostgreSQL migration test")
    return engine.url


@pytest.fixture(params=["sqlite", "postgresql"])
def any_db(request, tmp_path):
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path / 'm6.db'}"
        return
    with disposable_database(_postgres_url()) as url:
        yield url.render_as_string(hide_password=False)


class _RecordingEngine:
    """Stands in for the admin engine so the safety rules are also checked without PostgreSQL."""
    def __init__(self, fail_on: str = ""):
        self.sql, self.fail_on = [], fail_on

    def connect(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def exec_driver_sql(self, sql):
        self.sql.append(sql)
        if self.fail_on and sql.startswith(self.fail_on):
            raise RuntimeError("database exists")

    def dispose(self):
        pass


CONFIGURED = sa.engine.make_url("postgresql://u@localhost/trustloop_test")


def recording(monkeypatch, **kw):
    engine = _RecordingEngine(**kw)
    monkeypatch.setattr(sa, "create_engine", lambda *a, **k: engine)
    return engine


def test_disposable_database_names_are_unique_and_dropped_even_after_a_failure(monkeypatch):
    engine, names = recording(monkeypatch), []
    for _ in range(2):
        with pytest.raises(ZeroDivisionError):
            with disposable_database(CONFIGURED) as url:
                names.append(url.database)
                1 / 0
    assert len(set(names)) == 2 and CONFIGURED.database not in names
    assert engine.sql == [s for n in names for s in (f'CREATE DATABASE "{n}"', f'DROP DATABASE "{n}" WITH (FORCE)')]


def test_nothing_is_dropped_unless_this_run_created_it(monkeypatch):
    engine = recording(monkeypatch, fail_on="CREATE")
    with pytest.raises(RuntimeError, match="database exists"):
        with disposable_database(CONFIGURED, "someone_elses_database"):
            pytest.fail("must not run")
    assert engine.sql == ['CREATE DATABASE "someone_elses_database"']
    engine.sql.clear()
    for name in (CONFIGURED.database, 'x"; DROP DATABASE y; --'):
        with pytest.raises(RuntimeError, match="refusing"):
            with disposable_database(CONFIGURED, name):
                pytest.fail("must not run")
    assert engine.sql == []


def test_postgresql_never_drops_a_database_that_already_exists():
    url = _postgres_url()

    def exists(name):
        admin = sa.create_engine(url)
        try:
            with admin.connect() as c:
                return c.execute(sa.text("SELECT count(*) FROM pg_database WHERE datname = :n"), {"n": name}).scalar() == 1
        finally:
            admin.dispose()
    with disposable_database(url) as bystander:                       # plays the part of somebody else's database
        with pytest.raises(sa.exc.ProgrammingError):
            with disposable_database(url, bystander.database):
                pytest.fail("must not run")
        assert exists(bystander.database)
    with pytest.raises(ZeroDivisionError):
        with disposable_database(url) as mine:
            1 / 0
    assert not exists(mine.database) and not exists(bystander.database) and exists(url.database)


def test_0006_keeps_existing_payments_and_round_trips(any_db):
    alembic(any_db, "upgrade", "0005")
    db = sa.create_engine(any_db)

    def rows(sql):
        with db.connect() as c:
            return c.exec_driver_sql(sql).fetchall()
    old = sa.MetaData()
    old.reflect(db)
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with db.begin() as c:
        if db.dialect.name == "postgresql":
            c.exec_driver_sql("SET LOCAL session_replication_role = replica")  # seed one row without building its parents
        order = old.tables["payment_orders"]
        c.execute(order.insert().values(id="o1", proposal_id="p1", user_id="u1", paypal_order_id="O1", charge_amount=1,
                                        charge_currency="USD", status="UNKNOWN", created_at=now))
        c.execute(old.tables["webhook_events"].insert().values(id="E1", event_type="X", received_at=now))
    db.dispose()

    alembic(any_db, "upgrade", "head")
    assert NEW_TABLES <= set(sa.inspect(db).get_table_names())
    assert rows("SELECT status, check_attempts, next_check_at, refund_watch_until FROM payment_orders") == [("UNKNOWN", 0, None, None)]
    assert rows("SELECT outcome FROM webhook_events") == [(None,)]
    assert "No new upgrade operations detected" in alembic(any_db, "check")
    db.dispose()

    alembic(any_db, "downgrade", "0005")
    inspector = sa.inspect(db)
    assert not NEW_TABLES & set(inspector.get_table_names())
    assert "next_check_at" not in {c["name"] for c in inspector.get_columns("payment_orders")}
    assert {tuple(u["column_names"]) for u in inspector.get_unique_constraints("payment_orders")} >= {("paypal_order_id",)}
    assert rows("SELECT paypal_order_id FROM payment_orders") == [("O1",)]
    db.dispose()
    alembic(any_db, "upgrade", "head")
    db.dispose()
