"""DETERMINISTIC financial policy engine.

Pure Python, no LLM, no I/O. Inputs are plain dataclasses so it is trivially testable.
Deliberately takes NO trust-score input: a high trust score can never loosen a rule.
It takes NO Gemini/LLM input either: the only risk input is the deterministic score from app.risk.engine.
Precedence: BLOCKED > REVIEW > REQUIRES_APPROVAL > APPROVED.

Rule precedence between levels (most restrictive wins; no rule at a lower level can loosen a higher one):
  1. hard BLOCKS: agent identity/status/currency/category/max-transaction, missing/inactive/expired policy, blocked merchant,
     overall budget, policy daily/weekly limits, agent daily/weekly limits, duplicate purchase, risk block threshold
  2. REVIEW (human approval, never auto): merchant not on the allowlist (when enforced), risk review threshold
  3. APPROVAL (human approval): amount above the approval threshold
Policy limits (user-wide) and agent limits are independent ceilings: both must hold, so an agent limit can only tighten the policy.
The merchant blocklist beats the allowlist. Missing governance information (no agent, no policy) fails closed.
"""
from dataclasses import dataclass, field, asdict
from decimal import Decimal


@dataclass(frozen=True)
class AgentFacts:
    exists: bool
    owned_by_user: bool
    status: str  # active|inactive|revoked
    max_transaction: Decimal
    currency: str
    allowed_categories: tuple[str, ...]
    daily_limit: Decimal | None = None   # per-agent rolling 24 h ceiling
    weekly_limit: Decimal | None = None  # per-agent rolling 7 day ceiling


@dataclass(frozen=True)
class PolicyFacts:
    is_active: bool
    currency: str
    max_budget: Decimal
    approval_threshold: Decimal
    approved_merchants_only: bool
    duplicate_purchase_check: bool
    auto_approve_enabled: bool = True
    risk_review_threshold: int = 60
    risk_block_threshold: int = 90
    daily_limit: Decimal | None = None    # user-wide rolling 24 h ceiling
    weekly_limit: Decimal | None = None   # user-wide rolling 7 day ceiling
    lifecycle: str = "active"             # active | expired : anything but "active" fails closed


@dataclass(frozen=True)
class ProposalFacts:
    amount: Decimal
    currency: str
    merchant: str
    category: str
    product_id: str
    state: str = "PROPOSED"


@dataclass(frozen=True)
class ContextFacts:
    committed_spend: Decimal  # budget already held by OTHER proposals in policy currency: reserved (pending/authorized/order created) + captured
    approved_merchants: frozenset[str]
    duplicate_exists: bool
    risk_score: int = 0  # DETERMINISTIC score only (never includes advisory AI signals)
    window_spend_daily: Decimal = Decimal(0)    # other proposals, all agents, rolling 24 h (reserved + captured)
    window_spend_weekly: Decimal = Decimal(0)   # other proposals, all agents, rolling 7 days
    agent_spend_daily: Decimal = Decimal(0)     # other proposals of THIS agent, rolling 24 h
    agent_spend_weekly: Decimal = Decimal(0)
    blocked_merchants: frozenset[str] = frozenset()


@dataclass
class RuleResult:
    rule: str
    passed: bool
    severity: str  # BLOCK | REVIEW | APPROVAL | INFO
    detail: str


@dataclass
class Evaluation:
    decision: str
    checks: list[RuleResult] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict:
        return {"decision": self.decision, "summary": self.summary, "checks": [asdict(c) for c in self.checks]}

    def failed(self, severity: str | None = None) -> list[RuleResult]:
        return [c for c in self.checks if not c.passed and (severity is None or c.severity == severity)]


EVALUABLE_STATES = {"PROPOSED", "EVALUATED", "PENDING_APPROVAL", "AUTHORIZED", "PAYPAL_ORDER_CREATED"}


def _norm(s: str) -> str:
    return s.strip().lower()


