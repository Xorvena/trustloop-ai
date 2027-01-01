"""Durable delivery of reconciliation alerts. A row is marked SENT only after the SMTP server accepted the message.

At-least-once: a crash between acceptance and marking can send one duplicate. Failures retry with backoff, up to daily."""
import logging
from email.message import EmailMessage

from app.audit import service as audit
from app.core.config import get_settings
from app.database.session import SessionLocal
from app.models import NotificationOutbox, PurchaseProposal, ReconciliationIssue, User, utcnow
from app.notifications import mailer
from app.payments import schedule

log = logging.getLogger("trustloop.notifications")
BATCH = 20


def deliver_due(stop=None) -> int:
    if not mailer.is_configured():
        return 0
    sent = 0
    eligible = NotificationOutbox.status == "PENDING"
    for row_id in schedule.candidates(NotificationOutbox, eligible, BATCH):
        if stop is not None and stop.is_set():
            break
        claimed = schedule.claim(NotificationOutbox, row_id, eligible)
        if claimed:
            sent += _send(row_id, *claimed)
    return sent


def _send(row_id: str, token: str, attempts: int) -> int:
    s = get_settings()
    with SessionLocal() as db:
        row = db.get(NotificationOutbox, row_id)
        issue = db.get(ReconciliationIssue, row.issue_id)
        p = db.get(PurchaseProposal, issue.proposal_id) if issue.proposal_id else None
        to = db.get(User, p.user_id).email if row.audience == "owner" and p else s.ops_alert_email
        meta = {"issue_id": issue.id, "kind": issue.kind, "audience": row.audience, "attempt": attempts}
        user_id, proposal_id = (p.user_id if p else None), issue.proposal_id
    error = None
    try:
        msg = EmailMessage()
        msg["Subject"] = "TRUSTLOOP: a payment record needs verification"
        msg["From"] = f"TRUSTLOOP <{s.smtp_from_email or s.smtp_username}>"
        msg["To"] = " ".join(to.split())
        msg.set_content(f"A payment or refund status could not be verified automatically.\n\nType: {meta['kind']}\n"
                        f"Reference: {meta['issue_id']}\n\nSign in to TRUSTLOOP to check it: {s.frontend_url.rstrip('/')}/transactions\n")
        mailer._deliver(msg)
    except Exception as exc:
        error = type(exc).__name__
        log.warning("alert %s not delivered (%s)", row_id, error)
    if error:
        schedule.finish(NotificationOutbox, row_id, token, utcnow() + schedule.backoff(attempts, cap=schedule.DAY), last_error=error)
    else:
        schedule.finish(NotificationOutbox, row_id, token, None, status="SENT", sent_at=utcnow(), last_error=None)
    with SessionLocal() as db:
        audit.record(db, action="notification.failed" if error else "notification.sent", actor="notifier", user_id=user_id,
                     proposal_id=proposal_id, details={**meta, **({"error": error} if error else {})})
        db.commit()
    return 0 if error else 1
