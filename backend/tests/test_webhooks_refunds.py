"""Phase 3 / M2+M3: webhooks, refunds, scheduling, issues and alerts. PayPal is always the in-memory fake; no network."""
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app.core.config import Settings, get_settings
from app.database.session import SessionLocal
from app.models import (NotificationOutbox, PaymentOrder, ReconciliationIssue, Refund, Transaction, WebhookEvent, as_utc,
                        utcnow)
from app.notifications import mailer, outbox
from app.payments import issues, paypal, refunds, schedule, sweeper
from tests.conftest import make_user
from tests.test_budget_governance import run_threads
from tests.test_payment_integrity import capture, pay_setup, raising, reconcile, snap

TOTAL = "385.42"  # LT-LITE13 in the settlement currency


def paid(ctx):
    pid, oid = pay_setup(ctx)
    assert capture(ctx, oid).status_code == 200
    return pid, oid


def public(refund):
    return {k: v for k, v in refund.items() if k != "_capture"}


def hook(ctx, etype, resource, eid="E1"):
    return ctx.c.post("/api/payments/webhook", json={"id": eid, "event_type": etype, "resource": resource})


def refunded(ctx, fake, oid, rid="REF1", eid="E1", etype="PAYMENT.CAPTURE.REFUNDED", **kw):
    return hook(ctx, etype, public(fake.add_refund(oid, rid, **kw)), eid)


def rows(model, **where):
    with SessionLocal() as db:
        return list(db.scalars(select(model).filter_by(**where)))


def status():
    return rows(Transaction)[0].payment_status


def recorded():
    return sorted((r.paypal_refund_id, f"{r.amount:.2f}", r.status) for r in rows(Refund))


def open_kinds():
    return sorted(i.kind for i in rows(ReconciliationIssue, status="OPEN"))


def make_due():
    with SessionLocal() as db:
        for model in (PaymentOrder, Refund, ReconciliationIssue, NotificationOutbox):
            for row in db.scalars(select(model)):
                row.next_check_at = None
        db.commit()


def sweep():
    make_due()
    return sweeper.sweep_once()


def order_row():
    return rows(PaymentOrder)[0]


def set_order(**values):
    with SessionLocal() as db:
        po = db.scalars(select(PaymentOrder)).one()
        for k, v in values.items():
            setattr(po, k, v)
        db.commit()


# ---------------------------------------------------------------- refunds
def test_partial_then_full_refund_keeps_amount_and_budget(ctx, fake_pp):
    pid, oid = paid(ctx)
    before = ctx.c.get("/api/budget", headers=ctx.h).json()
    assert refunded(ctx, fake_pp, oid, "REF1", "E1", value="10.00").status_code == 200
    assert status() == "PARTIALLY_REFUNDED"
    refunded(ctx, fake_pp, oid, "REF2", "E2", value="20.50")
    assert status() == "PARTIALLY_REFUNDED" and recorded() == [("REF1", "10.00", "COMPLETED"), ("REF2", "20.50", "COMPLETED")]
    refunded(ctx, fake_pp, oid, "REF3", "E3", value="354.92")
    assert status() == "REFUNDED" and str(rows(Transaction)[0].charge_amount) == TOTAL
    after = ctx.c.get("/api/budget", headers=ctx.h).json()
    assert (after["spent"], after["committed"]) == (before["spent"], before["committed"])
    detail = ctx.c.get(f"/api/transactions/{pid}", headers=ctx.h).json()
    assert [(r["id"], r["amount"], r["currency"], r["status"]) for r in detail["refunds"]][0] == ("REF1", "10.00", "USD", "COMPLETED")
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1) and open_kinds() == []


def test_duplicate_events_and_repeat_reports_never_double_count(ctx, fake_pp):
    _, oid = paid(ctx)
    assert refunded(ctx, fake_pp, oid, value="10.00").json()["status"] == "processed"
    assert refunded(ctx, fake_pp, oid, value="10.00").json()["status"] == "duplicate_ignored"
    refunded(ctx, fake_pp, oid, eid="E2", value="10.00")
    reconcile(ctx, oid), sweep()
    assert recorded() == [("REF1", "10.00", "COMPLETED")] and status() == "PARTIALLY_REFUNDED"


