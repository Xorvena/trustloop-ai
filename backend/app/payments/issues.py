"""Reconciliation issues: auditable, de-duplicated, and reopened when they recur.

Operator CLI (needs server/database access; the app has no admin role):
  python -m app.payments.issues list
  python -m app.payments.issues recheck <issue_id>
  python -m app.payments.issues add-refund <paypal_refund_id>    (amounts always come from PayPal, never from the operator)
  python -m app.payments.issues dismiss <issue_id> --note "..."  (changes no financial data)
"""
import argparse
import hashlib
import json
import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app.audit import service as audit
from app.core.config import get_settings
from app.models import NotificationOutbox, PurchaseProposal, ReconciliationIssue, Transaction, as_utc, new_id, utcnow

log = logging.getLogger("trustloop.reconciliation")


def insert_ignore(db: Session, model, keys: list[str], **values) -> bool:
    """INSERT ... ON CONFLICT DO NOTHING on PostgreSQL and SQLite. True if this call created the row."""
    dialect = postgresql if db.get_bind().dialect.name == "postgresql" else sqlite
    stmt = dialect.insert(model).values(**values).on_conflict_do_nothing(index_elements=keys)
    return db.execute(stmt).rowcount == 1


def report(db: Session, kind: str, resource_id: str | None, *, proposal_id: str | None = None, webhook_event_id: str | None = None,
           details: dict | None = None, auto_retry: bool = False) -> None:
    """Record a problem in the CALLER's transaction. `details` must already be sanitised (ids, amounts, statuses only)."""
    now, details = utcnow(), details or {}
    key = hashlib.sha256(f"{kind}|{resource_id or proposal_id or ''}".encode()).hexdigest()
    first_check = now + timedelta(seconds=60) if auto_retry else None
    created = insert_ignore(db, ReconciliationIssue, ["dedupe_key"], id=new_id(), dedupe_key=key, kind=kind, status="OPEN",
                            generation=1, proposal_id=proposal_id, webhook_event_id=webhook_event_id, resource_id=resource_id,
                            auto_retry=auto_retry, occurrences=1, details=details, check_attempts=0, next_check_at=first_check,
                            first_seen_at=now, last_seen_at=now)
    issue = db.scalars(select(ReconciliationIssue).where(ReconciliationIssue.dedupe_key == key)
                       .with_for_update().execution_options(populate_existing=True)).one()
    reopened = False
    if not created:
        new_evidence = (json.dumps(issue.details, sort_keys=True) != json.dumps(details, sort_keys=True)
                        or (webhook_event_id is not None and webhook_event_id != issue.webhook_event_id))
        long_ago = issue.resolved_at is not None and now - as_utc(issue.resolved_at) > timedelta(days=7)
        reopened = issue.status == "RESOLVED" or (issue.status == "DISMISSED" and (new_evidence or long_ago))
        issue.occurrences += 1
        issue.last_seen_at = now
        if reopened:
            issue.status, issue.generation, issue.resolved_at, issue.resolution_note = "OPEN", issue.generation + 1, None, None
            issue.auto_retry, issue.check_attempts, issue.next_check_at, issue.claim_token = auto_retry, 0, first_check, None
        if issue.status == "OPEN":
            issue.details = details
            issue.webhook_event_id = webhook_event_id or issue.webhook_event_id
            issue.proposal_id = issue.proposal_id or proposal_id
    if not (created or reopened):
        db.flush()
        return
    owner_id = db.scalar(select(PurchaseProposal.user_id).where(PurchaseProposal.id == proposal_id)) if proposal_id else None
    audit.record(db, action="reconciliation.issue_opened", actor="system", user_id=owner_id, proposal_id=proposal_id,
                 details={"issue_id": issue.id, "kind": kind, "resource_id": resource_id, "generation": issue.generation})
    log.error("reconciliation issue opened kind=%s issue=%s resource=%s", kind, issue.id, resource_id)
    audiences = (["owner"] if owner_id else []) + (["ops"] if get_settings().ops_alert_email else [])
    for audience in audiences:
        insert_ignore(db, NotificationOutbox, ["issue_id", "generation", "audience"], id=new_id(), issue_id=issue.id,
                      generation=issue.generation, audience=audience, status="PENDING", check_attempts=0, created_at=now)
    db.flush()


def resolve(db: Session, *, kinds: tuple[str, ...], resource_id: str | None = None, proposal_id: str | None = None,
            note: str = "resolved automatically") -> None:
    if resource_id is None and proposal_id is None:
        return
    stmt = select(ReconciliationIssue).where(ReconciliationIssue.status == "OPEN", ReconciliationIssue.kind.in_(kinds))
    if resource_id is not None:
        stmt = stmt.where(ReconciliationIssue.resource_id == resource_id)
    if proposal_id is not None:
        stmt = stmt.where(ReconciliationIssue.proposal_id == proposal_id)
    for issue in db.scalars(stmt.execution_options(populate_existing=True)):
        issue.status, issue.resolved_at, issue.resolution_note = "RESOLVED", utcnow(), note
        audit.record(db, action="reconciliation.issue_resolved", actor="system", proposal_id=issue.proposal_id,
                     details={"issue_id": issue.id, "kind": issue.kind})
    db.flush()


def has_open(db: Session, proposal_id: str) -> bool:
    return db.scalars(select(ReconciliationIssue.id).where(ReconciliationIssue.proposal_id == proposal_id,
                                                           ReconciliationIssue.status == "OPEN")).first() is not None


def main(argv: list[str] | None = None) -> int:
    from app.database.session import SessionLocal
    from app.payments import refunds

    parser = argparse.ArgumentParser(prog="python -m app.payments.issues")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    sub.add_parser("recheck").add_argument("issue_id")
    sub.add_parser("add-refund").add_argument("refund_id")
    d = sub.add_parser("dismiss")
    d.add_argument("issue_id")
    d.add_argument("--note", required=True)
    args = parser.parse_args(argv)
    with SessionLocal() as db:
        if args.command == "list":
            for i in db.scalars(select(ReconciliationIssue).where(ReconciliationIssue.status == "OPEN")
                                .order_by(ReconciliationIssue.first_seen_at)):
                print(i.id, i.kind, i.resource_id, i.proposal_id, i.occurrences, json.dumps(i.details, sort_keys=True))
            return 0
        if args.command == "add-refund":
            refunds.sync_refund(db, args.refund_id, actor="operator")
            print("recorded")
            return 0
        issue = db.get(ReconciliationIssue, args.issue_id)
        if issue is None:
            print("no such issue")
            return 1
        if args.command == "dismiss":
            issue.status, issue.resolved_at, issue.resolution_note = "DISMISSED", utcnow(), args.note[:200]
            audit.record(db, action="reconciliation.issue_dismissed", actor="operator", proposal_id=issue.proposal_id,
                         details={"issue_id": issue.id, "note": args.note[:200]})
        elif issue.kind in refunds.REFUND_PROBLEMS:  # due again; the running sweeper picks it up
            issue.auto_retry, issue.check_attempts, issue.next_check_at, issue.claim_token = True, 0, None, None
        else:  # not retried by the sweeper: check the payment with PayPal now
            proposal_id = issue.proposal_id
            paid = proposal_id and db.scalar(select(Transaction.id).where(Transaction.proposal_id == proposal_id))
            if not paid or issue.kind in ("payment_mismatch", "reversal_unconfirmed"):
                print("cannot be re-checked automatically; needs manual review in PayPal")
                return 1
            clean = refunds.sync_payment(db, proposal_id, actor="operator")
            print("checked: clean" if clean else "checked: still needs review")
            return 0
        db.commit()
        print("queued")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
