import { CheckCircle2, XCircle } from "lucide-react";
import type { Risk, RuleCheck } from "@/types";

export function PolicyChecks({ checks }: { checks?: RuleCheck[] }) {
  if (!checks?.length) return <p className="text-sm text-slate-500">No evaluation recorded.</p>;
  return (
    <ul className="space-y-1.5">
      {checks.map((c) => (
        <li key={c.rule} className="flex items-start gap-2 text-sm">
          {c.passed ? <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-ok" /> : <XCircle className="mt-0.5 h-4 w-4 shrink-0 text-bad" />}
          <span className="text-slate-300"><span className="font-mono text-xs text-slate-500">{c.rule}</span> — {c.detail}</span>
        </li>
      ))}
    </ul>
  );
}

export function RiskSummary({ risk }: { risk: Risk | null }) {
  if (!risk) return null;
  return (
    <div className="text-sm">
      <p className="text-slate-300">Deterministic risk score <span className="font-semibold text-strong">{risk.score}/100</span> ({risk.level}). <span className="text-slate-500">Heuristic, not fraud detection.</span></p>
      {risk.signals.length > 0 && <ul className="mt-1 list-disc space-y-0.5 pl-5 text-slate-400">{risk.signals.map((s, i) => <li key={i}>{s.detail || s.code} <span className="text-slate-600">[rule, +{s.points}]</span></li>)}</ul>}
      {risk.ai_signals.length > 0 && (
        <div className="mt-2 rounded-lg border border-dashed border-slate-600 p-2">
          <p className="text-xs font-medium text-slate-400">AI advisory remarks: not part of the score or the decision</p>
          <ul className="mt-1 list-disc space-y-0.5 pl-5 text-slate-400">{risk.ai_signals.map((s, i) => <li key={i}>{s.detail || s.code}</li>)}</ul>
        </div>)}
    </div>
  );
}
