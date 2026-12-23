"""Email notifications for approvals that need a human decision.

Best-effort by design: nothing in here may ever raise into, or change the outcome of, a purchase request.
The email carries NO approval token and NO one-click action; it only links to the signed-in /approvals page.
"""
import logging
import smtplib
import ssl
from dataclasses import dataclass
from decimal import Decimal
from email.message import EmailMessage
from html import escape

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import service as audit
from app.core.config import get_settings
from app.database.session import SessionLocal
from app.models import Approval, ApprovalStatus, ProposalState as S, PurchaseProposal, User

log = logging.getLogger("trustloop.notifications")

SMTP_TIMEOUT_SECONDS = 10
CURRENCY_SYMBOLS = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}


@dataclass(frozen=True)
class ApprovalNotice:
    """Plain values only: the background task runs after the request's DB session is gone."""
    user_id: str
    proposal_id: str
    approval_id: str
    to_email: str
    to_name: str
    agent_name: str
    product_name: str
    merchant: str
    amount: str      # already formatted, e.g. "₹31,990.00"
    reason: str
    expires_at: str  # already formatted, UTC
    amended: bool = False


def is_configured() -> bool:
    s = get_settings()
    return bool(s.smtp_username and s.smtp_password and (s.smtp_from_email or s.smtp_username))


def _one_line(text: str, limit: int = 120) -> str:
    """Collapse whitespace/newlines (blocks header injection) and cap the length."""
    return " ".join(str(text).split())[:limit]


def _money(amount: Decimal, currency: str) -> str:
    return f"{CURRENCY_SYMBOLS.get(currency, currency + ' ')}{Decimal(amount):,.2f}"


def notice_for(db: Session, p: PurchaseProposal, *, amended: bool = False) -> ApprovalNotice | None:
    """Build a notice only for a proposal that is really waiting for a human; None otherwise."""
    if p.state != S.PENDING_APPROVAL.value:
        return None
    a = db.scalars(select(Approval).where(Approval.proposal_id == p.id, Approval.status == ApprovalStatus.PENDING.value)
                   .order_by(Approval.created_at.desc())).first()
    user = db.get(User, p.user_id)
    if a is None or user is None:
        return None
    return ApprovalNotice(
        user_id=user.id, proposal_id=p.id, approval_id=a.id, to_email=user.email, to_name=user.name,
        agent_name=p.agent.name, product_name=p.product_name, merchant=p.merchant, amount=_money(p.amount, p.currency),
        reason=a.reason, expires_at=a.expires_at.strftime("%d %b %Y, %H:%M UTC"), amended=amended)


def build_message(n: ApprovalNotice) -> EmailMessage:
    s = get_settings()
    link = f"{s.frontend_url.rstrip('/')}/approvals"
    headline = "A purchase needs your approval again" if n.amended else "A purchase needs your approval"
    msg = EmailMessage()
    msg["Subject"] = _one_line(f"Approval needed: {n.product_name} ({n.amount})")
    msg["From"] = f"TRUSTLOOP <{s.smtp_from_email or s.smtp_username}>"
    msg["To"] = _one_line(n.to_email, 255)

    text = (f"{headline}\n\n"
            f"Agent: {n.agent_name}\nProduct: {n.product_name}\nMerchant: {n.merchant}\nAmount: {n.amount}\n"
            f"Why approval is required: {n.reason}\nThis request expires: {n.expires_at}\n\n"
            f"Review it in TRUSTLOOP (you must sign in to approve or reject): {link}\n\n"
            "TRUSTLOOP will never ask you to approve a payment by replying to this email.")
    msg.set_content(text)

    rows = [("Agent", n.agent_name), ("Product", n.product_name), ("Merchant", n.merchant), ("Amount", n.amount),
            ("Why approval is required", n.reason), ("Expires", n.expires_at)]
    table = "".join(f'<tr><td style="padding:6px 12px 6px 0;color:#64748b">{escape(k)}</td>'
                    f'<td style="padding:6px 0;color:#0f172a"><b>{escape(v)}</b></td></tr>' for k, v in rows)
    html = (f'<div style="font-family:Arial,sans-serif;max-width:520px;margin:auto;padding:24px;color:#0f172a">'
            f'<p style="font-size:12px;letter-spacing:1px;color:#64748b;margin:0">TRUSTLOOP AI</p>'
            f'<h2 style="margin:8px 0 16px">{escape(headline)}</h2>'
            f'<p>Hi {escape(n.to_name)}, your AI shopping agent is asking permission to buy an item.</p>'
            f'<table style="border-collapse:collapse;font-size:14px">{table}</table>'
            f'<p style="margin:24px 0"><a href="{escape(link, quote=True)}" style="background:#4f46e5;color:#fff;padding:12px 20px;'
            f'border-radius:8px;text-decoration:none">Review in TRUSTLOOP</a></p>'
            f'<p style="font-size:12px;color:#64748b">You must sign in to approve or reject. '
            f'TRUSTLOOP will never ask you to approve a payment by replying to this email.</p></div>')
    msg.add_alternative(html, subtype="html")
    return msg


def _deliver(msg: EmailMessage) -> None:
    """The only function that touches the network (tests replace it)."""
    s = get_settings()
    ctx = ssl.create_default_context()
    if s.smtp_port == 465:
        with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=SMTP_TIMEOUT_SECONDS, context=ctx) as smtp:
            smtp.login(s.smtp_username, s.smtp_password)
            smtp.send_message(msg)
    else:  # 587 etc.: upgrade with STARTTLS before logging in
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=SMTP_TIMEOUT_SECONDS) as smtp:
            smtp.starttls(context=ctx)
            smtp.login(s.smtp_username, s.smtp_password)
            smtp.send_message(msg)


def _audit(n: ApprovalNotice, action: str, details: dict) -> None:
    try:
        with SessionLocal() as db:  # own session: the request's session is already closed
            audit.record(db, action=action, actor="notifier", user_id=n.user_id, proposal_id=n.proposal_id,
                         details={"channel": "email", "approval_id": n.approval_id, **details})  # no address stored in the audit log
            db.commit()
    except Exception:
        log.exception("could not write notification audit entry")


def send_approval_email(n: ApprovalNotice) -> bool:
    """Never raises. Returns True only if the SMTP server accepted the message."""
    if not is_configured():
        log.info("SMTP not configured; approval email skipped for proposal %s", n.proposal_id)
        return False
    try:
        _deliver(build_message(n))
    except Exception as e:
        log.warning("approval email failed for proposal %s: %s", n.proposal_id, type(e).__name__)
        _audit(n, "notification.failed", {"error": type(e).__name__})
        return False
    _audit(n, "notification.sent", {})
    return True


def queue_approval_email(background, db: Session, p: PurchaseProposal, *, amended: bool = False) -> None:
    """Call AFTER the proposal is committed. Schedules the send after the HTTP response; never raises."""
    try:
        if not is_configured():
            return
        notice = notice_for(db, p, amended=amended)
        if notice:
            background.add_task(send_approval_email, notice)
    except Exception:
        log.exception("could not queue approval email") 