def test_concurrent_deliveries_record_once(ctx, fake_pp):
    _, oid = paid(ctx)
    res = public(fake_pp.add_refund(oid, value="10.00"))
    rs = run_threads(6, lambda i: hook(ctx, "PAYMENT.CAPTURE.REFUNDED", res, "SAME" if i < 3 else f"E{i}"))
    assert all(r.status_code == 200 for r in rs), [r.text for r in rs]
    assert recorded() == [("REF1", "10.00", "COMPLETED")] and len(rows(WebhookEvent, id="SAME")) == 1


def test_concurrent_refunds_cannot_exceed_the_capture(ctx, fake_pp):
    _, oid = paid(ctx)
    res = [public(fake_pp.add_refund(oid, f"REF{i}", value="200.00")) for i in range(3)]
    run_threads(3, lambda i: hook(ctx, "PAYMENT.CAPTURE.REFUNDED", res[i], f"E{i}"))
    assert sorted(r.status for r in rows(Refund)) == ["COMPLETED", "MISMATCH", "MISMATCH"]
    assert status() == "PARTIALLY_REFUNDED" and "refund_mismatch" in open_kinds()


@pytest.mark.parametrize("kw", [{"currency": "EUR", "value": "10.00"}, {"value": "385.43"}], ids=["currency", "too-much"])
def test_verified_mismatch_is_stored_and_changes_nothing(ctx, fake_pp, kw):
    _, oid = paid(ctx)
    refunded(ctx, fake_pp, oid, **kw)
    assert [r.status for r in rows(Refund)] == ["MISMATCH"] and status() == "COMPLETED"
    assert "refund_mismatch" in open_kinds()


@pytest.mark.parametrize("final", ["FAILED", "CANCELLED"])
def test_failed_or_cancelled_refund_is_not_a_refund(ctx, fake_pp, final):
    _, oid = paid(ctx)
    refunded(ctx, fake_pp, oid, value="10.00", status=final, etype="PAYMENT.REFUND.FAILED")
    assert recorded() == [("REF1", "10.00", final)] and status() == "COMPLETED"


@pytest.mark.parametrize("final,expected", [("COMPLETED", "PARTIALLY_REFUNDED"), ("FAILED", "COMPLETED")])
def test_pending_refund_is_polled_until_final(ctx, fake_pp, final, expected):
    _, oid = paid(ctx)
    refunded(ctx, fake_pp, oid, value="10.00", status="PENDING", etype="PAYMENT.REFUND.PENDING")
    assert status() == "COMPLETED"
    fake_pp.refunds["REF1"]["status"] = final
    sweep()
    assert recorded() == [("REF1", "10.00", final)] and status() == expected


def test_stale_and_contradicting_answers_cannot_overwrite_a_final_refund(ctx, fake_pp):
    _, oid = paid(ctx)
    refunded(ctx, fake_pp, oid, value="10.00")
    for eid, late in (("E2", "PENDING"), ("E3", "FAILED")):
        fake_pp.refunds["REF1"]["status"] = late
        hook(ctx, "PAYMENT.CAPTURE.REFUNDED", public(fake_pp.refunds["REF1"]), eid)
        assert recorded() == [("REF1", "10.00", "COMPLETED")] and status() == "PARTIALLY_REFUNDED"
    assert "refund_conflict" in open_kinds()


def test_refund_that_arrives_before_the_capture_is_recorded(ctx, fake_pp):
    pid, oid = pay_setup(ctx)
    fake_pp.capture_order(oid, "x")
    assert refunded(ctx, fake_pp, oid, value="10.00").status_code == 200
    assert snap(pid) == ("CAPTURED", "COMPLETED", 1) and recorded() == [("REF1", "10.00", "COMPLETED")]
    hook(ctx, "PAYMENT.CAPTURE.COMPLETED", {"id": f"CAP{oid}", "supplementary_data": {"related_ids": {"order_id": oid}}}, "LATE")
    assert status() == "PARTIALLY_REFUNDED"


