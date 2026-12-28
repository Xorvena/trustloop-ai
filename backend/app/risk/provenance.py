"""Provenance of a stored risk score.

Phase 1 stored scores that could include up to 15 points of Gemini advisory remarks. From Phase 2 the score is rule-based only. Rows
written before the `score_basis` column existed carry NULL: nothing in them proves which formula produced the number, so they are
reported as "legacy" (never "deterministic") and their stored score, level and decision are left exactly as they were."""
DETERMINISTIC = "deterministic"
LEGACY = "legacy"
LEGACY_AI_CAP = 15  # Phase 1 (risk.engine AI_CAP = 15): Gemini remarks could add at most this many points to a score, in total


def basis_of(row) -> str:
    """"deterministic" only when the row says so explicitly; NULL, unknown or garbage values are "legacy"."""
    return DETERMINISTIC if row is not None and getattr(row, "score_basis", None) == DETERMINISTIC else LEGACY


def raw_points(ai_signals) -> int:
    """Sum of the positive integer `points` recorded on AI remarks. Malformed entries (non-dicts, bools, strings, negatives) are ignored."""
    total = 0
    for s in (ai_signals or []):
        pts = s.get("points", 0) if isinstance(s, dict) else 0
        if isinstance(pts, int) and not isinstance(pts, bool) and pts > 0:
            total += pts
    return total


def advisory_points_on_file(row) -> int:
    """RAW points recorded on a legacy assessment's AI remarks. This is a fact about what is stored, not about the score: Phase 1 capped
    the AI's contribution, so the score did not necessarily include all of these. Always 0 for an explicitly deterministic assessment."""
    if row is None or basis_of(row) == DETERMINISTIC:
        return 0
    return raw_points(row.ai_signals)


def advisory_points_max_included(row) -> int:
    """The MOST that AI remarks could have added to a legacy assessment's stored score: the raw points on file, but never more than the
    Phase 1 cap. The exact amount that was added is not recorded, so this is an upper bound, not a measurement."""
    return min(LEGACY_AI_CAP, advisory_points_on_file(row))
