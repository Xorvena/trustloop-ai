"""Review finding: capture must not move an existing reservation INTO a rolling daily/weekly window while another request decides.

A reservation that is older than the window (created long ago, kept alive by an amendment's fresh approval) used to be anchored to the
proposal's creation time and so was NOT counted in the 24 h / 7 day totals; capture then re-anchored it to "now" and made it count. A
proposal created or amended concurrently could therefore be admitted against totals that excluded it, and the two together exceeded the
limit. Fix under test: a purchase counts toward the windows for as long as it HOLDS budget (reserved), and from capture time afterwards,
so the reserved -> captured transition never increases any window total and needs no lock (and no lock is held across PayPal).

The race tests need PostgreSQL (row locks and real interleaving); they are skipped on SQLite. PayPal is the in-memory FakePayPal."""
import threading
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.database.session import engine
from app.models import PurchaseProposal, utcnow
from app.services import budget as budgets
from tests.conftest import make_user, reprice

D = Decimal
ON_POSTGRES = engine.dialect.name == "postgresql"
needs_pg = pytest.mark.skipif(not ON_POSTGRES, reason="interleaving test: requires PostgreSQL row-level locking (set TEST_DATABASE_URL)")

A_PRICE, B_PRICE, AMENDED = D("31990"), D("6490"), "7000"
LIMIT = "38479.99"          # A + B = 38,480.00 does not fit; B alone (6,490) does
AMEND_LIMIT = "38500"       # A + C(6,490) = 38,480 fits (so A can be captured), A + C amended to 7,000 = 38,990 does not; 7,000 alone does
WINDOWS = {"daily_limit": timedelta(hours=25), "weekly_limit": timedelta(days=8)}   # age that puts A's creation time OUTSIDE the window


def checks(p):
    return {c["rule"]: c for c in p["decision_explanation"]["checks"]}


def set_limit(ctx, window, value=LIMIT):
    pid = ctx.c.get("/api/policies", headers=ctx.h).json()[0]["id"]
    r = ctx.c.patch(f"/api/policies/{pid}", headers=ctx.h, json={window: value})
    assert r.status_code == 200, r.text


def old_reservation(ctx, window):
    """A: authorized, PayPal order created (so reserved and capturable), but created long ago (e.g. its approval was renewed by an amend)."""
    a = ctx.propose("laptop", "LT-LITE13").json()
    assert ctx.approve(a["id"]).status_code == 200
    o = ctx.c.post("/api/payments/create-order", headers=ctx.h, json={"proposal_id": a["id"]})
    assert o.status_code == 200, o.text
    from app.database.session import SessionLocal
    with SessionLocal() as db:
        db.get(PurchaseProposal, a["id"]).created_at = utcnow() - WINDOWS[window]
        db.commit()
    return a, o.json()["paypal_order_id"]


def budget(ctx):
    return ctx.c.get("/api/budget", headers=ctx.h).json()


# ------------------------------------------------------------------ semantics (run on SQLite and PostgreSQL)
@pytest.mark.parametrize("window", WINDOWS)
def test_a_reservation_older_than_the_window_still_counts_while_it_holds_budget(ctx, fake_pp, window):
    old_reservation(ctx, window)
    key = window.split("_")[0]
    set_limit(ctx, window)
    assert D(budget(ctx)["limits"][key]["used"]) == A_PRICE                      # counted although it was created 25 h / 8 days ago
    b = ctx.propose("laptop", "KB-MECH").json()
    assert b["decision"] == "BLOCKED" and checks(b)[window]["passed"] is False   # so it takes room from a new proposal


@pytest.mark.parametrize("window", WINDOWS)
def test_capture_does_not_change_any_window_total(ctx, fake_pp, window):
    a, order_id = old_reservation(ctx, window)
    set_limit(ctx, window)
    key = window.split("_")[0]
    before = budget(ctx)
    assert ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": order_id}).status_code == 200
    after = budget(ctx)
    assert before["limits"][key]["used"] == after["limits"][key]["used"] == "31990.00"        # reserved -> captured: same total, not double
    assert (D(before["reserved"]), D(before["spent"])) == (A_PRICE, 0) and (D(after["reserved"]), D(after["spent"])) == (0, A_PRICE)
    assert D(after["committed"]) == A_PRICE


@pytest.mark.parametrize("window", WINDOWS)
def test_released_old_reservations_do_not_count(ctx, fake_pp, window):
    a, _ = old_reservation(ctx, window)
    set_limit(ctx, window)
    assert ctx.c.post(f"/api/proposals/{a['id']}/cancel", headers=ctx.h).status_code == 200
    assert D(budget(ctx)["limits"][window.split("_")[0]]["used"]) == 0
    assert ctx.propose("laptop", "KB-MECH").json()["decision"] != "BLOCKED"