def test_refund_is_never_attached_by_the_payload_alone(ctx, fake_pp):
    _, oid = paid(ctx)
    forged = {"id": "NOPE", "status": "COMPLETED", "amount": {"value": "10.00", "currency_code": "USD"},
              "links": [{"rel": "up", "href": f"https://x/v2/payments/captures/CAP{oid}"}]}
    assert hook(ctx, "PAYMENT.CAPTURE.REFUNDED", forged).json()["status"] == "review"
    assert rows(Refund) == [] and status() == "COMPLETED" and open_kinds() == ["refund_not_found"]


BAD = {"currency": lambda r: r["amount"].update(currency_code="usd"), "zero": lambda r: r["amount"].update(value="0.00"),
       "negative": lambda r: r["amount"].update(value="-1.00"), "precision": lambda r: r["amount"].update(value="1.005"),
       "number": lambda r: r["amount"].update(value=10), "no-amount": lambda r: r.pop("amount"),
       "status": lambda r: r.update(status="SOMETHING"), "no-link": lambda r: r.pop("links"), "other-id": lambda r: r.update(id="X")}


@pytest.mark.parametrize("kind", BAD)
def test_malformed_refund_is_parked_then_stops_retrying(ctx, fake_pp, kind):
    _, oid = paid(ctx)
    res = public(fake_pp.add_refund(oid, value="10.00"))
    BAD[kind](fake_pp.refunds["REF1"])
    r = hook(ctx, "PAYMENT.CAPTURE.REFUNDED", res)
    assert r.status_code == 200 and r.json()["status"] == "review" and rows(Refund) == [] and status() == "COMPLETED"
    for _ in range(5):
        sweep()
    issue = rows(ReconciliationIssue, kind="refund_invalid", resource_id="REF1")[0]
    assert (issue.status, issue.auto_retry, issue.check_attempts) == ("OPEN", False, 3)
    assert rows(WebhookEvent, id="E1")[0].outcome == "review" and order_row().refund_watch_closed_at is None


def test_one_bad_refund_does_not_block_the_others(ctx, fake_pp):
    _, oid = paid(ctx)
    fake_pp.add_refund(oid, "BAD", value="10.00")["amount"]["value"] = "nope"
    fake_pp.add_refund(oid, "GOOD", value="10.00")
    assert reconcile(ctx, oid).json()["refund_check"] == "needs_review"
    assert recorded() == [("GOOD", "10.00", "COMPLETED")]


def test_event_without_a_refund_id_is_kept_for_review(ctx, fake_pp):
    pid, oid = paid(ctx)
    fake_pp.add_refund(oid, value="10.00")
    res = {"links": [{"rel": "up", "href": f"https://x/v2/payments/captures/CAP{oid}"}]}
    assert hook(ctx, "PAYMENT.CAPTURE.REFUNDED", res).json()["status"] == "review"
    assert recorded() == [("REF1", "10.00", "COMPLETED")]                 # found through the order lookup
    assert ctx.c.get(f"/api/transactions/{pid}", headers=ctx.h).json()["verification_needed"][0]["kind"] == "refund_invalid"


def test_unmatched_refund_is_stored_with_an_issue(ctx, fake_pp, monkeypatch):
    paid(ctx)
    monkeypatch.setattr(fake_pp, "get_capture", lambda cid: {"id": cid, "status": "COMPLETED"})
    res = {"id": "REFX", "status": "COMPLETED", "amount": {"value": "1.00", "currency_code": "USD"},
           "links": [{"rel": "up", "href": "https://x/v2/payments/captures/SOMEONE-ELSE"}]}
    fake_pp.refunds["REFX"] = {**res, "_capture": "SOMEONE-ELSE"}
    assert hook(ctx, "PAYMENT.CAPTURE.REFUNDED", res).json()["status"] == "review"
    assert rows(Refund) == [] and open_kinds() == ["refund_unmatched"]


