import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Approval, Governance } from "@/types";

const calls: { path: string; method?: string; body?: unknown }[] = [];
let approvals: unknown[] = [];
let budget: unknown = {};
let policies: unknown[] = [];
vi.mock("@/lib/api", () => ({
  ApiError: class extends Error {},
  auth: { get: () => "t", set: () => {}, clear: () => {} },
  api: vi.fn(async (path: string, init: { method?: string; body?: unknown } = {}) => {
    calls.push({ path, ...init });
    if (path === "/api/approvals/pending") return approvals;
    if (path === "/api/budget") return budget;
    if (path === "/api/policies" && !init.method) return policies;
    if (path === "/api/merchants") return { approved_merchants: ["ElectroHub"] };
    return {};
  }),
}));
import Approvals from "@/app/(app)/approvals/page";
import Policies from "@/app/(app)/policies/page";
import { RiskSummary } from "@/components/shared/Checks";
import { GovernancePanel } from "@/components/shared/Governance";
import { BudgetPanel } from "@/components/shopping/BudgetPanel";

const lim = (limit: string, used: string, remaining: string) => ({ limit, used, remaining });
const gov = (over: Partial<Governance> = {}): Governance => ({
  decision: "REVIEW", state: "PENDING_APPROVAL", decided_by: "deterministic_policy_engine", summary: "Needs review",
  rules: [{ rule: "merchant_allowlist", passed: false, severity: "REVIEW", detail: "Merchant X is not on your approved list." }, { rule: "daily_limit", passed: true, severity: "BLOCK", detail: "fits the 24 h limit" }],
  why_not_auto_approved: ["Merchant X is not on your approved list."],
  risk: { score: 35, level: "medium", signals: [{ code: "unapproved_merchant", points: 20, detail: "Merchant is not on your approved list.", source: "rule" }], review_threshold: 60, block_threshold: 90, source: "deterministic", score_basis: "deterministic", advisory_points_on_file: 0, advisory_points_max_included: 0, note: null },
  budget: { currency: "INR", reserved: "31990.00", spent: "10000.00", committed: "41990.00", overall: lim("75000.00", "41990.00", "33010.00"), daily: lim("40000.00", "31990.00", "8010.00"), weekly: null, agent_daily: lim("20000.00", "5000.00", "15000.00"), agent_weekly: null },
  this_proposal_holds_budget: true, this_proposal_amount: "31990.00",
  policy: { id: "pol1", name: "My policy", lifecycle: "active", expires_at: "2099-01-01T00:00:00Z" },
  advisory: { source: "gemini_advisory", used: true, signals: [{ code: "x", points: 0, detail: "Unusual wording in the description", source: "gemini_advisory" }], note: "Advisory remarks from an AI model. They never change the score or the decision." },
  ...over,
});
const approval = (g: Governance | null): Approval => ({ id: "a1", proposal_id: "p1", status: "PENDING", kind: "REVIEW", reason: "Merchant X is not on your approved list.", amount: "31990.00", currency: "INR", merchant: "X",
  product_name: "Lite 13", image_url: null, image_source: null, agent_id: "AG-1", agent_name: "Laptop Agent", agent_trust_score: 70, policy_evaluation: { checks: [] }, risk: null,
  expires_at: new Date(Date.now() + 20 * 60000).toISOString(), created_at: new Date().toISOString(), governance: g });
beforeEach(() => { calls.length = 0; approvals = []; policies = []; });

