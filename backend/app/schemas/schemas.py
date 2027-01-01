from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.risk import provenance


class ORM(BaseModel):
    model_config = ConfigDict(from_attributes=True)


Money = Decimal  # all money is Decimal with at most 2 decimal places and 14 digits (see Field(...) below)


def norm_merchants(names: list[str] | None) -> list[str] | None:
    """Collapse whitespace, drop empties and case-insensitive duplicates (first spelling wins)."""
    if names is None:
        return None
    seen, out = set(), []
    for n in names:
        n = " ".join(str(n).split())[:160]
        if n and n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


def check_merchant_lists(allowed: list[str] | None, blocked: list[str] | None) -> None:
    clash = {m.lower() for m in (allowed or [])} & {m.lower() for m in (blocked or [])}
    if clash:
        raise ValueError("a merchant cannot be both approved and blocked: " + ", ".join(sorted(clash)))


class RegisterIn(BaseModel):
    email: EmailStr
    name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=8, max_length=72)


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=72)


class UserOut(ORM):
    id: str
    email: str
    name: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class AgentCreate(BaseModel):
    agent_name: str = Field(min_length=1, max_length=120)
    agent_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_\-]{3,40}$")
    description: str = Field(default="", max_length=1000)
    max_transaction: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    allowed_categories: list[str] = Field(default_factory=list, max_length=20)
    daily_limit: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)    # rolling 24 h, this agent only
    weekly_limit: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)   # rolling 7 days, this agent only

    @model_validator(mode="after")
    def _limits(self):
        if self.daily_limit is not None and self.weekly_limit is not None and self.daily_limit > self.weekly_limit:
            raise ValueError("daily_limit cannot exceed weekly_limit")
        return self


class AgentPatch(BaseModel):
    agent_name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    max_transaction: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)
    allowed_categories: list[str] | None = Field(default=None, max_length=20)
    status: Literal["active", "inactive", "revoked"] | None = None
    daily_limit: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)    # send null to remove the limit
    weekly_limit: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)


class AgentOut(BaseModel):
    id: str
    agent_id: str
    agent_name: str
    description: str
    status: str
    max_transaction: Decimal
    currency: str
    allowed_categories: list[str]
    daily_limit: Decimal | None = None
    weekly_limit: Decimal | None = None
    trust_score: int | None = None
    created_at: datetime


class PolicyCreate(BaseModel):
    name: str = Field(default="My policy", max_length=120)
    raw_text: str = Field(default="", max_length=4000)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    max_budget: Decimal = Field(gt=0, max_digits=14, decimal_places=2)
    approval_threshold: Decimal = Field(ge=0, max_digits=14, decimal_places=2)
    approved_merchants_only: bool = True
    duplicate_purchase_check: bool = True
    auto_approve_enabled: bool = True
    approval_ttl_minutes: int = Field(default=30, ge=1, le=1440)
    risk_review_threshold: int = Field(default=60, ge=1, le=100)
    risk_block_threshold: int = Field(default=90, ge=1, le=100)
    frequency_limit: int = Field(default=5, ge=1, le=1000)
    frequency_window_minutes: int = Field(default=60, ge=1, le=1440)
    approved_merchants: list[str] | None = Field(default=None, max_length=50)
    blocked_merchants: list[str] | None = Field(default=None, max_length=50)
    daily_limit: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)    # rolling 24 h, all agents
    weekly_limit: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)   # rolling 7 days, all agents
    expires_at: AwareDatetime | None = None   # must carry a timezone; after it the policy fails closed (no spending)

    @model_validator(mode="after")
    def _check(self):
        if self.approval_threshold > self.max_budget:
            raise ValueError("approval_threshold cannot exceed max_budget")
        if self.risk_review_threshold > self.risk_block_threshold:
            raise ValueError("risk_review_threshold cannot exceed risk_block_threshold")
        if self.daily_limit is not None and self.daily_limit > self.max_budget:
            raise ValueError("daily_limit cannot exceed max_budget")
        if self.weekly_limit is not None and self.weekly_limit > self.max_budget:
            raise ValueError("weekly_limit cannot exceed max_budget")
        if self.daily_limit is not None and self.weekly_limit is not None and self.daily_limit > self.weekly_limit:
            raise ValueError("daily_limit cannot exceed weekly_limit")
        if self.expires_at is not None and self.expires_at <= datetime.now(timezone.utc):
            raise ValueError("expires_at must be in the future")
        self.approved_merchants = norm_merchants(self.approved_merchants)
        self.blocked_merchants = norm_merchants(self.blocked_merchants)
        check_merchant_lists(self.approved_merchants, self.blocked_merchants)
        return self

    @field_validator("currency")
    @classmethod
    def _cur(cls, v):
        return v.upper()