def test_temporary_lookup_failure_redelivers_and_is_recovered_without_redelivery(ctx, fake_pp, monkeypatch):
    _, oid = paid(ctx)
    real = fake_pp.get_refund
    monkeypatch.setattr(fake_pp, "get_refund", raising(paypal.PayPalError(503, {})))
    assert refunded(ctx, fake_pp, oid, value="10.00").status_code == 503
    assert rows(WebhookEvent, id="E1") == [] and open_kinds() == ["refund_lookup_failed"]
    monkeypatch.setattr(fake_pp, "get_refund", real)
    sweep()                                          # PayPal never redelivers: the issue's own schedule recovers it
    assert recorded() == [("REF1", "10.00", "COMPLETED")] and open_kinds() == []


# ---------------------------------------------------------------- verification
def test_invalid_signature_mutates_nothing(ctx, fake_pp):
    _, oid = paid(ctx)
    fake_pp.webhook_ok = False
    assert refunded(ctx, fake_pp, oid).status_code == 400
    assert rows(Refund) == [] and rows(WebhookEvent) == [] and rows(ReconciliationIssue) == [] and status() == "COMPLETED"


def test_verification_outage_is_retryable(ctx, fake_pp, monkeypatch):
    _, oid = paid(ctx)
    monkeypatch.setattr(fake_pp, "verify_webhook", raising(paypal.VerificationUnavailable("HTTP 500")))
    r = refunded(ctx, fake_pp, oid)
    assert r.status_code == 503 and r.json()["error"] == "verification_unavailable" and rows(WebhookEvent) == []


@pytest.mark.parametrize("code,body,expected", [(200, {"verification_status": "FAILURE"}, False), (400, {}, False),
                                                (401, {}, None), (500, {}, None), (429, {}, None), (200, {}, None)])
def test_client_separates_invalid_from_unavailable(ctx, monkeypatch, code, body, expected):
    s = get_settings()
    for k in ("paypal_client_id", "paypal_client_secret", "paypal_webhook_id"):
        monkeypatch.setattr(s, k, "x")

    def handler(req):
        if req.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "T", "expires_in": 100})
        return httpx.Response(code, json=body)
    client = paypal.PayPalClient(transport=httpx.MockTransport(handler))
    headers = {f"paypal-{n}": "v" for n in ("auth-algo", "cert-url", "transmission-id", "transmission-sig", "transmission-time")}
    if expected is None:
        with pytest.raises(paypal.VerificationUnavailable):
            client.verify_webhook(headers, b"{}")
    else:
        assert client.verify_webhook(headers, b"{}") is expected


def test_route_hands_over_the_exact_bytes(ctx, fake_pp):
    raw = b'{ "id":"RAW", "event_type":"X.Y",  "resource":{"n":1.50}}'
    assert ctx.c.post("/api/payments/webhook", content=raw, headers={"content-type": "application/json"}).json()["status"] == "ignored"
    assert fake_pp.verified_bodies == [raw]


@pytest.mark.parametrize("env,url,ok", [("sandbox", "https://api-m.sandbox.paypal.com", True), ("live", "https://api-m.paypal.com", True),
                                        ("sandbox", "https://api-m.paypal.com", False), ("live", "https://api-m.sandbox.paypal.com", False),
                                        ("sandbox", "https://sandbox.evil.example", False), ("prod", "https://api-m.paypal.com", False)])
def test_only_official_endpoints_matching_the_mode(env, url, ok):
    if ok:
        assert Settings(paypal_env=env, paypal_base_url=url).paypal_env == env
    else:
        with pytest.raises(ValueError):
            Settings(paypal_env=env, paypal_base_url=url)


# ---------------------------------------------------------------- capture events and ordering
@pytest.mark.parametrize("etype", ["PAYMENT.CAPTURE.DECLINED", "PAYMENT.CAPTURE.DENIED"])
def test_declined_and_denied_events_are_confirmed_by_lookup(ctx, fake_pp, monkeypatch, etype):
    pid, oid = pay_setup(ctx)
    declined = {"id": oid, "status": "COMPLETED", "purchase_units": [{"reference_id": pid, "payments": {"captures": [{"status": "DECLINED"}]}}]}
    monkeypatch.setattr(fake_pp, "get_order", lambda _: declined)
    hook(ctx, etype, {"id": "c", "supplementary_data": {"related_ids": {"order_id": oid}}})
    assert snap(pid) == ("FAILED", "FAILED", 0)