describe("GovernancePanel", () => {
  it("shows the deterministic decision, risk score and thresholds, and why human approval is needed", () => {
    render(<GovernancePanel g={gov()} currency="INR" approval={{ status: "PENDING", expires_at: new Date(Date.now() + 600000).toISOString() }} />);
    expect(screen.getByText(/made by your rules, not by AI/)).toBeInTheDocument();
    expect(screen.getByText("REVIEW")).toBeInTheDocument();
    expect(screen.getByText(/Why a human decision is needed/)).toBeInTheDocument();
    expect(within(screen.getByLabelText("Deterministic risk")).getByText("35")).toBeInTheDocument();
    expect(screen.getByText(/review from 60, block from 90/)).toBeInTheDocument();
    expect(screen.getByText(/Approval pending · expires/)).toBeInTheDocument();
    expect(screen.getByText("merchant_allowlist")).toBeInTheDocument();
  });
  it("explains a block differently from a review", () => {
    render(<GovernancePanel g={gov({ decision: "BLOCKED", why_not_auto_approved: ["Amount exceeds the 24 h limit."] })} currency="INR" />);
    expect(screen.getByText(/Why it was blocked/)).toBeInTheDocument();
    expect(screen.getByText("Amount exceeds the 24 h limit.")).toBeInTheDocument();
  });
  it("shows every budget limit with reservations separated from spending", () => {
    render(<GovernancePanel g={gov()} currency="INR" />);
    const b = screen.getByLabelText("Budget");
    expect(within(b).getByText(/₹31,990\.00 reserved/)).toBeInTheDocument();
    expect(within(b).getByText(/this purchase is holding ₹31,990\.00/)).toBeInTheDocument();
    for (const l of ["Overall budget", "Daily limit (last 24 h)", "This agent, daily"]) expect(within(b).getByText(l)).toBeInTheDocument();
    expect(within(b).queryByText("Weekly limit (last 7 days)")).toBeNull();               // unset limits are not shown
    expect(within(b).getByLabelText("Daily limit (last 24 h) used")).toHaveAttribute("aria-valuenow", "80");
  });
  it("keeps Gemini advisory remarks in a separate, clearly labelled section", () => {
    render(<GovernancePanel g={gov()} currency="INR" />);
    const adv = screen.getByLabelText("AI advisory");
    expect(adv).toHaveTextContent(/not part of the decision/);
    expect(adv).toHaveTextContent("Unusual wording in the description");
    expect(within(screen.getByLabelText("Deterministic risk")).queryByText(/Unusual wording/)).toBeNull();
    expect(within(screen.getByLabelText("Decision")).queryByText(/Unusual wording/)).toBeNull();
  });
  it("says so when the AI had nothing to add or was not used", () => {
    const { rerender } = render(<GovernancePanel g={gov({ advisory: { source: "gemini_advisory", used: true, signals: [], note: "n" } })} currency="INR" />);
    expect(screen.getByText("The AI model had no remarks.")).toBeInTheDocument();
    rerender(<GovernancePanel g={gov({ advisory: { source: "gemini_advisory", used: false, signals: [], note: "n" } })} currency="INR" />);
    expect(screen.getByText("No AI remarks for this purchase.")).toBeInTheDocument();
  });
  it("does not render secrets or payment identifiers", () => {
    const { container } = render(<GovernancePanel g={gov()} currency="INR" />);
    expect(container.textContent).not.toMatch(/paypal|token|secret|binding_hash/i);
  });
});

describe("RiskSummary separation", () => {
  it("labels the score deterministic and puts AI remarks in a section that is not part of the score", () => {
    render(<RiskSummary risk={{ score: 20, level: "low", ai_used: true, score_basis: "deterministic", signals: [{ code: "r", points: 20, detail: "rule fired", source: "rule" }], ai_signals: [{ code: "a", points: 0, detail: "ai remark", source: "gemini_advisory" }] }} />);
    expect(screen.getByText(/Deterministic risk score/)).toBeInTheDocument();
    expect(screen.getByText(/not part of the score or the decision/)).toBeInTheDocument();
  });
});

const LEGACY_AI = { code: "pressure", points: 8, detail: "Urgent wording in the request", source: "gemini_advisory" };
const legacyGov = (): Governance => gov({
  decided_by: "policy_engine_with_legacy_risk_score",
  risk: { score: 38, level: "medium", signals: [{ code: "large_purchase", points: 30, detail: "Large purchase", source: "rule" }], review_threshold: 60, block_threshold: 90, source: "legacy_unverified",
          score_basis: "legacy", advisory_points_on_file: 8, advisory_points_max_included: 8, note: "Recorded before Phase 2, when AI advisory remarks could add points to this score. The AI remarks on file carry 8 raw point(s); Phase 1 capped the AI's total contribution at 15, so at most 8 of them could be part of this score." },
  advisory: { source: "gemini_advisory", used: true, signals: [LEGACY_AI], note: "This assessment predates Phase 2: its stored score may include the points shown on these AI remarks. Nothing has been recalculated or rewritten." },
});

