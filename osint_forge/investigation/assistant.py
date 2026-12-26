"""Deterministic question pipeline: resolve -> search -> assess -> compose.

Each step takes JSON-serializable inputs and returns JSON-serializable output so
the job runner can checkpoint it and resume after a crash without repeating
completed work. No step calls a model or the network.
"""

from __future__ import annotations

from typing import Any

from osint_forge.analytics.source_ancestry import analyze_source_ancestry
from osint_forge.provenance import stable_hash

from .graph import CaseGraph
from .matching import resolve_mention
from .model import DEFAULT_MAX_EXPANSIONS, MAX_DEPTH_CAP, MAX_EXPANSIONS_CAP, QUESTION_KINDS, InvalidRequest

SCOPE_NOTE = (
    "Analyst aid over a fictional, fixture-only case. Findings describe recorded evidence, "
    "not ground truth; positive attributions stay drafts until a human reviewer approves them."
)
POSITIVE = {"supported", "supported_with_conflicts", "unverified_claim", "possible_match"}
# Bump when a rule change can alter findings for the same evidence; replay refuses to compare across versions.
ENGINE_VERSION = "3"


def validate_question(question: Any) -> dict[str, Any]:
    if not isinstance(question, dict):
        raise InvalidRequest("question must be an object")
    kind = question.get("kind")
    if not isinstance(kind, str) or kind not in QUESTION_KINDS:
        raise InvalidRequest(f"unsupported question kind: {kind!r}; allowed: {sorted(QUESTION_KINDS)}")
    if kind == "funds_path":
        depth = question.get("max_depth", 4)
        expansions = question.get("max_expansions", DEFAULT_MAX_EXPANSIONS)
        if not isinstance(depth, int) or not 1 <= depth <= MAX_DEPTH_CAP:
            raise InvalidRequest(f"max_depth must be an integer within 1..{MAX_DEPTH_CAP}")
        if not isinstance(expansions, int) or not 1 <= expansions <= MAX_EXPANSIONS_CAP:
            raise InvalidRequest(f"max_expansions must be an integer within 1..{MAX_EXPANSIONS_CAP}")
        for side in ("from", "to"):
            if not isinstance(question.get(side), dict):
                raise InvalidRequest(f"funds_path needs a '{side}' endpoint")
    elif kind == "outflows" and not isinstance(question.get("entity"), dict):
        raise InvalidRequest("outflows needs an 'entity' endpoint")
    elif kind == "resolve_mention" and not isinstance(question.get("assertion_id"), str):
        raise InvalidRequest("resolve_mention needs an 'assertion_id'")
    return question


# ---------------------------------------------------------------- steps
def step_resolve(graph: CaseGraph, question: dict[str, Any]) -> dict[str, Any]:
    kind = question["kind"]
    if kind == "funds_path":
        return {"from": graph.resolve_endpoint(question["from"]), "to": graph.resolve_endpoint(question["to"])}
    if kind == "outflows":
        return {"entity": graph.resolve_endpoint(question["entity"])}
    assertion = graph.accepted.get(question["assertion_id"])
    if assertion is None or assertion["type"] != "mention":
        return {"mention": None, "reason": graph.rejected.get(question["assertion_id"], "unknown_mention")}
    return {"mention": resolve_mention(assertion["mention"], list(graph.entities.values()))}


def step_search(graph: CaseGraph, question: dict[str, Any], resolved: dict[str, Any]) -> dict[str, Any]:
    if question["kind"] == "funds_path":
        start, end = resolved["from"].get("resolved"), resolved["to"].get("resolved")
        if not start or not end:
            return {"skipped": "unresolved_endpoint"}
        if start == end:
            return {"skipped": "same_entity"}
        starts, targets = graph.accounts_of(start), graph.accounts_of(end)
        if not starts or not targets:
            return {"skipped": "no_accounts_for_entity", "starts": starts, "targets": targets}
        result = graph.search_paths(
            starts,
            targets,
            max_depth=question.get("max_depth", 4),
            max_expansions=question.get("max_expansions", DEFAULT_MAX_EXPANSIONS),
        )
        return {**result, "starts": starts, "targets": targets}
    if question["kind"] == "outflows":
        entity = resolved["entity"].get("resolved")
        if not entity:
            return {"skipped": "unresolved_endpoint"}
        accounts = graph.accounts_of(entity)
        outgoing = {a: sorted(graph.out_edges.get(a, {})) for a in accounts}
        return {"accounts": accounts, "outgoing": outgoing}
    return {}