# No documented capture status means "reversed", so neither the event nor any lookup may record REVERSED.
CAPTURE_STATUSES = ["COMPLETED", "REFUNDED", "PARTIALLY_REFUNDED", "DECLINED", "FAILED", "PENDING"]


def reversal(ctx, oid, eid="R1"):
    return hook(ctx, "PAYMENT.CAPTURE.REVERSED", {"id": f"CAP{oid}"}, eid)


@pytest.mark.parametrize("capture_status", CAPTURE_STATUSES)
def test_no_capture_status_turns_a_reversal_event_into_reversed(ctx, fake_pp, capture_status):
    pid, oid = paid(ctx)
    fake_pp.capture_status[f"CAP{oid}"] = capture_status
    r = reversal(ctx, oid)
    assert r.status_code == 200 and r.json()["status"] == "review"
    assert status() == "COMPLETED"
    issue = rows(ReconciliationIssue, kind="reversal_unconfirmed")[0]
    assert (issue.status, issue.proposal_id, issue.resource_id, issue.auto_retry) == ("OPEN", pid, f"CAP{oid}", False)
    assert issue.details["action"] and rows(WebhookEvent, id="R1")[0].outcome == "review"
    reconcile(ctx, oid), sweep(), sweep()                       # later lookups must neither confirm nor clear it
    assert status() != "REVERSED" and "reversal_unconfirmed" in open_kinds()
    assert order_row().refund_watch_closed_at is None
    assert ctx.c.get(f"/api/transactions/{pid}", headers=ctx.h).json()["verification_needed"]


def test_reversal_report_needs_no_lookup_and_is_not_duplicated(ctx, fake_pp, monkeypatch):
    _, oid = paid(ctx)
    monkeypatch.setattr(fake_pp, "get_capture", raising(AssertionError("a lookup cannot decide a reversal")))
    assert reversal(ctx, oid).status_code == 200 and reversal(ctx, oid).json()["status"] == "duplicate_ignored"
    assert reversal(ctx, oid, "R2").status_code == 200
    assert [(i.kind, i.occurrences) for i in rows(ReconciliationIssue)] == [("reversal_unconfirmed", 2)] and status() == "COMPLETED"


def test_refunds_still_move_forward_while_a_reversal_is_under_review(ctx, fake_pp):
    _, oid = paid(ctx)
    reversal(ctx, oid)
    refunded(ctx, fake_pp, oid, value="10.00", eid="E2")
    assert status() == "PARTIALLY_REFUNDED" and "reversal_unconfirmed" in open_kinds()


def test_an_already_reversed_transaction_never_moves_backwards(ctx, fake_pp):
    _, oid = paid(ctx)
    with SessionLocal() as db:                                  # a row written by the code before this change
        db.scalars(select(Transaction)).one().payment_status = "REVERSED"
        db.commit()
    refunded(ctx, fake_pp, oid, value="10.00")
    reconcile(ctx, oid), sweep()
    assert status() == "REVERSED"


def test_operator_cannot_auto_recheck_a_reversal(ctx, fake_pp, capsys):
    _, oid = paid(ctx)
    reversal(ctx, oid)
    assert issues.main(["recheck", rows(ReconciliationIssue)[0].id]) == 1
    assert "manual review" in capsys.readouterr().out and status() == "COMPLETED"


# ---------------------------------------------------------------- missed events and the refund watch
def test_missed_webhook_is_recovered_by_the_watch(ctx, fake_pp):
    _, oid = paid(ctx)
    fake_pp.add_refund(oid, value="10.00")
    sweep()
    assert recorded() == [("REF1", "10.00", "COMPLETED")] and status() == "PARTIALLY_REFUNDED"
    assert order_row().refund_watch_closed_at is None