describe("Historical (Phase 1) risk scores are never labelled deterministic", () => {
  it("GovernancePanel shows a legacy score as legacy, with the stored value and the AI points on file", () => {
    const { container } = render(<GovernancePanel g={legacyGov()} currency="INR" />);
    expect(screen.getByLabelText("Legacy risk score")).toBeInTheDocument();
    expect(screen.queryByLabelText("Deterministic risk")).toBeNull();
    expect(screen.getByText(/Risk score \(legacy, recorded before Phase 2\)/)).toBeInTheDocument();
    expect(within(screen.getByLabelText("Legacy risk score")).getByText("38")).toBeInTheDocument();          // the stored number is shown unchanged
    expect(screen.getByRole("note")).toHaveTextContent(/8 raw point\(s\).*at most 8/);
    expect(screen.getByText(/the stored risk score predates Phase 2/)).toBeInTheDocument();
    expect(screen.queryByText(/not by AI/)).toBeNull();
    expect(screen.getByLabelText("AI advisory")).toHaveTextContent(/recorded before Phase 2/);
    expect(screen.getByLabelText("AI advisory")).toHaveTextContent("(+8 on file)");
    expect(container.textContent).not.toMatch(/Risk score \(deterministic\)/);
  });
  it("a risk object with no score_basis (older backend) or an unknown one is treated as legacy", () => {
    for (const basis of [undefined, "legacy", "something-else"]) {
      const g = gov(); g.risk = { ...g.risk, score_basis: basis as never };
      const { container, unmount } = render(<GovernancePanel g={g} currency="INR" />);
      expect(container.textContent).not.toMatch(/Risk score \(deterministic\)/);
      unmount();
      const { container: c2, unmount: u2 } = render(<RiskSummary risk={{ score: 12, level: "low", ai_used: false, signals: [], ai_signals: [], score_basis: basis as never }} />);
      expect(c2.textContent).not.toMatch(/Deterministic risk score/);
      expect(c2.textContent).toMatch(/Legacy risk score 12\/100/);
      u2();
    }
  });
  it("RiskSummary: a legacy score lists its AI remarks as part of what was stored, not as 'not part of the score'", () => {
    render(<RiskSummary risk={{ score: 38, level: "medium", ai_used: true, score_basis: "legacy", advisory_points_on_file: 8, advisory_points_max_included: 8, signals: [], ai_signals: [LEGACY_AI] }} />);
    expect(screen.getByText(/Legacy risk score/)).toBeInTheDocument();
    expect(screen.getByText(/may include AI advisory points \(8 raw points on file, at most 8 counted\)/)).toBeInTheDocument();
    expect(screen.queryByText(/not part of the score or the decision/)).toBeNull();
    expect(screen.queryByText(/Deterministic risk score/)).toBeNull();
  });
  it("RiskSummary: with more than 15 raw AI points on file it never claims more than the Phase 1 cap could have counted", () => {
    render(<RiskSummary risk={{ score: 30, level: "medium", ai_used: true, score_basis: "legacy", advisory_points_on_file: 24, advisory_points_max_included: 15, signals: [], ai_signals: [LEGACY_AI] }} />);
    expect(screen.getByText(/\(24 raw points on file, at most 15 counted\)/)).toBeInTheDocument();
    expect(screen.queryByText(/24 counted|24 included/)).toBeNull();
  });
  it("an explicitly deterministic score keeps the deterministic label", () => {
    render(<RiskSummary risk={{ score: 20, level: "low", ai_used: false, signals: [], ai_signals: [], score_basis: "deterministic" }} />);
    expect(screen.getByText(/Deterministic risk score/)).toBeInTheDocument();
    expect(screen.queryByText(/Legacy/)).toBeNull();
  });
  it("the approvals page renders a legacy governance object without calling it deterministic", async () => {
    approvals = [approval(legacyGov())];
    render(<Approvals />);
    expect(await screen.findByTestId("governance-panel")).toBeInTheDocument();
    expect(screen.queryByText("Risk score (deterministic)")).toBeNull();
    expect(screen.getByText(/Risk score \(legacy, recorded before Phase 2\)/)).toBeInTheDocument();
  });
});

describe("Approvals page", () => {
  it("shows the governance explanation and the approval expiry for each request", async () => {
    approvals = [approval(gov())];
    render(<Approvals />);
    expect(await screen.findByTestId("governance-panel")).toBeInTheDocument();
    expect(screen.getByText(/Governance details/)).toBeInTheDocument();
    expect(screen.getAllByText(/expires/).length).toBeGreaterThan(0);
    expect(screen.getByRole("button", { name: /Approve/ })).toBeEnabled();
  });
  it("falls back to the plain checks if an older backend sends no governance object", async () => {
    approvals = [approval(null)];
    render(<Approvals />);
    expect(await screen.findByText(/No evaluation recorded/)).toBeInTheDocument();
    expect(screen.queryByTestId("governance-panel")).toBeNull();
  });
});