def _independent_count(graph: CaseGraph, source_ids: list[str]) -> int:
    items = [
        {
            "id": sid,
            "text": graph.sources[sid]["text"],
            "domain": graph.sources[sid].get("domain", "unknown"),
            "publisher": graph.sources[sid].get("publisher", "unknown"),
            "publication_timestamp": graph.sources[sid].get("published_at"),
            "primary_source_id": graph.sources[sid].get("primary_source_id"),
        }
        for sid in sorted(set(source_ids))
    ]
    if not items:
        return 0
    # Ancestry links copies and reports that share a primary; a report and the cited primary itself
    # are linked here, so a primary and its derivatives count once.
    parent = {item["id"]: item["id"] for item in items}

    def find(node: str) -> str:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for cluster in analyze_source_ancestry(items)["source_clusters"]:
        first = cluster["item_ids"][0]
        for other in cluster["item_ids"][1:]:
            parent[find(other)] = find(first)
    for item in items:
        primary = item.get("primary_source_id")
        if primary in parent:
            parent[find(item["id"])] = find(primary)
    return len({find(node) for node in parent})


def _dates_conflict(dates: list[str]) -> bool:
    for i, left in enumerate(dates):
        for right in dates[i + 1 :]:
            if not (left.startswith(right) or right.startswith(left)):
                return True
    return False


def _edge_confidence(reliability: float, independent: int, conflicted: bool) -> float:
    score = reliability * (0.75 + 0.1 * min(max(independent - 1, 0), 2))
    if conflicted:
        score -= 0.15
    return round(max(0.0, min(1.0, score)), 3)


def _claims_between(graph: CaseGraph, from_entity: str, to_entity: str) -> tuple[list[str], list[str]]:
    """Return (resolved claim ids, unverified claim ids) for an entity pair."""

    resolved, unverified = [], []
    for claim in graph.entity_claims:
        fr, to = claim["from"], claim["to"]
        if fr.get("resolved") == from_entity and to.get("resolved") == to_entity:
            resolved.append(claim["assertion_id"])
            continue
        from_ids = {c["entity_id"] for c in fr.get("candidates", []) if c["band"] in {"same", "possible", "conflict"}}
        to_ids = {c["entity_id"] for c in to.get("candidates", []) if c["band"] in {"same", "possible", "conflict"}}
        if from_entity in from_ids and to_entity in to_ids:
            unverified.append(claim["assertion_id"])
    return resolved, unverified


def step_assess(graph: CaseGraph, question: dict[str, Any], resolved: dict[str, Any], search: dict[str, Any]) -> dict[str, Any]:
    if question["kind"] != "funds_path":
        return {}
    start, end = resolved["from"].get("resolved"), resolved["to"].get("resolved")
    if not start or not end:
        return {"edges": [], "unverified_claims": []}
    _, unverified = _claims_between(graph, start, end)
    touched = set(search.get("targets", [])) | set(search.get("starts", []))
    path = search.get("path")
    if path:
        touched |= set(path)
    touched |= set(search.get("dead_ends", []))
    excluded = sorted(
        (detail for detail in graph.rejected_detail.values() if touched & set(detail["accounts"])),
        key=lambda d: d["assertion_id"],
    )
    edges: list[dict[str, Any]] = []
    if path:
        for account in path:
            holder = graph.holders.get(account)
            aid = graph.control_assertion.get(account)
            if holder and aid:
                sid = graph.accepted[aid]["citation"]["source_id"]
                edges.append({"type": "controls", "from": account, "to": holder, "assertions": [aid], "sources": [sid], "independent_sources": 1, "conflicts": [], "confidence": round(graph.source_reliability(sid), 3)})
        for left, right in zip(path, path[1:], strict=False):
            aids = list(graph.out_edges[left][right])
            holder_l, holder_r = graph.holders.get(left), graph.holders.get(right)
            if holder_l and holder_r:
                entity_level, _ = _claims_between(graph, holder_l, holder_r)
                aids += entity_level
            supports = [graph.accepted[a] for a in aids]
            sources = sorted({s["citation"]["source_id"] for s in supports})
            amounts = sorted({s["amount"] for s in supports if s.get("amount") is not None})
            dates = sorted({str(s["date"]) for s in supports if s.get("date")})
            conflicts = []
            if len(amounts) > 1:
                conflicts.append({"field": "amount", "values": amounts})
            if _dates_conflict(dates):
                conflicts.append({"field": "date", "values": dates})
            independent = _independent_count(graph, sources)
            reliability = max(graph.source_reliability(s) for s in sources)
            edges.append(
                {
                    "type": "transfer",
                    "from": left,
                    "to": right,
                    "assertions": sorted(aids),
                    "sources": sources,
                    "independent_sources": independent,
                    "amounts": amounts,
                    "dates": dates,
                    "conflicts": conflicts,
                    "confidence": _edge_confidence(reliability, independent, bool(conflicts)),
                }
            )
    return {"edges": edges, "unverified_claims": sorted(unverified), "excluded": excluded}


