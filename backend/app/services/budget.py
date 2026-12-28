"""Budget accounting and its concurrency control.

DESIGN (Phase 2). There is no separate reservation ledger that could drift from reality. A proposal's own state IS its reservation:

    holds budget (RESERVING) : PENDING_APPROVAL, AUTHORIZED, PAYPAL_ORDER_CREATED
    spent                    : CAPTURED
    holds nothing            : PROPOSED, EVALUATED (transient, inside one locked request), BLOCKED, REJECTED, EXPIRED, FAILED, CANCELLED

so a reservation is released automatically, in the same transaction, by the state transition that rejects / cancels / expires / fails
the proposal, and capture turns "reserved" into "spent" without ever counting the same amount twice (a proposal is in exactly one state).

Rolling windows: "daily" = the last 24 h and "weekly" = the last 7 days (timezone independent). A purchase counts toward them
  * for as long as it HOLDS budget (reserved), however long ago it was proposed or amended, and
  * once captured, for the window after its CAPTURE time.
This is what makes capture safe without a lock. At the instant of capture a reserved purchase (counted in full, in every window) becomes a
captured one stamped "now" (counted in full, in every window): no window total changes, so capture can never push a concurrent proposal or
amendment over a limit, and nothing needs to be held across the PayPal call. (Anchoring a reservation to its creation time instead would let an
old reservation fall outside the window, be ignored by a concurrent check, and then jump back in at capture: that was the defect fixed here.)

CONCURRENCY. Every code path that can ADD to the reserved total (create a proposal, amend its amount) first calls
`lock_user_budget`, a write to the user's row that is held until commit. On PostgreSQL that is a row lock (READ COMMITTED is enough: a
waiting transaction re-reads committed data with a fresh snapshot per statement); on SQLite it takes the database write lock. Requests
of one user therefore check-and-reserve one at a time, so concurrent requests cannot jointly exceed any limit. Paths that only
RELEASE budget, move a proposal between reserving states, or turn a reservation into a capture (approve, order creation, capture, cancel,
expiry) leave every window total equal or lower, so they need no lock and never wait for one.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import Session

from app.models import ProposalState as S, PurchaseProposal, Transaction, User, utcnow

RESERVING = (S.PENDING_APPROVAL.value, S.AUTHORIZED.value, S.PAYPAL_ORDER_CREATED.value)
SPENT = (S.CAPTURED.value,)
COUNTED = RESERVING + SPENT
DAY = timedelta(days=1)
WEEK = timedelta(days=7)
CENT = Decimal("0.01")


def money(x) -> Decimal:
    """SQLite returns floats for sums; normalise to exact 2-dp Decimals so boundary comparisons (amount == remaining) are exact."""
    return Decimal(str(x or 0)).quantize(CENT)


def lock_user_budget(db: Session, user_id: str) -> None:
    """Serialise budget-increasing work per user (see module docstring). Held until the caller commits or rolls back."""
    db.execute(update(User).where(User.id == user_id).values(name=User.name))


@dataclass(frozen=True)
class SpendSnapshot:
    reserved: Decimal       # held by pending / authorized / order-created proposals
    spent: Decimal          # captured
    daily: Decimal          # reserved + spent, all agents, last 24 h
    weekly: Decimal         # last 7 days
    agent_daily: Decimal    # same, one agent
    agent_weekly: Decimal

    @property
    def committed(self) -> Decimal:
        return self.reserved + self.spent


def spend_snapshot(db: Session, user_id: str, currency: str, *, exclude_proposal_id: str | None = None,
                   agent_id: str | None = None, now: datetime | None = None) -> SpendSnapshot:
    now = now or utcnow()
    day_ago, week_ago = now - DAY, now - WEEK
    amt = PurchaseProposal.amount
    captured_at = func.coalesce(Transaction.created_at, PurchaseProposal.updated_at)  # when the money was actually taken
    zero = Decimal(0)

    def in_window(since):
        # reserved purchases always count (they hold budget NOW); captured ones count for the window after their capture time
        return or_(PurchaseProposal.state.in_(RESERVING), captured_at >= since)

    def total(*conds):
        return func.coalesce(func.sum(case((and_(*conds), amt), else_=zero)), zero)

    in_agent = (PurchaseProposal.agent_id == agent_id) if agent_id else (PurchaseProposal.id.is_(None))
    q = (select(total(PurchaseProposal.state.in_(RESERVING)), total(PurchaseProposal.state.in_(SPENT)),
                total(in_window(day_ago)), total(in_window(week_ago)),
                total(in_window(day_ago), in_agent), total(in_window(week_ago), in_agent))
         .select_from(PurchaseProposal).outerjoin(Transaction, Transaction.proposal_id == PurchaseProposal.id)
         .where(PurchaseProposal.user_id == user_id, PurchaseProposal.currency == currency, PurchaseProposal.state.in_(COUNTED)))
    if exclude_proposal_id:
        q = q.where(PurchaseProposal.id != exclude_proposal_id)
    r = db.execute(q).one()
    return SpendSnapshot(*(money(x) for x in r))
