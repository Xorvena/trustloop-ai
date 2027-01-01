/** Order statuses where money may have moved: show these, and never offer to pay again. */
export const UNRESOLVED: Record<string, string> = {
  CAPTURING: "Processing payment",
  UNKNOWN: "Awaiting confirmation",
  MISMATCH: "Needs review",
};
export const unresolvedLabel = (status?: string | null): string | null => (status ? UNRESOLVED[status] ?? null : null);