# ---------------------------------------------------------------- compose
def _citation(graph: CaseGraph, aid: str, relationship: str) -> dict[str, Any]:
    citation = graph.accepted[aid]["citation"]
    source = graph.sources[citation["source_id"]]
    return {
        "assertion_id": aid,
        "source_id": citation["source_id"],
        "quote": citation["quote"],
        "content_hash": source["content_hash"],
        "source_title": source.get("title") or citation["source_id"],
        "relationship": relationship,
    }


def _band(score: float) -> str:
    if score >= 0.85:
        return "very_high"
    if score >= 0.7:
        return "high"
    if score >= 0.5:
        return "medium"
    if score >= 0.25:
        return "low"
    return "very_low"


def evidence_digest(graph: CaseGraph) -> str:
    return graph.digest()


def step_compose(
    graph: CaseGraph,
    question: dict[str, Any],
    resolved: dict[str, Any],
    search: dict[str, Any],
    assessment: dict[str, Any],
) -> dict[str, Any]:
    finding: dict[str, Any] = {
        "case_id": graph.case_id,
        "question_id": question.get("question_id"),
        "kind": question["kind"],
        "status": "no_evidence",
        "reason": None,
        "answer": "",
        "path_accounts": None,
        "path_entities": None,
        "edges": [],
        "citations": [],
        "endpoint_citations": [],
        "conflict_fields": [],
        "dead_ends": [],
        "unverified_claims": [],
        "excluded_evidence": [],
        "excluded_detail": [],
        "tool_limits": {},
        "limitations": [
            "Only assertions with verbatim, hash-checked citations enter the graph.",
            "Absence of evidence in this case file is not evidence of absence.",
        ],
        "scope": SCOPE_NOTE,
        "engine_version": ENGINE_VERSION,
        "evidence_digest": evidence_digest(graph),
    }
    kind = question["kind"]
    if kind == "funds_path":
        _compose_path(graph, finding, resolved, search, assessment)
    elif kind == "outflows":
        _compose_outflows(graph, finding, resolved, search)
    else:
        _compose_mention(graph, question, finding, resolved)

    finding["citation_sources"] = sorted({c["source_id"] for c in finding["citations"]})
    finding["independent_sources"] = _finding_independence(graph, finding)
    finding["review_required"] = finding["status"] in POSITIVE
    finding["auto_merged"] = False
    return finding


def _finding_independence(graph: CaseGraph, finding: dict[str, Any]) -> int:
    """Independent sources behind the weakest supported claim; context citations never count."""

    status = finding["status"]
    if status in {"supported", "supported_with_conflicts"} and finding["kind"] == "funds_path":
        return min((e["independent_sources"] for e in finding["edges"] if e["type"] == "transfer"), default=0)
    if status == "supported" and finding["kind"] == "outflows":
        per_transfer = []
        for transfer in finding["edges"]:
            sources = [c["source_id"] for c in finding["citations"] if c["assertion_id"] == transfer["assertion_id"]]
            per_transfer.append(_independent_count(graph, sources))
        return min(per_transfer, default=0)
    if status in {"unverified_claim", "possible_match", "resolved"}:
        return _independent_count(graph, [c["source_id"] for c in finding["citations"]])
    return 0


