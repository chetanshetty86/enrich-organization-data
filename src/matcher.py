"""Fill logic with guardrails. Two rules that matter for a Chambers-grade dataset.

  1. Fill only cells that are empty. Never overwrite a value the input provided.
  2. Cross-check the cells that ARE present against the source. If they disagree
     (e.g. input says Rome, website says Milan), do NOT fill from that source —
     flag the row for human review instead of silently importing a wrong place.

Every filled cell records where it came from (provenance) and a confidence, so a
reviewer can tell given-vs-inferred at a glance.
"""

from collections.abc import Iterable
from typing import Any

from rapidfuzz import fuzz

from .config import (
    ADDRESS_FIELDS,
    COL_CITY,
    COL_COUNTRY,
    COL_STATE,
    is_missing_text,
)


def is_empty(v: Any) -> bool:
    """Return True if the value is considered empty.

    Delegates to the shared vocabulary in config so the filler and the cleaning
    pass cannot drift apart. This function previously carried its own six-entry
    list that omitted "Undefined", which meant 123,664 placeholder cities and
    countries were treated as real values on a raw workbook.
    """
    if v is None:
        return True
    return is_missing_text(str(v))


def norm(v: Any) -> str:
    """Normalize a value to a lowercase, whitespace-normalized string."""
    return " ".join(str(v).strip().lower().split()) if v is not None else ""


def missing_fields(row: dict[str, Any], fields: Iterable[str]) -> list[str]:
    """Return a list of fields that are missing (empty) in the given row."""
    return [f for f in fields if is_empty(row.get(f))]


def _agrees(present_val: Any, source_val: Any, threshold: int) -> bool:
    """True if a present cell is consistent with the source's value."""
    if source_val is None or is_empty(source_val):
        return True  # source silent -> no conflict
    a, b = norm(present_val), norm(source_val)
    if not a or not b:
        return True
    if a in b or b in a:
        return True
    return bool(fuzz.token_set_ratio(a, b) >= threshold)


def apply_candidate(
    row: dict[str, Any],
    candidate: dict[str, Any],
    source: str,
    threshold: int,
) -> tuple[list[str], list[str]]:
    """Fill missing ADDRESS_FIELDS from candidate, guarded by consistency checks.

    on the anchor cells (city/country/state) that ARE present.

    Returns (filled_fields, conflicts). Mutates row in place.
    """
    if not candidate:
        return [], []

    # Consistency gate: compare present anchor cells to the candidate.
    conflicts: list[str] = []
    for anchor in (COL_CITY, COL_COUNTRY, COL_STATE):
        if not is_empty(row.get(anchor)) and not _agrees(
            row[anchor], candidate.get(anchor), threshold
        ):
            conflicts.append(anchor)

    # If a hard anchor (city or country) conflicts, distrust this source entirely.
    hard_conflict = any(c in (COL_CITY, COL_COUNTRY) for c in conflicts)
    if hard_conflict:
        return [], conflicts

    filled: list[str] = []
    for f in ADDRESS_FIELDS:
        if is_empty(row.get(f)) and not is_empty(candidate.get(f)):
            row[f] = str(candidate[f]).strip()
            filled.append(f)
    return filled, conflicts


def score_confidence(candidate: dict[str, Any], row: dict[str, Any]) -> float:
    """0..1. Rewards geocoder importance and agreement with present city.

    Args:
        candidate: Candidate data with confidence and city fields.
        row: The current row data.

    Returns:
        A float confidence score between 0 and 1.
    """
    base = float(candidate.get("confidence", 0.0) or 0.0)
    if not is_empty(row.get(COL_CITY)) and candidate.get("city"):
        if _agrees(row[COL_CITY], candidate["city"], 80):
            base = max(base, 0.5)
        else:
            base = min(base, 0.2)
    return round(min(base, 1.0), 3)