describe("BudgetPanel limits", () => {
  const base = { policy_active: true, currency: "INR", max_budget: "75000.00", committed: "41990.00", remaining: "33010.00", items: [] };
  it("shows reserved vs spent and the daily/weekly allowance", async () => {
    budget = { ...base, reserved: "31990.00", spent: "10000.00", limits: { overall: null, daily: lim("40000.00", "31990.00", "8010.00"), weekly: lim("60000.00", "41990.00", "18010.00") } };
    render(<BudgetPanel />);
    expect(await screen.findByText(/₹31,990\.00 reserved by pending or unpaid purchases · ₹10,000\.00 spent/)).toBeInTheDocument();
    expect(screen.getByText(/Daily limit \(24 h\):/)).toBeInTheDocument();
    expect(screen.getByText(/Weekly limit \(7 days\):/)).toBeInTheDocument();
  });
  it("warns when the policy has expired", async () => {
    budget = { ...base, policy_lifecycle: "expired" };
    render(<BudgetPanel />);
    expect(await screen.findByRole("alert")).toHaveTextContent(/policy has expired/);
  });
});

describe("Policy Builder: limits, expiry and blocklist", () => {
  const saved = { id: "p1", name: "My policy", raw_text: "", currency: "INR", max_budget: "75000.00", approval_threshold: "25000.00", approved_merchants_only: true, duplicate_purchase_check: true,
    auto_approve_enabled: true, approval_ttl_minutes: 30, is_active: true, approved_merchants: ["ElectroHub"], blocked_merchants: ["Shady Shop"], daily_limit: "40000.00", weekly_limit: null,
    expires_at: "2099-01-01T00:00:00Z", lifecycle: "active", created_at: "2026-01-01T00:00:00Z" };
  it("lists limits, expiry and blocked merchants on a saved policy", async () => {
    policies = [saved];
    render(<Policies />);
    expect(await screen.findByText(/daily limit ₹40,000\.00/)).toBeInTheDocument();
    expect(screen.getByText(/blocked: Shady Shop/)).toBeInTheDocument();
  });
  it("shows an expired policy as expired", async () => {
    policies = [{ ...saved, lifecycle: "expired", expires_at: "2020-01-01T00:00:00Z" }];
    render(<Policies />);
    expect(await screen.findByText("Expired")).toBeInTheDocument();
  });
  it("PATCHes limits, blocklist and a timezone-aware expiry, and can clear them", async () => {
    policies = [saved];
    render(<Policies />);
    fireEvent.click(await screen.findByRole("button", { name: /Edit/ }));
    fireEvent.change(await screen.findByLabelText(/Weekly limit/), { target: { value: "60000" } });
    fireEvent.change(screen.getByLabelText(/Daily limit/), { target: { value: "" } });
    fireEvent.change(screen.getByLabelText(/Blocked merchants/), { target: { value: "Shady Shop, Bad Co" } });
    fireEvent.change(screen.getByLabelText(/Policy expires/), { target: { value: "2099-06-01T10:30" } });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(calls.some((c) => c.method === "PATCH")).toBe(true));
    const body = calls.find((c) => c.method === "PATCH")!.body as Record<string, unknown>;
    expect(body.weekly_limit).toBe("60000");
    expect(body.daily_limit).toBeNull();                                        // cleared => explicit null removes it server-side
    expect(body.blocked_merchants).toEqual(["Shady Shop", "Bad Co"]);
    expect(String(body.expires_at)).toMatch(/^2099-06-01T\d\d:\d\d:00\.000Z$/);  // ISO with a Z: timezone-aware
  });
  it("blocks saving contradictory input and says why", async () => {
    policies = [saved];
    render(<Policies />);
    fireEvent.click(await screen.findByRole("button", { name: /Edit/ }));
    fireEvent.change(await screen.findByLabelText(/Weekly limit/), { target: { value: "1000" } });          // below the 40,000 daily limit
    expect(screen.getByRole("alert")).toHaveTextContent(/daily limit cannot be higher than the weekly/);
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText(/Weekly limit/), { target: { value: "50000" } });
    fireEvent.change(screen.getByLabelText(/Blocked merchants/), { target: { value: "electrohub" } });       // also in the approved list
    expect(screen.getByRole("alert")).toHaveTextContent(/cannot be both approved and blocked/);
    fireEvent.change(screen.getByLabelText(/Blocked merchants/), { target: { value: "Shady" } });
    fireEvent.change(screen.getByLabelText(/Policy expires/), { target: { value: "2001-01-01T00:00" } });
    expect(screen.getByRole("alert")).toHaveTextContent(/expiry must be in the future/);
  });
});
