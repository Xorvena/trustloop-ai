from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents import gemini
from app.api.serializers import policy_out
from app.audit import service as audit
from app.core.security import current_user, rate_limit
from app.database.session import get_db
from app.models import ApprovedMerchant, BlockedMerchant, Policy, User, as_utc
from app.policies.parser import parse_policy
from app.schemas.schemas import PolicyCreate, PolicyOut, PolicyParseIn, PolicyPatch, check_merchant_lists

router = APIRouter(prefix="/api", tags=["policies"])


def _merchants(db: Session, user_id: str) -> list[str]:
    return [m for (m,) in db.execute(select(ApprovedMerchant.name).where(ApprovedMerchant.user_id == user_id).order_by(ApprovedMerchant.name))]


def _blocked(db: Session, user_id: str) -> list[str]:
    return [m for (m,) in db.execute(select(BlockedMerchant.name).where(BlockedMerchant.user_id == user_id).order_by(BlockedMerchant.name))]


def _set_merchants(db: Session, user_id: str, names: list[str], model=ApprovedMerchant) -> None:
    wanted = {n.strip() for n in names if n.strip()}
    for m in db.scalars(select(model).where(model.user_id == user_id)):
        if m.name not in wanted:
            db.delete(m)
        else:
            wanted.discard(m.name)
    for n in sorted(wanted):
        db.add(model(user_id=user_id, name=n[:160]))
    db.flush()


def _out(db: Session, p: Policy, user_id: str) -> PolicyOut:
    return policy_out(p, _merchants(db, user_id), _blocked(db, user_id))


def _check_lists(db: Session, user_id: str, allowed: list[str] | None, blocked: list[str] | None) -> None:
    """Resulting allowlist/blocklist must not overlap (a conflicting configuration is refused, never guessed at)."""
    try:
        check_merchant_lists(_merchants(db, user_id) if allowed is None else allowed, _blocked(db, user_id) if blocked is None else blocked)
    except ValueError as e:
        db.rollback()
        raise HTTPException(422, str(e))


def _validate_state(db: Session, p: Policy, *, expiry_changed: bool) -> None:
    """Server-side validation of the policy as it would be saved (PATCH can change one field that interacts with others)."""
    problems = []
    if p.approval_threshold > p.max_budget:
        problems.append("approval_threshold cannot exceed max_budget.")
    for name in ("daily_limit", "weekly_limit"):
        v = getattr(p, name)
        if v is not None and v > p.max_budget:
            problems.append(f"{name} cannot exceed max_budget.")
    if p.daily_limit is not None and p.weekly_limit is not None and p.daily_limit > p.weekly_limit:
        problems.append("daily_limit cannot exceed weekly_limit.")
    if p.risk_review_threshold > p.risk_block_threshold:
        problems.append("risk_review_threshold cannot exceed risk_block_threshold.")
    if p.expires_at is not None and as_utc(p.expires_at) <= datetime.now(timezone.utc) and (expiry_changed or p.is_active):
        problems.append("expires_at is in the past; set a future expiry (or remove it) before activating this policy.")
    if problems:
        db.rollback()
        raise HTTPException(422, " ".join(problems))


def _own(db: Session, user: User, pid: str) -> Policy:
    p = db.get(Policy, pid)
    if not p or p.user_id != user.id:
        raise HTTPException(404, "Policy not found.")
    return p


