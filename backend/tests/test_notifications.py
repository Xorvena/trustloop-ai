"""Approval email notifications: sent only for real pending approvals, and never able to break a purchase."""
import pytest
from sqlalchemy import select

from app.database.session import SessionLocal
from app.models import AuditLog
from app.notifications import mailer
from tests.conftest import reprice


@pytest.fixture
def outbox(monkeypatch):
    """Pretend SMTP is configured and capture messages instead of touching the network."""
    sent = []
    monkeypatch.setattr(mailer, "is_configured", lambda: True)
    monkeypatch.setattr(mailer, "_deliver", lambda msg: sent.append(msg))
    return sent


def audit_actions(proposal_id):
    with SessionLocal() as db:
        return [a.action for a in db.scalars(select(AuditLog).where(AuditLog.proposal_id == proposal_id))]


def test_pending_approval_sends_one_email_to_owner(ctx, outbox):
    p = ctx.propose("laptop", "LT-LITE13").json()
    assert p["state"] == "PENDING_APPROVAL"
    assert len(outbox) == 1
    m = outbox[0]
    assert m["To"] == "a@example.com"
    assert "Approval needed" in m["Subject"]
    body = m.get_body(("plain",)).get_content()
    assert "/approvals" in body and "31,990" in body and "LaptopShoppingAgent" in body
    assert "token" not in body.lower()  # no secret or one-click approval link
    assert "notification.sent" in audit_actions(p["id"])


def test_auto_approved_sends_nothing(ctx, outbox):
    assert ctx.propose("laptop", "HP-WAVE").json()["state"] == "AUTHORIZED"
    assert outbox == []


def test_blocked_sends_nothing(ctx, outbox):
    assert ctx.propose("laptop", "LT-TITAN16").json()["state"] == "BLOCKED"
    assert outbox == []


def test_smtp_failure_does_not_break_the_purchase_request(ctx, monkeypatch):
    monkeypatch.setattr(mailer, "is_configured", lambda: True)

    def boom(msg):
        raise OSError("smtp down")
    monkeypatch.setattr(mailer, "_deliver", boom)
    r = ctx.propose("laptop", "LT-LITE13")
    assert r.status_code == 201 and r.json()["state"] == "PENDING_APPROVAL"
    assert len(ctx.c.get("/api/approvals/pending", headers=ctx.h).json()) == 1  # still approvable in the app
    assert "notification.failed" in audit_actions(r.json()["id"])


def test_not_configured_is_a_silent_noop(ctx, monkeypatch):
    called = []
    monkeypatch.setattr(mailer, "_deliver", lambda msg: called.append(msg))
    r = ctx.propose("laptop", "LT-LITE13")  # real is_configured(): no SMTP creds in tests
    assert r.status_code == 201 and called == []


def test_amend_sends_a_fresh_email(ctx, outbox):
    p = ctx.propose("laptop", "LT-LITE13").json()
    assert len(outbox) == 1
    reprice("LT-LITE13", "30000")
    r = ctx.c.post(f"/api/proposals/{p['id']}/amend", headers=ctx.h)
    assert r.status_code == 200 and r.json()["state"] == "PENDING_APPROVAL"
    assert len(outbox) == 2 and "again" in outbox[1].get_body(("plain",)).get_content()


def test_untrusted_text_is_escaped_and_headers_are_safe():
    n = mailer.ApprovalNotice(user_id="u", proposal_id="p", approval_id="a", to_email="a@example.com", to_name="<b>Eve</b>",
                              agent_name="A", product_name="Bad\r\nBcc: x@evil.com <script>", merchant="M", amount="₹1.00",
                              reason="r", expires_at="now")
    m = mailer.build_message(n)
    assert "\n" not in m["Subject"] and "\r" not in m["Subject"]
    html = m.get_body(("html",)).get_content()
    assert "<script>" not in html and "&lt;script&gt;" in html and "<b>Eve</b>" not in html 