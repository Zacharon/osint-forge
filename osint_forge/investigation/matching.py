"""Entity matching with explicit uncertainty.

Rules that defend against false attribution:

* Two different registry identifiers mean two different organizations, however
  alike the names are (band ``distinct``).
* A name, even an exact one, never yields ``same``. Without a shared registry
  identifier the best possible band is ``possible``, which requires human review
  and is never traversed by path search.
* A shared registry identifier with a very different name is a ``conflict``
  (likely a typo or a bad extraction), also routed to review.
"""

from __future__ import annotations

import re
from typing import Any

LEGAL_SUFFIXES = {"corporation", "corp", "company", "co", "inc", "incorporated", "ltd", "limited", "llc", "plc"}
POSSIBLE_THRESHOLD = 0.6


def normalize_name(name: str) -> str:
    tokens = re.findall(r"[a-z0-9]+", (name or "").lower())
    kept = [token for token in tokens if token not in LEGAL_SUFFIXES]
    return " ".join(kept or tokens)


def _trigrams(text: str) -> set[str]:
    padded = f"  {text} "
    return {padded[i : i + 3] for i in range(len(padded) - 2)}


def name_similarity(left: str, right: str) -> float:
    a, b = normalize_name(left), normalize_name(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ta, tb = _trigrams(a), _trigrams(b)
    return len(ta & tb) / len(ta | tb)


def match_mention(mention: dict[str, Any], entity: dict[str, Any]) -> dict[str, Any]:
    """Compare one mention with one known entity; returns band, score and reasons."""

    similarity = round(name_similarity(str(mention.get("name", "")), str(entity.get("name", ""))), 3)
    reasons: list[str] = [f"name_similarity={similarity}"]
    mention_reg = mention.get("registry_id")
    entity_reg = entity.get("registry_id")

    if mention_reg and entity_reg:
        if mention_reg != entity_reg:
            reasons.append("registry_mismatch")
            return {"entity_id": entity["entity_id"], "band": "distinct", "score": 0.0, "reasons": reasons}
        if similarity < 0.5:
            reasons.append("registry_match_name_conflict")
            return {"entity_id": entity["entity_id"], "band": "conflict", "score": 0.5, "reasons": reasons}
        reasons.append("registry_match")
        return {"entity_id": entity["entity_id"], "band": "same", "score": 0.99, "reasons": reasons}

    reasons.append("no_shared_registry_id")
    jurisdiction = mention.get("jurisdiction")
    score = 0.9 * similarity
    if jurisdiction and entity.get("jurisdiction") and jurisdiction != entity.get("jurisdiction"):
        reasons.append("jurisdiction_mismatch")
        score *= 0.5
    score = round(score, 3)
    band = "possible" if score >= POSSIBLE_THRESHOLD * 0.9 else "no_match"
    return {"entity_id": entity["entity_id"], "band": band, "score": score, "reasons": reasons}


def rank_candidates(mention: dict[str, Any], entities: list[dict[str, Any]]) -> list[dict[str, Any]]:
    results = [match_mention(mention, entity) for entity in entities]
    results = [r for r in results if r["band"] != "no_match"]
    results.sort(key=lambda r: (-r["score"], r["entity_id"]))
    return results


def resolve_mention(mention: dict[str, Any], entities: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve a mention to at most one entity, or explain why it cannot be."""

    candidates = rank_candidates(mention, entities)
    same = [c for c in candidates if c["band"] == "same"]
    if len(same) == 1:
        return {"resolved": same[0]["entity_id"], "band": "same", "candidates": candidates}
    possible = [c for c in candidates if c["band"] in {"possible", "conflict"}]
    if possible:
        return {"resolved": None, "band": "possible", "candidates": possible}
    return {"resolved": None, "band": "unknown", "candidates": []}