@router.post("/policies/parse", dependencies=[Depends(rate_limit("parse", 20))])
def parse(body: PolicyParseIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Returns a DRAFT only. Nothing is stored and no existing policy is touched; the user must confirm via POST /api/policies."""
    try:
        draft, meta = parse_policy(body.text)
    except ValueError as e:  # the rule-based parser could not find a budget
        raise HTTPException(422, f"Could not interpret the policy: {e}. Try including a maximum amount, e.g. 'Never spend above 75000', or enter the values manually.")
    audit.record(db, action="policy.parsed", actor=f"user:{user.id}", user_id=user.id,
                 details={"source": draft.source, "fallback_reason": meta["fallback_reason"]})
    db.commit()
    return {"draft": draft.model_dump(mode="json"), "requires_confirmation": True, "source": draft.source, **meta,
            "note": "Draft only. Review and confirm to save; AI output is never applied automatically."}


@router.post("/policies", response_model=PolicyOut, status_code=201)
def create_policy(body: PolicyCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _check_lists(db, user.id, body.approved_merchants, body.blocked_merchants)
    for old in db.scalars(select(Policy).where(Policy.user_id == user.id, Policy.is_active.is_(True))):
        old.is_active = False  # one active policy per user
    data = body.model_dump(exclude={"approved_merchants", "blocked_merchants"})
    p = Policy(user_id=user.id, **data)
    db.add(p)
    db.flush()
    if body.approved_merchants is not None:
        _set_merchants(db, user.id, body.approved_merchants)
    if body.blocked_merchants is not None:
        _set_merchants(db, user.id, body.blocked_merchants, BlockedMerchant)
    audit.record(db, action="policy.created", actor=f"user:{user.id}", user_id=user.id,
                 details={"policy_id": p.id, "max_budget": str(p.max_budget), "approval_threshold": str(p.approval_threshold),
                          "daily_limit": str(p.daily_limit) if p.daily_limit is not None else None,
                          "weekly_limit": str(p.weekly_limit) if p.weekly_limit is not None else None,
                          "expires_at": p.expires_at.isoformat() if p.expires_at else None,
                          "blocked_merchants": body.blocked_merchants})
    db.commit()
    return _out(db, p, user.id)


@router.get("/policies", response_model=list[PolicyOut])
def list_policies(user: User = Depends(current_user), db: Session = Depends(get_db)):
    ms, bl = _merchants(db, user.id), _blocked(db, user.id)
    return [policy_out(p, ms, bl) for p in db.scalars(select(Policy).where(Policy.user_id == user.id).order_by(Policy.created_at.desc()))]


@router.get("/policies/{pid}", response_model=PolicyOut)
def get_policy(pid: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _out(db, _own(db, user, pid), user.id)


NULLABLE_FIELDS = {"daily_limit", "weekly_limit", "expires_at"}  # an explicit null removes these; every other field must have a value


@router.patch("/policies/{pid}", response_model=PolicyOut)
def patch_policy(pid: str, body: PolicyPatch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _own(db, user, pid)
    changes = body.model_dump(exclude_unset=True, exclude={"approved_merchants", "blocked_merchants"})
    nulls = sorted(k for k, v in changes.items() if v is None and k not in NULLABLE_FIELDS)
    if nulls:
        raise HTTPException(422, f"These fields cannot be null: {', '.join(nulls)}.")
    _check_lists(db, user.id, body.approved_merchants, body.blocked_merchants)
    before = {k: str(getattr(p, k)) for k in changes}
    for k, v in changes.items():
        setattr(p, k, v)
    _validate_state(db, p, expiry_changed="expires_at" in changes)
    if changes.get("is_active"):
        for other in db.scalars(select(Policy).where(Policy.user_id == user.id, Policy.id != p.id, Policy.is_active.is_(True))):
            other.is_active = False
    if body.approved_merchants is not None:
        _set_merchants(db, user.id, body.approved_merchants)
    if body.blocked_merchants is not None:
        _set_merchants(db, user.id, body.blocked_merchants, BlockedMerchant)
    audit.record(db, action="policy.modified", actor=f"user:{user.id}", user_id=user.id,
                 details={"policy_id": p.id, "before": before, "after": {k: str(v) for k, v in changes.items()},
                          "merchants_replaced": body.approved_merchants is not None,
                          "blocked_merchants_replaced": body.blocked_merchants is not None})
    db.commit()
    return _out(db, p, user.id)


class MerchantIn(BaseModel):
    name: str = Field(min_length=2, max_length=160)


@router.post("/merchants", status_code=201)
def approve_merchant(body: MerchantIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """User-initiated: add one merchant to YOUR allowlist (audited). Idempotent."""
    name = " ".join(body.name.split())
    if name.lower() in {m.lower() for m in _blocked(db, user.id)}:
        raise HTTPException(409, "This merchant is on your blocklist. Remove it from the blocklist before approving it.")
    existing = {m.lower() for m in _merchants(db, user.id)}
    if name.lower() not in existing:
        db.add(ApprovedMerchant(user_id=user.id, name=name))
        audit.record(db, action="policy.merchant_approved", actor=f"user:{user.id}", user_id=user.id, details={"merchant": name})
        db.commit()
    return {"approved_merchants": _merchants(db, user.id)}


@router.get("/merchants")
def list_merchants(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return {"approved_merchants": _merchants(db, user.id)}  # response shape unchanged; the blocklist is part of the policy object