def evaluate(agent: AgentFacts, policy: PolicyFacts | None, proposal: ProposalFacts, ctx: ContextFacts) -> Evaluation:
    c: list[RuleResult] = []

    def add(rule: str, passed: bool, severity: str, ok: str, bad: str) -> None:
        c.append(RuleResult(rule, passed, severity, ok if passed else bad))

    # 1-3 agent identity / status / scope
    add("agent_identity", agent.exists and agent.owned_by_user, "BLOCK",
        "Agent exists and belongs to this user.", "Agent is unknown or not owned by this user.")
    add("agent_active", agent.status == "active", "BLOCK",
        "Agent is active.", f"Agent status is '{agent.status}', not active.")
    add("agent_currency_scope", _norm(agent.currency) == _norm(proposal.currency), "BLOCK",
        f"Agent currency {agent.currency} matches proposal.", f"Agent currency {agent.currency} != proposal currency {proposal.currency}.")
    # 4 category
    allowed = {_norm(x) for x in agent.allowed_categories}
    add("category_permission", _norm(proposal.category) in allowed, "BLOCK",
        f"Category '{proposal.category}' is permitted for this agent.",
        f"Category '{proposal.category}' is outside this agent's permitted categories.")
    # 5 max transaction
    add("max_transaction", proposal.amount <= agent.max_transaction, "BLOCK",
        f"Amount {proposal.amount} <= agent max transaction {agent.max_transaction}.",
        f"Amount {proposal.amount} exceeds agent max transaction {agent.max_transaction}.")
    # agent-specific rolling spending limits (independent of, and only ever stricter than, the policy's)
    for rule, limit, spent, label in (("agent_daily_limit", agent.daily_limit, ctx.agent_spend_daily, "24 h"),
                                       ("agent_weekly_limit", agent.weekly_limit, ctx.agent_spend_weekly, "7 day")):
        if limit is not None:
            room = max(limit - spent, Decimal(0))
            add(rule, proposal.amount <= room, "BLOCK",
                f"Amount {proposal.amount} fits this agent's {label} limit (limit {limit}, already used {spent}).",
                f"Amount {proposal.amount} exceeds this agent's {label} limit (limit {limit}, already used {spent}, {room} left).")
    # merchant blocklist: independent of the policy and of the allowlist; a blocked merchant is never purchasable
    if ctx.blocked_merchants:
        blocked = _norm(proposal.merchant) in {_norm(m) for m in ctx.blocked_merchants}
        add("blocked_merchant", not blocked, "BLOCK", f"Merchant '{proposal.merchant}' is not blocked.",
            f"Merchant '{proposal.merchant}' is on your blocklist; purchases from it are never allowed.")
    # 11 policy validity
    policy_ok = policy is not None and policy.is_active and policy.lifecycle == "active"
    add("policy_valid", policy_ok, "BLOCK", "An active policy applies.",
        "No active policy; refusing to spend (fail closed)." if policy is None or not policy.is_active
        else f"Policy is {policy.lifecycle}; refusing to spend (fail closed).")
    # 12 state validity
    add("state_valid", proposal.state in EVALUABLE_STATES, "BLOCK",
        f"Proposal state {proposal.state} is evaluable.", f"Proposal state {proposal.state} cannot be evaluated/executed.")

    if policy_ok:
        assert policy is not None
        add("policy_currency", _norm(policy.currency) == _norm(proposal.currency), "BLOCK",
            "Policy currency matches proposal.", f"Policy currency {policy.currency} != proposal currency {proposal.currency}.")
        # 6 budget
        remaining = policy.max_budget - ctx.committed_spend
        add("budget_remaining", proposal.amount <= remaining, "BLOCK",
            f"Amount {proposal.amount} fits remaining budget {remaining}.",
            f"Amount {proposal.amount} exceeds remaining budget {remaining} (max budget {policy.max_budget}, already committed {ctx.committed_spend}, "
            "counting pending, authorized and captured purchases).")
        # 6b policy-wide rolling windows
        for rule, limit, spent, label in (("daily_limit", policy.daily_limit, ctx.window_spend_daily, "24 h"),
                                           ("weekly_limit", policy.weekly_limit, ctx.window_spend_weekly, "7 day")):
            if limit is not None:
                room = max(limit - spent, Decimal(0))
                add(rule, proposal.amount <= room, "BLOCK",
                    f"Amount {proposal.amount} fits the {label} limit (limit {limit}, already used {spent}).",
                    f"Amount {proposal.amount} exceeds the {label} limit (limit {limit}, already used {spent}, {room} left).")
        # 8 duplicates
        if policy.duplicate_purchase_check:
            add("duplicate_purchase", not ctx.duplicate_exists, "BLOCK",
                "No duplicate purchase of this product.", "This product was already purchased or is already in flight.")
        # 7 merchant allowlist
        if policy.approved_merchants_only:
            listed = _norm(proposal.merchant) in {_norm(m) for m in ctx.approved_merchants}
            add("merchant_allowlist", listed, "REVIEW",
                f"Merchant '{proposal.merchant}' is on the allowlist.", f"Merchant '{proposal.merchant}' is not on the approved list.")
        # 10 risk signals
        add("risk_block", ctx.risk_score < policy.risk_block_threshold, "BLOCK",
            f"Risk score {ctx.risk_score} below block threshold {policy.risk_block_threshold}.",
            f"Risk score {ctx.risk_score} >= block threshold {policy.risk_block_threshold}.")
        add("risk_review", ctx.risk_score < policy.risk_review_threshold, "REVIEW",
            f"Risk score {ctx.risk_score} below review threshold {policy.risk_review_threshold}.",
            f"Risk score {ctx.risk_score} >= review threshold {policy.risk_review_threshold}.")
        # 9 approval threshold
        add("approval_threshold", proposal.amount <= policy.approval_threshold, "APPROVAL",
            f"Amount {proposal.amount} <= approval threshold {policy.approval_threshold}.",
            f"Amount {proposal.amount} > approval threshold {policy.approval_threshold}: human approval required.")

    if any(not r.passed and r.severity == "BLOCK" for r in c):
        decision = "BLOCKED"
    elif any(not r.passed and r.severity == "REVIEW" for r in c):
        decision = "REVIEW"
    elif any(not r.passed and r.severity == "APPROVAL" for r in c):
        decision = "REQUIRES_APPROVAL"
    else:
        decision = "APPROVED"
    failed = [r.rule for r in c if not r.passed]
    summary = f"{decision}: all {len(c)} checks passed." if not failed else f"{decision}: failed checks -> {', '.join(failed)}."
    return Evaluation(decision=decision, checks=c, summary=summary)


def hard_blocks(ev: Evaluation) -> list[RuleResult]:
    """Rules that must hold again at approval/payment time (revalidation)."""
    return ev.failed("BLOCK")