class PolicyPatch(BaseModel):
    name: str | None = None
    max_budget: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)
    approval_threshold: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    approved_merchants_only: bool | None = None
    duplicate_purchase_check: bool | None = None
    auto_approve_enabled: bool | None = None
    approval_ttl_minutes: int | None = Field(default=None, ge=1, le=1440)
    is_active: bool | None = None
    approved_merchants: list[str] | None = Field(default=None, max_length=50)
    blocked_merchants: list[str] | None = Field(default=None, max_length=50)
    daily_limit: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)    # send null to remove
    weekly_limit: Decimal | None = Field(default=None, gt=0, max_digits=14, decimal_places=2)
    expires_at: AwareDatetime | None = None                                                   # send null to remove

    @field_validator("approved_merchants", "blocked_merchants")
    @classmethod
    def _names(cls, v):
        return norm_merchants(v)


class PolicyParseIn(BaseModel):
    text: str = Field(min_length=3, max_length=4000)


class PolicyOut(ORM):
    id: str
    name: str
    raw_text: str
    currency: str
    max_budget: Decimal
    approval_threshold: Decimal
    approved_merchants_only: bool
    duplicate_purchase_check: bool
    auto_approve_enabled: bool
    approval_ttl_minutes: int
    risk_review_threshold: int
    risk_block_threshold: int
    frequency_limit: int
    frequency_window_minutes: int
    is_active: bool
    created_at: datetime
    updated_at: datetime
    approved_merchants: list[str] = []
    blocked_merchants: list[str] = []
    daily_limit: Decimal | None = None
    weekly_limit: Decimal | None = None
    expires_at: datetime | None = None
    lifecycle: str = "active"  # active | inactive | expired (computed server-side)


class ProductOut(ORM):
    id: str
    sku: str
    name: str
    brand: str = ""
    model: str = ""
    merchant: str
    category: str
    product_type: str = ""
    price: Decimal
    currency: str
    description: str
    specs: dict
    availability: str = "in_stock"
    image_url: str | None = None
    image_source: str | None = None  # "illustration" (generic, not a photo) | "licensed_photo" | None
    source: str


class ProductSearchIn(BaseModel):
    query: str = Field(min_length=2, max_length=2000)


class ProposalCreate(BaseModel):
    agent_id: str = Field(pattern=r"^[A-Za-z0-9_\-]{3,40}$")  # agent_code
    product_id: str = Field(min_length=1, max_length=32)
    request_text: str = Field(default="", max_length=2000)
    rationale: str = Field(default="", max_length=2000)


class ProposalAmend(BaseModel):
    """No fields: an amended proposal is re-priced from the catalog. Client-supplied amounts or merchants are rejected (422)."""
    model_config = ConfigDict(extra="forbid")


class EvaluationCreate(BaseModel):
    proposal_id: str


class RiskOut(ORM):
    score: int
    level: str
    signals: list
    ai_signals: list
    ai_used: bool
    score_basis: str = "legacy"            # "deterministic" only if explicitly recorded; everything else (incl. NULL) is "legacy"
    advisory_points_on_file: int = 0       # legacy only: RAW points recorded on the AI remarks (Phase 1 capped what counted, so not all of it did)
    advisory_points_max_included: int = 0  # legacy only: the most the AI could have added to the stored score = min(raw on file, Phase 1 cap of 15)

    @field_validator("score_basis", mode="before")
    @classmethod
    def _basis(cls, v):
        return "deterministic" if v == "deterministic" else "legacy"

    @model_validator(mode="after")
    def _legacy_points(self):
        raw = 0 if self.score_basis == "deterministic" else provenance.raw_points(self.ai_signals)
        self.advisory_points_on_file = raw
        self.advisory_points_max_included = min(provenance.LEGACY_AI_CAP, raw)
        return self


class ProposalOut(BaseModel):
    id: str
    payment_order_status: str | None = None
    agent_id: str  # public agent code
    agent_name: str
    product_id: str
    product_name: str
    merchant: str
    category: str
    amount: Decimal
    currency: str
    state: str
    decision: str | None
    decision_explanation: dict
    risk: RiskOut | None
    request_text: str
    rationale: str
    created_at: datetime
    governance: dict | None = None  # deterministic explanation + budget view + separate advisory section (single-proposal responses only)


class ApprovalOut(BaseModel):
    id: str
    proposal_id: str
    status: str
    kind: str
    reason: str
    amount: Decimal
    currency: str
    merchant: str
    product_name: str
    product_id: str
    image_url: str | None = None
    image_source: str | None = None
    agent_id: str
    agent_name: str
    agent_trust_score: int | None
    policy_evaluation: dict
    risk: RiskOut | None
    expires_at: datetime
    created_at: datetime
    governance: dict | None = None


class ApprovalDecisionIn(BaseModel):
    decision: Literal["approve", "reject"]


class CreateOrderIn(BaseModel):
    proposal_id: str = Field(min_length=1, max_length=32)  # NOTE: no amount field: amount comes from the DB


class CaptureIn(BaseModel):
    paypal_order_id: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9\-_]+$")