def test_refund_shown_by_the_capture_but_not_listed_is_flagged(ctx, fake_pp):
    _, oid = paid(ctx)
    fake_pp.capture_status[f"CAP{oid}"] = "PARTIALLY_REFUNDED"
    set_order(refund_watch_until=utcnow() - timedelta(days=1))
    sweep()
    assert status() == "PARTIALLY_REFUNDED" and rows(Refund) == [] and open_kinds() == ["refund_details_missing"]
    assert order_row().refund_watch_closed_at is None


def test_failed_lookup_never_closes_an_overdue_watch(ctx, fake_pp, monkeypatch):
    pid, oid = paid(ctx)
    set_order(refund_watch_until=utcnow() - timedelta(days=30))
    real = fake_pp.get_capture
    monkeypatch.setattr(fake_pp, "get_capture", raising(paypal.PayPalError(503, {})))
    for _ in range(4):
        sweep()
    assert order_row().refund_watch_closed_at is None and order_row().next_check_at is not None
    assert open_kinds() == ["refund_watch_failing"]
    assert ctx.c.get(f"/api/transactions/{pid}", headers=ctx.h).json()["verification_needed"]
    assert reconcile(ctx, oid).json()["refund_check"] == "unavailable"
    monkeypatch.setattr(fake_pp, "get_capture", real)
    sweep()
    assert order_row().refund_watch_closed_at is not None and open_kinds() == []


def test_watch_stays_open_before_the_deadline_and_closes_when_fully_refunded(ctx, fake_pp):
    _, oid = paid(ctx)
    days = (as_utc(order_row().refund_watch_until) - utcnow()).days
    assert 208 <= days <= 210
    sweep()
    assert order_row().refund_watch_closed_at is None
    fake_pp.add_refund(oid, value=TOTAL)
    sweep()
    assert order_row().refund_watch_closed_at is not None and status() == "REFUNDED"
    assert reconcile(ctx, oid).json()["refund_check"] == "ok"             # manual checks still work after closure


def test_payments_captured_before_the_migration_get_a_deadline_once(ctx, fake_pp):
    paid(ctx)
    set_order(refund_watch_until=None)
    sweeper.stamp_watch_deadlines()
    first = order_row().refund_watch_until
    sweeper.stamp_watch_deadlines()
    assert first is not None and order_row().refund_watch_until == first


# ---------------------------------------------------------------- scheduling
def unknown_order(ctx, fake_pp, monkeypatch):
    pid, oid = pay_setup(ctx)
    fake_pp.capture_order(oid, "x")
    real = fake_pp.get_order
    monkeypatch.setattr(fake_pp, "get_order", raising(paypal.PayPalError(503, {})))
    set_order(status="UNKNOWN")
    return pid, lambda: monkeypatch.setattr(fake_pp, "get_order", real)


def test_backoff_grows_is_capped_and_is_persisted(ctx, fake_pp, monkeypatch):
    for attempts, low, high in ((1, 48, 72), (3, 192, 288), (30, 2880, 3600)):
        assert low <= schedule.backoff(attempts).total_seconds() <= high
    unknown_order(ctx, fake_pp, monkeypatch)
    assert sweeper.sweep_once() == 1 and sweeper.sweep_once() == 0        # not due again: no hammering
    po = order_row()
    assert po.check_attempts == 1 and po.claim_token is None and as_utc(po.next_check_at) > utcnow() + timedelta(seconds=40)


def test_only_one_of_many_instances_claims_a_row(ctx, fake_pp, monkeypatch):
    unknown_order(ctx, fake_pp, monkeypatch)
    po_id = order_row().id
    wins = run_threads(8, lambda _: schedule.claim(PaymentOrder, po_id, sweeper.UNRESOLVED))
    assert len([w for w in wins if w]) == 1