def _compose_unresolved(finding: dict[str, Any], endpoints: list[dict[str, Any]]) -> None:
    candidates = [c for e in endpoints if e.get("band") == "name_only" for c in e.get("candidates", [])]
    if candidates:
        finding["reason"] = "endpoint_needs_registry_id"
        finding["candidates"] = candidates
        finding["answer"] = (
            "Unknown: an endpoint was given by name only. Names never start a search; confirm one of the candidate "
            "registry ids and ask again. Absence of evidence is not evidence of absence."
        )
    else:
        finding["reason"] = "unknown_entity"
        finding["answer"] = "Unknown: an endpoint is not found in this case. No conclusion is drawn; absence of evidence is not evidence of absence."
    finding["confidence"] = {"score": 0.0, "band": "very_low", "rationale": "endpoint unresolved"}


def _endpoint_citations(graph: CaseGraph, entity_ids: list[str]) -> list[dict[str, Any]]:
    out = []
    for entity_id in entity_ids:
        cite = graph.entities[entity_id]["citation"]
        out.append({"entity_id": entity_id, "source_id": cite["source_id"], "quote": cite["quote"], "content_hash": graph.sources[cite["source_id"]]["content_hash"]})
    return out


def _compose_path(graph: CaseGraph, finding: dict[str, Any], resolved: dict[str, Any], search: dict[str, Any], assessment: dict[str, Any]) -> None:
    start, end = resolved["from"].get("resolved"), resolved["to"].get("resolved")
    if not start or not end:
        _compose_unresolved(finding, [resolved["from"], resolved["to"]])
        return
    finding["endpoint_citations"] = _endpoint_citations(graph, [start, end])
    if search.get("skipped") == "same_entity":
        finding["reason"] = "same_entity"
        finding["answer"] = "Both endpoints are the same organization; there is no funds path to search. Absence of evidence is not evidence of absence."
        finding["confidence"] = {"score": 0.0, "band": "very_low", "rationale": "degenerate question"}
        return
    if search.get("skipped"):
        finding["reason"] = search["skipped"]
        finding["answer"] = "Unknown: no ledger is attributed to an endpoint, so no path can be searched. Absence of evidence is not evidence of absence."
        finding["confidence"] = {"score": 0.0, "band": "very_low", "rationale": "no accounts for endpoint"}
        return
    finding["dead_ends"] = search["dead_ends"]
    finding["tool_limits"] = {k: search[k] for k in ("max_depth", "max_expansions", "depth_limit_hit", "expansion_limit_hit", "visited", "expansions")}
    finding["unverified_claims"] = assessment["unverified_claims"]
    finding["excluded_detail"] = assessment["excluded"]
    finding["excluded_evidence"] = [d["assertion_id"] for d in assessment["excluded"]]
    path = search.get("path")
    if path:
        edges = assessment["edges"]
        conflicted = sorted({c["field"] for e in edges for c in e["conflicts"]})
        finding.update(
            {
                "status": "supported_with_conflicts" if conflicted else "supported",
                "path_accounts": path,
                "path_entities": [graph.holders.get(a) for a in path],
                "edges": edges,
                "conflict_fields": conflicted,
            }
        )
        cites = []
        for edge in edges:
            relationship = "partially_supports" if edge["conflicts"] else "supports"
            cites += [_citation(graph, aid, relationship) for aid in edge["assertions"]]
        finding["citations"] = sorted(cites, key=lambda c: (c["assertion_id"], c["source_id"]))
        weakest = min(edges, key=lambda e: e["confidence"])
        score = weakest["confidence"]
        finding["confidence"] = {"score": score, "band": _band(score), "rationale": f"weakest link {weakest['from']}->{weakest['to']} ({weakest['type']})"}
        hops = len(path) - 1
        finding["answer"] = (
            f"Recorded evidence shows a {hops}-hop ledger path {' -> '.join(path)}."
            + (f" Sources disagree on: {', '.join(conflicted)}." if conflicted else "")
            + " Draft finding: requires human review before it is treated as confirmed."
        )
        return
    if search["depth_limit_hit"] or search["expansion_limit_hit"]:
        finding["status"] = "limit_reached"
        finding["reason"] = "depth_limit" if search["depth_limit_hit"] else "expansion_limit"
        finding["answer"] = "Inconclusive: the search stopped at a tool limit before exhausting the graph. Raise the limit within its cap or narrow the question."
        finding["confidence"] = {"score": 0.0, "band": "very_low", "rationale": "search truncated"}
        return
    if assessment["unverified_claims"]:
        finding["status"] = "unverified_claim"
        finding["reason"] = "claim_without_ledger_path"
        finding["citations"] = [_citation(graph, aid, "needs_review") for aid in assessment["unverified_claims"]]
        worst = max(graph.source_reliability(c["source_id"]) for c in finding["citations"])
        score = round(worst * 0.5, 3)
        finding["confidence"] = {"score": score, "band": _band(score), "rationale": "only unresolved-name claims; no ledger path in recorded evidence"}
        finding["answer"] = (
            "No ledger path was found after an exhaustive search. A claim exists, but its organization names "
            "match more than one registry entity or lack a registry id, so it is not attributed. Needs human review."
        )
        return
    finding["reason"] = "no_recorded_path"
    finding["answer"] = "No ledger path was found after an exhaustive search of recorded evidence. Absence of evidence is not evidence of absence."
    finding["confidence"] = {"score": 0.0, "band": "very_low", "rationale": "no path in recorded evidence"}


