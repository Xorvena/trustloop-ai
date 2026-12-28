import { Ban, Bot, Gavel, ShieldCheck, Wallet } from "lucide-react";
import { PolicyChecks } from "@/components/shared/Checks";
import { Badge } from "@/components/shared/ui";
import { formatDate, formatMoney } from "@/lib/utils";
import { isDeterministic } from "@/types";
import type { Governance, LimitView } from "@/types";

const DECISION: Record<string, { tone: "green" | "amber" | "violet" | "red"; text: string }> = {
  APPROVED: { tone: "green", text: "Allowed automatically by your policy" },
  REQUIRES_APPROVAL: { tone: "violet", text: "Needs your approval (amount above your threshold)" },
  REVIEW: { tone: "amber", text: "Needs your review (a rule flagged it)" },
  BLOCKED: { tone: "red", text: "Blocked by a hard rule" },
};

function Limit({ label, v, currency }: { label: string; v: LimitView | null; currency: string }) {
  if (!v) return null;
  const used = Number(v.used), limit = Number(v.limit), pct = Math.min(100, limit > 0 ? (used / limit) * 100 : 0);
  return (
    <li className="text-sm">
      <div className="flex flex-wrap justify-between gap-1"><span className="text-slate-300">{label}</span>
        <span className="text-slate-400">{formatMoney(v.remaining, currency)} left <span className="text-slate-600">· {formatMoney(v.used, currency)} of {formatMoney(v.limit, currency)}</span></span></div>
      <div className="mt-1 h-1 rounded bg-navy-700" role="progressbar" aria-label={`${label} used`} aria-valuenow={Math.round(pct)} aria-valuemin={0} aria-valuemax={100}><div className={`h-1 rounded ${pct > 85 ? "bg-bad" : "bg-violet-500"}`} style={{ width: `${pct}%` }} /></div>
    </li>);
}

/** Explains one governance decision. Sections 1-4 are the deterministic backend decision; section 5 (AI) is advisory and visually separate. */
export function GovernancePanel({ g, currency, approval }: { g: Governance; currency: string; approval?: { status: string; expires_at: string } }) {
  const d = g.decision ? DECISION[g.decision] : undefined;
  const b = g.budget, r = g.risk;
  // A score is "deterministic" only when the server says so. Older assessments (and anything unrecognised) are shown as legacy.
  const legacy = r.score !== null && !isDeterministic(r);
  return (
    <div className="space-y-4 text-sm" data-testid="governance-panel">
      <section aria-label="Decision">
        <h3 className="mb-1 flex items-center gap-1.5 font-medium text-strong"><Gavel className="h-4 w-4 text-violet-400" />Decision <span className="text-xs font-normal text-slate-500">· {legacy ? "made by your rules; the stored risk score predates Phase 2" : "made by your rules, not by AI"}</span></h3>
        <p className="flex flex-wrap items-center gap-2">{g.decision && <Badge tone={d?.tone ?? "slate"}>{g.decision.replaceAll("_", " ")}</Badge>}<span className="text-slate-300">{d?.text}</span></p>
        {approval && <p className="mt-1 text-xs text-slate-500">Approval {approval.status.toLowerCase()} · expires {formatDate(approval.expires_at)}</p>}
        {g.policy && <p className="mt-1 text-xs text-slate-500">Policy “{g.policy.name}” · {g.policy.lifecycle}{g.policy.expires_at ? ` · expires ${formatDate(g.policy.expires_at)}` : ""}</p>}
        {g.why_not_auto_approved.length > 0 && (
          <div className="mt-2 rounded-lg bg-navy-900 p-3"><p className="mb-1 text-xs text-slate-500">{g.decision === "BLOCKED" ? "Why it was blocked" : "Why a human decision is needed"}</p>
            <ul className="list-disc space-y-0.5 pl-5 text-slate-300">{g.why_not_auto_approved.map((t, i) => <li key={i}>{t}</li>)}</ul></div>)}
      </section>

      <section aria-label={legacy ? "Legacy risk score" : "Deterministic risk"}>
        <h3 className="mb-1 flex items-center gap-1.5 font-medium text-strong"><ShieldCheck className="h-4 w-4 text-violet-400" />{legacy ? "Risk score (legacy, recorded before Phase 2)" : "Risk score (deterministic)"}</h3>
        {legacy && <p role="note" className="mb-1 rounded-lg bg-navy-900 p-2 text-xs text-amber-400">{r.note ?? "Recorded before Phase 2 and shown as stored. It may include AI advisory points, so it is not labelled deterministic."}</p>}
        <p className="text-slate-300"><span className="text-lg font-semibold text-strong">{r.score ?? "—"}</span>/100 {r.level && <span className="text-slate-500">({r.level})</span>}
          {r.review_threshold != null && <span className="text-slate-500"> · review from {r.review_threshold}, block from {r.block_threshold}</span>}</p>
        {r.signals.length > 0 ? <ul className="mt-1 list-disc space-y-0.5 pl-5 text-slate-400">{r.signals.map((s, i) => <li key={i}>{s.detail || s.code} <span className="text-slate-600">(+{s.points})</span></li>)}</ul> : <p className="text-xs text-slate-500">No risk rules fired.</p>}
      </section>

      <section aria-label="Rules applied">
        <h3 className="mb-1 flex items-center gap-1.5 font-medium text-strong"><Ban className="h-4 w-4 text-violet-400" />Rules applied</h3>
        <PolicyChecks checks={g.rules} />
      </section>

      <section aria-label="Budget">
        <h3 className="mb-1 flex items-center gap-1.5 font-medium text-strong"><Wallet className="h-4 w-4 text-violet-400" />Budget and limits <span className="text-xs font-normal text-slate-500">· as of now</span></h3>
        <p className="text-xs text-slate-500">{formatMoney(b.reserved, currency)} reserved (pending, authorized or awaiting payment) · {formatMoney(b.spent, currency)} spent (captured){g.this_proposal_holds_budget ? ` · this purchase is holding ${formatMoney(g.this_proposal_amount, currency)} of the reserved amount` : ""}</p>
        <ul className="mt-2 space-y-2">
          <Limit label="Overall budget" v={b.overall} currency={currency} />
          <Limit label="Daily limit (last 24 h)" v={b.daily} currency={currency} />
          <Limit label="Weekly limit (last 7 days)" v={b.weekly} currency={currency} />
          <Limit label="This agent, daily" v={b.agent_daily} currency={currency} />
          <Limit label="This agent, weekly" v={b.agent_weekly} currency={currency} />
        </ul>
      </section>

      <section aria-label="AI advisory" className="rounded-lg border border-dashed border-slate-600 p-3">
        <h3 className="mb-1 flex items-center gap-1.5 font-medium text-slate-300"><Bot className="h-4 w-4 text-slate-400" />AI advisory <span className="text-xs font-normal text-slate-500">· {legacy ? "recorded before Phase 2" : "not part of the decision"}</span></h3>
        {g.advisory.signals.length > 0 ? <ul className="list-disc space-y-0.5 pl-5 text-slate-400">{g.advisory.signals.map((s, i) => <li key={i}>{s.detail || s.code}{legacy && (s.points ?? 0) > 0 ? <span className="text-slate-600"> (+{s.points} on file)</span> : null}</li>)}</ul>
          : <p className="text-xs text-slate-500">{g.advisory.used ? "The AI model had no remarks." : "No AI remarks for this purchase."}</p>}
        <p className="mt-1 text-xs text-slate-500">{g.advisory.note}</p>
      </section>
    </div>
  );
}