def test_crashed_worker_is_taken_over_and_cannot_overwrite(ctx, fake_pp, monkeypatch):
    pid, restore = unknown_order(ctx, fake_pp, monkeypatch)
    po_id = order_row().id
    token, _ = schedule.claim(PaymentOrder, po_id, sweeper.UNRESOLVED)      # claimed, then the process "dies"
    assert sweeper.sweep_once() == 0
    set_order(next_check_at=utcnow() - timedelta(seconds=1))                # the lease expires
    restore()
    assert sweeper.sweep_once() >= 1 and snap(pid) == ("CAPTURED", "COMPLETED", 1)
    assert schedule.finish(PaymentOrder, po_id, token, utcnow()) is False and schedule.renew(PaymentOrder, po_id, token) is False


# ---------------------------------------------------------------- issues, alerts, operator CLI
def report(details=None, **kw):
    with SessionLocal() as db:
        issues.report(db, "refund_invalid", "R1", details=details or {"a": 1}, **kw)
        db.commit()
    return rows(ReconciliationIssue)[0]


def close(state):
    with SessionLocal() as db:
        issue = db.scalars(select(ReconciliationIssue)).one()
        issue.status, issue.resolved_at = state, utcnow()
        db.commit()


def test_issues_deduplicate_and_reopen_when_they_recur(ctx, fake_pp):
    assert (report().occurrences, report().occurrences) == (1, 2)
    close("RESOLVED")
    assert (report().status, report().generation) == ("OPEN", 2)
    close("DISMISSED")
    assert report().status == "DISMISSED"                                  # the same evidence stays dismissed
    assert (report({"a": 2}).status, report({"a": 2}).generation) == ("OPEN", 3)


@pytest.fixture
def smtp(monkeypatch):
    s = get_settings()
    for k, v in (("smtp_username", "u@example.com"), ("smtp_password", "p"), ("ops_alert_email", "ops@example.com")):
        monkeypatch.setattr(s, k, v)
    sent = []
    monkeypatch.setattr(mailer, "_deliver", lambda msg: sent.append(msg["To"]))
    return sent


def test_alerts_are_sent_only_once_and_marked_only_on_success(ctx, fake_pp, smtp, monkeypatch):
    pid, _ = paid(ctx)
    smtp.clear()  # the approval e-mail sent while setting up
    good = mailer._deliver
    monkeypatch.setattr(mailer, "_deliver", raising(OSError("smtp down")))
    report(proposal_id=pid)
    assert outbox.deliver_due() == 0
    assert [(r.status, r.check_attempts, r.last_error, r.sent_at) for r in rows(NotificationOutbox)] == [("PENDING", 1, "OSError", None)] * 2
    assert open_kinds() == ["refund_invalid"] and outbox.deliver_due() == 0          # backing off
    monkeypatch.setattr(mailer, "_deliver", good)
    make_due()
    run_threads(4, lambda _: outbox.deliver_due())
    assert sorted(smtp) == ["a@example.com", "ops@example.com"]
    assert [r.status for r in rows(NotificationOutbox)] == ["SENT", "SENT"] and outbox.deliver_due() == 0


def test_without_smtp_alerts_wait(ctx, fake_pp):
    pid, _ = paid(ctx)
    report(proposal_id=pid)
    assert outbox.deliver_due() == 0 and [r.status for r in rows(NotificationOutbox)] == ["PENDING"]


def test_operator_cli(ctx, fake_pp, capsys):
    _, oid = paid(ctx)
    fake_pp.add_refund(oid, value="10.00")
    issue = report()
    assert issues.main(["add-refund", "REF1"]) == 0 and status() == "PARTIALLY_REFUNDED"
    assert issues.main(["recheck", issue.id]) == 0 and rows(ReconciliationIssue)[0].auto_retry is True
    assert issues.main(["dismiss", issue.id, "--note", "not ours"]) == 0 and rows(ReconciliationIssue)[0].status == "DISMISSED"
    assert issues.main(["list"]) == 0 and issues.main(["dismiss", "nope", "--note", "x"]) == 1