def _compose_outflows(graph: CaseGraph, finding: dict[str, Any], resolved: dict[str, Any], search: dict[str, Any]) -> None:
    entity = resolved["entity"].get("resolved")
    if not entity:
        _compose_unresolved(finding, [resolved["entity"]])
        return
    finding["endpoint_citations"] = _endpoint_citations(graph, [entity])
    cites = [_citation(graph, graph.control_assertion[a], "contextualizes") for a in search["accounts"]]
    transfers = []
    for account, targets in search["outgoing"].items():
        for target in targets:
            for aid in graph.out_edges[account][target]:
                transfers.append({"from": account, "to": target, "assertion_id": aid})
                cites.append(_citation(graph, aid, "supports"))
    finding["citations"] = sorted(cites, key=lambda c: (c["assertion_id"], c["source_id"]))
    finding["dead_ends"] = sorted(a for a, t in search["outgoing"].items() if not t)
    if transfers:
        finding["status"] = "supported"
        finding["edges"] = transfers
        finding["answer"] = f"{len(transfers)} recorded outgoing transfer(s). Draft: requires human review."
        finding["confidence"] = {"score": 0.6, "band": "medium", "rationale": "ledger assertions with verified citations"}
    else:
        finding["reason"] = "no_outgoing_transfers" if search["accounts"] else "no_accounts_for_entity"
        finding["answer"] = "No outgoing transfers are recorded for this organization's ledgers (dead end). Absence of evidence is not evidence of absence."
        finding["confidence"] = {"score": 0.0, "band": "very_low", "rationale": "no outgoing transfers recorded"}


def _compose_mention(graph: CaseGraph, question: dict[str, Any], finding: dict[str, Any], resolved: dict[str, Any]) -> None:
    resolution = resolved.get("mention")
    if resolution is None:
        finding["reason"] = resolved.get("reason", "unknown_mention")
        finding["answer"] = "The mention is not an accepted assertion in this case."
        finding["confidence"] = {"score": 0.0, "band": "very_low", "rationale": "mention unavailable"}
        return
    finding["citations"] = [_citation(graph, question["assertion_id"], "needs_review")]
    finding["candidates"] = resolution["candidates"]
    if resolution["band"] == "same":
        finding["status"] = "resolved"
        finding["citations"][0]["relationship"] = "supports"
        finding["answer"] = f"Mention resolves to {resolution['resolved']} by registry identifier."
        finding["confidence"] = {"score": 0.95, "band": "very_high", "rationale": "registry identifier match"}
    elif resolution["band"] == "possible":
        finding["status"] = "possible_match"
        finding["answer"] = (
            "Possible match only: "
            + ", ".join(f"{c['entity_id']} ({c['score']})" for c in resolution["candidates"])
            + ". Not merged; a human reviewer must decide."
        )
        top = resolution["candidates"][0]["score"]
        finding["confidence"] = {"score": round(top * 0.6, 3), "band": _band(top * 0.6), "rationale": "name similarity without registry identifier"}
    else:
        finding["reason"] = "no_candidate"
        finding["answer"] = "No organization in this case resembles the mention."
        finding["confidence"] = {"score": 0.0, "band": "very_low", "rationale": "no candidate"}


def answer_question(graph: CaseGraph, question: dict[str, Any]) -> dict[str, Any]:
    """Run all steps in-process (used by replay and benchmarks)."""

    validate_question(question)
    resolved = step_resolve(graph, question)
    search = step_search(graph, question, resolved)
    assessment = step_assess(graph, question, resolved, search)
    return step_compose(graph, question, resolved, search, assessment)


def finding_hash(finding: dict[str, Any]) -> str:
    return stable_hash(finding)