def test_a_captured_purchase_is_placed_in_the_window_by_its_capture_time_only(ctx, fake_pp):
    """Proposal created 25 h ago but captured just now: counts today (capture time); aging the capture moves it out."""
    from app.database.session import SessionLocal
    from app.models import Transaction
    a, order_id = old_reservation(ctx, "daily_limit")
    set_limit(ctx, "daily_limit")
    ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": order_id})
    assert D(budget(ctx)["limits"]["daily"]["used"]) == A_PRICE
    with SessionLocal() as db:
        for t in db.scalars(select(Transaction).where(Transaction.proposal_id == a["id"])):
            t.created_at = utcnow() - timedelta(hours=25)
        db.commit()
    assert D(budget(ctx)["limits"]["daily"]["used"]) == 0


# ------------------------------------------------------------------ the race itself (PostgreSQL)
def race(ctx, monkeypatch, a_id, order_id, decide):
    """Request B takes its budget snapshot, then PAUSES until thread C has captured A and committed; then B finishes with that snapshot.
    This is the exact interleaving of the finding. Capture takes no budget lock, so it is not blocked by B holding the per-user lock.
    (Requests run in worker threads, so B is recognised by its snapshot being for a proposal other than A, not by thread name.)"""
    snap_taken, capture_done = threading.Event(), threading.Event()
    real = budgets.spend_snapshot
    state = {"b_waited": None, "capture": None, "b": None}

    def spy(*args, **kw):
        out = real(*args, **kw)
        if kw.get("exclude_proposal_id") != a_id and state["b_waited"] is None:     # B's snapshot (capture's revalidation is for A)
            snap_taken.set()
            state["b_waited"] = capture_done.wait(timeout=30)
        return out
    monkeypatch.setattr(budgets, "spend_snapshot", spy)

    def run_b():
        state["b"] = decide()

    def run_c():
        assert snap_taken.wait(timeout=30), "B never reached its snapshot"
        state["capture"] = ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": order_id})
        capture_done.set()
    tb, tc = threading.Thread(target=run_b, name="B"), threading.Thread(target=run_c, name="C")
    tb.start(); tc.start(); tb.join(timeout=90); tc.join(timeout=90)
    assert state["b_waited"] is True, "capture did not complete while B held its lock/snapshot (it must not need B's lock)"
    assert state["capture"].status_code == 200, state["capture"].text
    return state["b"]


@needs_pg
@pytest.mark.parametrize("window", WINDOWS)
def test_capture_vs_concurrent_proposal_creation_cannot_exceed_the_window(ctx, fake_pp, monkeypatch, window):
    a, order_id = old_reservation(ctx, window)
    set_limit(ctx, window)
    b = race(ctx, monkeypatch, a["id"], order_id, lambda: ctx.propose("laptop", "KB-MECH"))
    assert b.status_code == 201
    assert b.json()["decision"] == "BLOCKED" and checks(b.json())[window]["passed"] is False
    key = window.split("_")[0]
    view = budget(ctx)["limits"][key]
    assert D(view["used"]) == A_PRICE and D(view["used"]) <= D(LIMIT)            # never above the limit, whichever step ran first
    assert ctx.c.get(f"/api/proposals/{a['id']}", headers=ctx.h).json()["state"] == "CAPTURED"


@needs_pg
@pytest.mark.parametrize("window", WINDOWS)
def test_capture_vs_concurrent_amendment_cannot_exceed_the_window(ctx, fake_pp, monkeypatch, window):
    c = ctx.propose("laptop", "KB-MECH").json()                                 # small authorized purchase that will be amended upward
    assert c["state"] == "AUTHORIZED"
    a, order_id = old_reservation(ctx, window)
    set_limit(ctx, window, AMEND_LIMIT)
    reprice("KB-MECH", AMENDED)
    r = race(ctx, monkeypatch, a["id"], order_id, lambda: ctx.c.post(f"/api/proposals/{c['id']}/amend", headers=ctx.h))
    assert r.status_code == 200
    assert r.json()["state"] == "BLOCKED"                                       # 31,990 (A) + 7,000 > 38,500
    key = window.split("_")[0]
    assert D(budget(ctx)["limits"][key]["used"]) <= D(AMEND_LIMIT)


@needs_pg
@pytest.mark.parametrize("window", WINDOWS)
def test_without_a_race_the_same_inputs_give_the_same_answer(ctx, fake_pp, window):
    """Control: capture first, then create. Must match what the interleaved run produced (order of the two requests cannot matter)."""
    a, order_id = old_reservation(ctx, window)
    set_limit(ctx, window)
    assert ctx.c.post("/api/payments/capture", headers=ctx.h, json={"paypal_order_id": order_id}).status_code == 200
    b = ctx.propose("laptop", "KB-MECH").json()
    assert b["decision"] == "BLOCKED" and checks(b)[window]["passed"] is False