# ---------------------------------------------------------------- API contract
def test_detail_contract_across_states_and_owners(ctx, client, fake_pp, monkeypatch):
    unpaid = ctx.propose("laptop", "LT-LITE13").json()
    body = ctx.c.get(f"/api/transactions/{unpaid['id']}", headers=ctx.h).json()
    assert body["payment_order"] is None and body["payment_order_status"] is None and body["refunds"] == [] and body["receipt"] is None
    assert ctx.approve(unpaid["id"]).status_code == 200
    oid = ctx.c.post("/api/payments/create-order", headers=ctx.h, json={"proposal_id": unpaid["id"]}).json()["paypal_order_id"]
    for state in ("CREATED", "CAPTURING", "UNKNOWN", "MISMATCH"):
        set_order(status=state)
        body = ctx.c.get(f"/api/transactions/{unpaid['id']}", headers=ctx.h).json()
        assert body["payment_order"] == {"paypal_order_id": oid, "status": state, "charge_amount": TOTAL, "charge_currency": "USD"}
        assert body["payment_order_status"] == state
        assert ctx.c.get("/api/transactions", headers=ctx.h).json()[0]["payment_order_status"] == state
        assert ctx.c.get(f"/api/proposals/{unpaid['id']}", headers=ctx.h).json()["payment_order_status"] == state
    other = make_user(client, "b@example.com")
    assert client.get(f"/api/transactions/{unpaid['id']}", headers=other).status_code == 404
    assert client.get("/api/transactions/missing", headers=ctx.h).status_code == 404
    assert client.get(f"/api/transactions/{unpaid['id']}").status_code == 401


# ---------------------------------------------------------------- local sandbox fault injector
def test_fault_injector_faults_and_refuses_live(monkeypatch):
    from scripts import sandbox_server
    seen = []
    inner = httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(201, json={"id": "O"}))

    def client(fault):
        return httpx.Client(base_url="https://api-m.sandbox.paypal.com", transport=sandbox_server.FaultTransport(fault, inner))
    client("decline").post("/v2/checkout/orders/O/capture")
    assert "INSTRUMENT_DECLINED" in seen[-1].headers["PayPal-Mock-Response"]
    with pytest.raises(httpx.ReadTimeout):
        client("lost_capture").post("/v2/checkout/orders/O/capture")
    assert len(seen) == 2                                              # PayPal did receive it
    assert client("lookup_down").get("/v2/checkout/orders/O").status_code == 503 and len(seen) == 2
    monkeypatch.setattr(get_settings(), "paypal_env", "live")
    with pytest.raises(SystemExit):
        sandbox_server.install("decline")


def test_an_unrelated_database_conflict_is_not_mistaken_for_a_duplicate(ctx, fake_pp, monkeypatch):
    from sqlalchemy.exc import IntegrityError
    monkeypatch.setattr(issues, "report", raising(IntegrityError("x", {}, Exception("constraint"))))
    res = {"id": "c", "supplementary_data": {"related_ids": {"order_id": "UNKNOWNORDER"}}}
    assert hook(ctx, "PAYMENT.CAPTURE.COMPLETED", res).status_code == 500      # not 200: PayPal redelivers
    assert rows(WebhookEvent) == []


def test_operator_recheck_really_checks_issues_the_sweeper_does_not_retry(ctx, fake_pp, capsys):
    pid, oid = paid(ctx)
    fake_pp.capture_status[f"CAP{oid}"] = "PARTIALLY_REFUNDED"
    reconcile(ctx, oid)
    issue = rows(ReconciliationIssue, kind="refund_details_missing")[0]
    fake_pp.add_refund(oid, value="10.00")                                  # PayPal now lists it
    assert issues.main(["recheck", issue.id]) == 0
    assert recorded() == [("REF1", "10.00", "COMPLETED")] and open_kinds() == []


def test_operator_recheck_says_so_when_it_cannot_check(ctx, fake_pp, capsys):
    pid, _ = pay_setup(ctx)
    set_order(status="UNKNOWN")
    with SessionLocal() as db:
        issues.report(db, "payment_mismatch", "O", proposal_id=pid)
        db.commit()
    assert issues.main(["recheck", rows(ReconciliationIssue)[0].id]) == 1
    assert "manual review" in capsys.readouterr().out
