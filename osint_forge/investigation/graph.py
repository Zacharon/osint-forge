"""Provenance-checked case graph built from a case file.

Every node and edge exists only because an assertion cites a source and the
quoted text is present verbatim in that source. Assertions that cite unknown,
blocked or non-matching text are rejected with a reason and never enter the
graph, so they cannot create links.
"""

from __future__ import annotations

import copy
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from osint_forge.governance.pii_sanitizer import HARD_BLOCKED_ATTRIBUTES, PIISanitizer
from osint_forge.input_files import read_json
from osint_forge.provenance import sha256_text, stable_hash

from .matching import resolve_mention
from .model import (
    DEFAULT_MAX_EXPANSIONS,
    MAX_DEPTH_CAP,
    MAX_EXPANSIONS_CAP,
    MAX_RETRIEVAL_LIMIT,
    RETRIEVAL_KINDS,
    InvalidRequest,
)

SOURCE_KINDS = {"document", "web_page", "dataset", "api_response", "runner_artifact", "operator_note", "unknown"}
ASSERTION_TYPES = {"controls", "transfer", "entity_transfer", "mention"}
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")


def load_case_file(path: str | Path) -> dict[str, Any]:
    return read_json(path, InvalidRequest)


def check_case_shape(case: Any) -> None:
    if not isinstance(case, dict):
        raise InvalidRequest("case must be an object")
    for key in ("sources", "entities", "assertions"):
        if not isinstance(case.get(key, []), list) or not all(isinstance(item, dict) for item in case.get(key, [])):
            raise InvalidRequest(f"case.{key} must be a list of objects")
    if any(not isinstance(s.get("source_id"), str) for s in case.get("sources", [])):
        raise InvalidRequest("every source needs a string source_id")
    if any(not isinstance(e.get("entity_id"), str) for e in case.get("entities", [])):
        raise InvalidRequest("every entity needs a string entity_id")
    if any(not isinstance(a.get("assertion_id"), str) for a in case.get("assertions", [])):
        raise InvalidRequest("every assertion needs a string assertion_id")


def case_hash(case: dict[str, Any]) -> str:
    return stable_hash(case)


def _require_id(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise InvalidRequest(f"invalid {what}: {value!r}")
    return value


SOURCE_FIELDS = ("source_id", "kind", "title", "publisher", "domain", "published_at", "reliability", "text", "primary_source_id")
ENTITY_FIELDS = ("entity_id", "name", "registry_id", "jurisdiction", "citation")
ASSERTION_FIELDS = ("assertion_id", "type", "account", "entity", "from_account", "to_account", "amount", "date", "from_mention", "to_mention", "mention", "citation")
MENTION_FIELDS = ("name", "registry_id", "jurisdiction")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _reason_code(value: Any) -> str:
    code = re.sub(r"[^a-z]+", "_", str(value or "").lower()).strip("_")
    return code if code in BLOCK_REASON_CODES else "pre_marked"


BLOCK_REASON_CODES = {"pre_marked", "pii_gate", "personal_email", "phone_number", "prompt_injection", "potential_private_individual"} | {
    re.sub(r"[^a-z]+", "_", attribute) for attribute in HARD_BLOCKED_ATTRIBUTES
}


def _hex_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) and _HEX64.fullmatch(value) else None


def _quote_hash(citation: dict[str, Any]) -> str | None:
    quote = citation.get("quote")
    return sha256_text(quote) if isinstance(quote, str) else _hex_or_none(citation.get("quote_sha256"))


def _pick(record: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    return {k: json.loads(json.dumps(record[k])) for k in fields if k in record}


def sanitize_case(case: dict[str, Any], sanitizer: PIISanitizer | None = None, *, scan: bool = True) -> tuple[dict[str, Any], list[str]]:  # noqa: C901 - over the limit before the limit existed
    """Return the only form of a case that is ever persisted.

    Every record is rebuilt from a per-kind field allowlist. Blocked sources keep
    id, a fixed reason code and a text hash. Citations into blocked sources, and
    quotes not found verbatim in their source, keep only a quote hash. Caller
    free text (titles, mention names, extra fields) is scanned or dropped.
    Applying this function to its own output returns the same value, so a graph
    rebuilt from SQLite matches the one built at ingest. ``scan=False`` skips
    the PII scan for input that is already this function's output.
    """

    check_case_shape(case)
    sanitizer = sanitizer or PIISanitizer(use_spacy=False)

    def unsafe(payload: Any) -> bool:
        return scan and not sanitizer.check_payload(payload).is_safe

    blocked: list[str] = []
    sources: list[dict[str, Any]] = []
    texts: dict[str, str] = {}
    for raw in case.get("sources", []):
        source = _pick(raw, SOURCE_FIELDS)
        reason = None
        if raw.get("blocked"):
            reason = _reason_code(raw.get("blocked_reason"))
        elif scan:
            result = sanitizer.check_payload({k: v for k, v in source.items() if k != "reliability"})
            if not result.is_safe:
                reason = _reason_code(result.blocked_attribute or "pii_gate")
        if reason is None:
            sources.append(source)
            if isinstance(source.get("text"), str):
                texts[source["source_id"]] = source["text"]
            continue
        text_hash = sha256_text(raw["text"]) if isinstance(raw.get("text"), str) else _hex_or_none(raw.get("text_sha256"))
        blocked.append(raw["source_id"])
        sources.append({"source_id": raw["source_id"], "blocked": True, "blocked_reason": reason, "text_sha256": text_hash})
    blocked_set = set(blocked)

    def safe_citation(citation: Any) -> Any:
        """Keep a quote only when it is verbatim in an unblocked source; otherwise keep its hash."""

        if not isinstance(citation, dict):
            return {}  # a malformed citation is stored as missing, never verbatim
        sid = citation.get("source_id")
        if not isinstance(sid, str):
            return {}
        quote = citation.get("quote")
        if sid in blocked_set:
            return {"source_id": sid, "quote_sha256": _quote_hash(citation)}
        if isinstance(quote, str) and sid in texts and quote in texts[sid]:
            return {"source_id": sid, "quote": quote}
        if isinstance(quote, str) or citation.get("quote_status") == "not_found":
            return {"source_id": sid, "quote_sha256": _quote_hash(citation), "quote_status": "not_found"}
        return {"source_id": sid}

    def slim(assertion: dict[str, Any], *, pii: bool) -> dict[str, Any]:
        keys = ("assertion_id", "type") if pii else ("assertion_id", "type", "from_account", "to_account", "account")
        out = {k: assertion[k] for k in keys if isinstance(assertion.get(k), str) and _ID.fullmatch(assertion[k])}
        if pii:
            out["pii_blocked"] = True
        citation = assertion.get("citation") if isinstance(assertion.get("citation"), dict) else {}
        out["citation"] = {"source_id": citation.get("source_id"), "quote_sha256": _quote_hash(citation)}
        if citation.get("quote_status") == "not_found" and citation.get("source_id") not in blocked_set:
            out["citation"]["quote_status"] = "not_found"
        return out

    entities: list[dict[str, Any]] = []
    for raw in case.get("entities", []):
        entity = _pick(raw, ENTITY_FIELDS)
        if raw.get("pii_blocked") or unsafe({k: v for k, v in entity.items() if k != "citation"}):
            entities.append({"entity_id": raw.get("entity_id"), "pii_blocked": True})
            continue
        if "citation" in entity:
            entity["citation"] = safe_citation(entity["citation"])
        entities.append(entity)

    assertions: list[dict[str, Any]] = []
    for raw in case.get("assertions", []):
        assertion = _pick(raw, ASSERTION_FIELDS)
        for key in ("from_mention", "to_mention", "mention"):
            if isinstance(assertion.get(key), dict):
                assertion[key] = _pick(assertion[key], MENTION_FIELDS)
        if raw.get("pii_blocked") or unsafe({k: v for k, v in assertion.items() if k != "citation"}):
            assertions.append(slim(raw, pii=True))
            continue
        citation = safe_citation(assertion.get("citation"))
        if not isinstance(citation, dict) or "quote" not in citation:
            # Blocked source or a quote that is not in its source: keep ids so the rejection stays explainable.
            assertions.append(slim({**assertion, "citation": citation if isinstance(citation, dict) else {}}, pii=False))
            continue
        assertion["citation"] = citation
        assertions.append(assertion)

    title = case.get("title", "")
    if not isinstance(title, str) or unsafe(title):
        title = ""
    # Only the fields the graph needs are persisted; questions, notes and reference answers are not.
    safe = {"case_id": case.get("case_id"), "title": title, "sources": sources, "entities": entities, "assertions": assertions}
    return safe, sorted(blocked)


@dataclass
class CaseGraph:
    case_id: str
    sources: dict[str, dict[str, Any]]
    blocked_sources: list[str]
    entities: dict[str, dict[str, Any]]
    accepted: dict[str, dict[str, Any]]
    rejected: dict[str, str]
    rejected_detail: dict[str, dict[str, Any]]
    holders: dict[str, str] = field(default_factory=dict)
    control_assertion: dict[str, str] = field(default_factory=dict)
    out_edges: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    entity_claims: list[dict[str, Any]] = field(default_factory=list)
    safe_case: dict[str, Any] = field(default_factory=dict, repr=False)
    registry_index: dict[str, list[str]] = field(default_factory=dict)
    accounts_by_holder: dict[str, list[str]] = field(default_factory=dict)
    _idf: dict[str, float] = field(default_factory=dict)
    _digest: str | None = None
    _rows: dict[str, list[dict[str, Any]]] = field(default_factory=dict, repr=False)
    _field_index: dict[tuple[str, str], dict[Any, list[dict[str, Any]]]] = field(default_factory=dict, repr=False)

    # ---- construction -------------------------------------------------
    @classmethod
    def build(cls, case: dict[str, Any], sanitizer: PIISanitizer | None = None, *, rescan: bool = True) -> CaseGraph:  # noqa: C901 - over the limit before the limit existed
        if not isinstance(case, dict):
            raise InvalidRequest("case must be an object")
        case_id = _require_id(case.get("case_id"), "case_id")
        sanitizer = sanitizer or PIISanitizer(use_spacy=False)
        safe, blocked = sanitize_case(case, sanitizer, scan=rescan)
        sources: dict[str, dict[str, Any]] = {}
        for raw in safe.get("sources", []):
            source_id = _require_id(raw.get("source_id"), "source_id")
            if source_id in sources:
                raise InvalidRequest(f"duplicate source_id: {source_id}")
            if raw.get("blocked"):
                sources[source_id] = {"source_id": source_id, "blocked": True}
                continue
            if not isinstance(raw.get("kind"), str) or raw["kind"] not in SOURCE_KINDS:
                raise InvalidRequest(f"unsupported source kind for {source_id}")
            reliability = raw.get("reliability")
            if isinstance(reliability, bool) or not isinstance(reliability, (int, float)) or not 0 <= reliability <= 1:
                raise InvalidRequest(f"reliability must be within [0, 1] for {source_id}")
            text = raw.get("text")
            if not isinstance(text, str) or not text.strip():
                raise InvalidRequest(f"source text required for {source_id}")
            primary = raw.get("primary_source_id")
            if primary is not None and not (isinstance(primary, str) and _ID.fullmatch(primary)):
                raise InvalidRequest(f"primary_source_id must be a source id string for {source_id}")
            for optional in ("title", "publisher", "domain", "published_at"):
                if optional in raw and not isinstance(raw[optional], str):
                    raise InvalidRequest(f"{optional} must be a string for {source_id}")
            sources[source_id] = {**raw, "blocked": False, "content_hash": sha256_text(text)}

        graph = cls(
            case_id=case_id,
            sources=sources,
            blocked_sources=blocked,
            entities={},
            accepted={},
            rejected={},
            rejected_detail={},
        )
        for entity in safe.get("entities", []):
            entity_id = _require_id(entity.get("entity_id"), "entity_id")
            if entity.get("pii_blocked"):
                graph.rejected[entity_id] = "entity_pii_gate"
                continue
            reason = graph._citation_problem(entity.get("citation"))
            if not reason and not _in_quote(entity["citation"]["quote"], [entity.get("name"), entity.get("registry_id")]):
                reason = "structured_fields_not_in_quote"
            if reason:
                graph.rejected[entity_id] = f"entity_{reason}"
                continue
            graph.entities[entity_id] = dict(entity)

        for assertion in safe.get("assertions", []):
            if assertion.get("pii_blocked"):
                _require_id(assertion.get("assertion_id"), "assertion_id")
                graph._reject(assertion, "pii_gate")
                continue
            graph._add_assertion(assertion)
        graph.safe_case = safe
        for entity_id, entity in sorted(graph.entities.items()):
            if entity.get("registry_id"):
                graph.registry_index.setdefault(entity["registry_id"], []).append(entity_id)
        for account, holder in sorted(graph.holders.items()):
            graph.accounts_by_holder.setdefault(holder, []).append(account)
        graph._index_text()
        return graph

    def digest(self) -> str:
        """Digest of the evidence this graph was built from (cached; the graph is immutable after build)."""

        if self._digest is None:
            self._digest = stable_hash(
                {
                    "case_id": self.case_id,
                    "sources": {sid: s.get("content_hash") for sid, s in sorted(self.sources.items())},
                    "accepted": sorted(self.accepted),
                    "rejected": dict(sorted(self.rejected.items())),
                }
            )
        return self._digest

    def _citation_problem(self, citation: Any) -> str | None:
        if not isinstance(citation, dict):
            return "missing_citation"
        source = self.sources.get(str(citation.get("source_id")))
        if source is None:
            return "unknown_source"
        if source["blocked"]:
            return "source_blocked"
        if citation.get("quote_status") == "not_found":
            return "citation_not_found"
        quote = citation.get("quote")
        if not isinstance(quote, str) or len(quote.strip()) < 8:
            return "missing_quote"
        if quote not in source["text"]:
            return "citation_not_found"
        return None

    def _fields_bound_to_quote(self, assertion: dict[str, Any]) -> bool:
        """Every structured fact the graph uses must be stated in the cited quote itself.

        A real quotation must not lend support to a different amount, date,
        direction or party than it actually states.
        """

        quote = assertion["citation"]["quote"]
        kind = assertion["type"]
        if kind == "controls":
            account = assertion.get("account")
            return isinstance(account, str) and len(_token_spans(quote, account)) == 1 and _in_quote(quote, [self.entities[assertion["entity"]].get("name")])
        if kind == "transfer":
            src, dst = assertion.get("from_account"), assertion.get("to_account")
            return (
                _in_order(quote, src, dst)
                and _amount_in_quote(quote, assertion.get("amount"))
                and _in_quote(quote, [assertion.get("date")])
            )
        if kind == "entity_transfer":
            fm, tm = assertion.get("from_mention") or {}, assertion.get("to_mention") or {}
            return (
                isinstance(fm, dict)
                and isinstance(tm, dict)
                and _in_order(quote, fm.get("name"), tm.get("name"))
                and _in_quote(quote, [fm.get("registry_id"), tm.get("registry_id"), assertion.get("date")])
                and _amount_in_quote(quote, assertion.get("amount"))
            )
        if kind == "mention":
            mention = assertion.get("mention")
            return isinstance(mention, dict) and _in_quote(quote, [mention.get("name"), mention.get("registry_id")])
        return False

    def _reject(self, assertion: dict[str, Any], reason: str) -> None:
        aid = assertion["assertion_id"]
        self.rejected[aid] = reason
        accounts = sorted({str(assertion[k]) for k in ("from_account", "to_account", "account") if assertion.get(k)})
        self.rejected_detail[aid] = {"assertion_id": aid, "reason": reason, "accounts": accounts}

    def _add_assertion(self, assertion: dict[str, Any]) -> None:
        aid = _require_id(assertion.get("assertion_id"), "assertion_id")
        if aid in self.accepted or aid in self.rejected:
            raise InvalidRequest(f"duplicate assertion_id: {aid}")
        kind = assertion.get("type")
        if not isinstance(kind, str) or kind not in ASSERTION_TYPES:
            self._reject(assertion, "unsupported_type")
            return
        reason = self._citation_problem(assertion.get("citation"))
        if reason:
            self._reject(assertion, reason)
            return
        if kind == "controls" and (not isinstance(assertion.get("entity"), str) or assertion["entity"] not in self.entities):
            self._reject(assertion, "unknown_entity")
            return
        if not self._fields_bound_to_quote(assertion):
            self._reject(assertion, "structured_fields_not_in_quote")
            return
        if kind == "controls":
            account, entity = assertion.get("account"), assertion.get("entity")
            if not isinstance(account, str):
                self._reject(assertion, "invalid_assertion")
                return
            if account in self.holders and self.holders[account] != entity:
                self._reject(assertion, "conflicting_holder")
                return
            self.holders[account] = entity
            self.control_assertion[account] = aid
        elif kind == "transfer":
            src, dst = assertion.get("from_account"), assertion.get("to_account")
            if not isinstance(src, str) or not isinstance(dst, str) or src == dst:
                self._reject(assertion, "invalid_assertion")
                return
            self.out_edges.setdefault(src, {}).setdefault(dst, []).append(aid)
            self.out_edges.setdefault(dst, {})
        elif kind == "entity_transfer":
            entities = list(self.entities.values())
            from_res = resolve_mention(assertion.get("from_mention") or {}, entities)
            to_res = resolve_mention(assertion.get("to_mention") or {}, entities)
            self.entity_claims.append({"assertion_id": aid, "from": from_res, "to": to_res})
        elif kind == "mention":
            if not isinstance(assertion.get("mention"), dict):
                self._reject(assertion, "invalid_assertion")
                return
        self.accepted[aid] = assertion

    # ---- lookups ------------------------------------------------------
    def source_reliability(self, source_id: str) -> float:
        return float(self.sources[source_id].get("reliability", 0.0))

    def accounts_of(self, entity_id: str) -> list[str]:
        return list(self.accounts_by_holder.get(entity_id, []))

    def resolve_endpoint(self, spec: Any) -> dict[str, Any]:
        """Resolve a question endpoint.

        Only a registry id resolves. A name, even a unique exact one, returns
        candidates for a person to confirm and never starts a traversal.
        """

        if not isinstance(spec, dict) or not (spec.get("registry_id") or spec.get("name")):
            raise InvalidRequest("endpoint needs registry_id or name")
        registry_id = spec.get("registry_id")
        if registry_id:
            hits = self.registry_index.get(registry_id, [])
            return {"resolved": hits[0], "band": "same"} if len(hits) == 1 else {"resolved": None, "band": "unknown"}
        resolution = resolve_mention({"name": spec["name"]}, list(self.entities.values()))
        if resolution["candidates"]:
            return {"resolved": None, "band": "name_only", "candidates": resolution["candidates"]}
        return {"resolved": None, "band": "unknown"}

    # ---- path search --------------------------------------------------
    def search_paths(
        self,
        starts: list[str],
        targets: list[str],
        *,
        max_depth: int,
        max_expansions: int = DEFAULT_MAX_EXPANSIONS,
    ) -> dict[str, Any]:
        if not 1 <= max_depth <= MAX_DEPTH_CAP:
            raise InvalidRequest(f"max_depth must be within 1..{MAX_DEPTH_CAP}")
        if not 1 <= max_expansions <= MAX_EXPANSIONS_CAP:
            raise InvalidRequest(f"max_expansions must be within 1..{MAX_EXPANSIONS_CAP}")
        target_set = set(targets)
        parents: dict[str, str | None] = {s: None for s in sorted(starts)}
        frontier = sorted(starts)
        expansions = 0
        found: list[str] = [s for s in frontier if s in target_set]
        depth = 0
        expansion_limit_hit = False
        while frontier and not found and depth < max_depth:
            next_frontier: list[str] = []
            for node in frontier:
                if expansions >= max_expansions:
                    expansion_limit_hit = True
                    break
                expansions += 1
                for neighbor in sorted(self.out_edges.get(node, {})):
                    if neighbor not in parents:
                        parents[neighbor] = node
                        next_frontier.append(neighbor)
            depth += 1
            frontier = next_frontier
            # Targets discovered before the cap still count: shallower levels were fully explored.
            found = sorted(n for n in frontier if n in target_set)
            if expansion_limit_hit:
                break
        unexplored = [n for n in frontier if self.out_edges.get(n)] if not found else []
        depth_limit_hit = bool(unexplored) and depth >= max_depth and not expansion_limit_hit
        path = None
        if found:
            node: str | None = found[0]
            path = []
            while node is not None:
                path.append(node)
                node = parents[node]
            path.reverse()
        dead_ends = sorted(n for n in parents if n not in target_set and not self.out_edges.get(n))
        return {
            "path": path,
            "visited": len(parents),
            "expansions": expansions,
            "depth_reached": depth,
            "dead_ends": dead_ends,
            "depth_limit_hit": depth_limit_hit,
            "expansion_limit_hit": expansion_limit_hit,
            "max_depth": max_depth,
            "max_expansions": max_expansions,
        }

    # ---- typed retrieval ---------------------------------------------
    def _index_text(self) -> None:
        docs = [_tokens(s["text"]) for s in self.sources.values() if not s["blocked"]]
        docs += [_tokens(e["name"]) for e in self.entities.values()]
        df: Counter[str] = Counter()
        for doc in docs:
            df.update(set(doc))
        n = max(1, len(docs))
        self._idf = {term: math.log(1 + n / count) for term, count in df.items()}

    def _text_score(self, query: str, text: str) -> float:
        q = set(_tokens(query))
        if not q:
            return 0.0
        counts = Counter(_tokens(text))
        return round(sum(self._idf.get(t, 0.0) * (1 + math.log(counts[t])) for t in q if counts[t]), 4)

    def _citations_for(self, assertion_ids: list[str]) -> list[dict[str, Any]]:
        out = []
        for aid in assertion_ids:
            citation = self.accepted[aid]["citation"]
            source = self.sources[citation["source_id"]]
            out.append({"assertion_id": aid, "source_id": citation["source_id"], "quote": citation["quote"], "content_hash": source["content_hash"]})
        return out

    def _base_rows(self, kind: str) -> list[dict[str, Any]]:
        """Rows for one kind, built once per graph (the graph is immutable after build)."""

        if kind in self._rows:
            return self._rows[kind]
        rows: list[dict[str, Any]] = []
        if kind == "source":
            for s in self.sources.values():
                if s["blocked"]:
                    continue
                rows.append({"kind": kind, "id": s["source_id"], "title": s.get("title", ""), "reliability": s["reliability"], "content_hash": s["content_hash"], "_text": s["text"], "citations": [{"source_id": s["source_id"], "content_hash": s["content_hash"]}]})
        elif kind == "organization":
            for e in self.entities.values():
                cite = e["citation"]
                rows.append({"kind": kind, "id": e["entity_id"], "name": e["name"], "registry_id": e.get("registry_id"), "jurisdiction": e.get("jurisdiction"), "_text": e["name"], "citations": [{"source_id": cite["source_id"], "quote": cite["quote"], "content_hash": self.sources[cite["source_id"]]["content_hash"]}]})
        elif kind == "account":
            accounts = set(self.holders) | set(self.out_edges)
            for account in sorted(accounts):
                aid = self.control_assertion.get(account)
                rows.append({"kind": kind, "id": account, "holder": self.holders.get(account), "_text": account, "citations": self._citations_for([aid]) if aid else []})
        else:
            types = {"transfer"} if kind == "transfer" else {"controls", "transfer", "entity_transfer", "mention"}
            for aid, a in self.accepted.items():
                if a["type"] not in types:
                    continue
                row = {k: v for k, v in a.items() if k != "citation"}
                row.update({"kind": kind, "id": aid, "_text": a["citation"]["quote"], "citations": self._citations_for([aid])})
                rows.append(row)
        rows.sort(key=lambda r: r["id"])
        self._rows[kind] = rows
        return rows

    def _indexed(self, kind: str, key: str, value: Any) -> list[dict[str, Any]] | None:
        try:
            hash(value)
        except TypeError:
            return None
        index_key = (kind, key)
        if index_key not in self._field_index:
            index: dict[Any, list[dict[str, Any]]] = {}
            for row in self._base_rows(kind):
                field_value = row.get(key)
                try:
                    index.setdefault(field_value, []).append(row)
                except TypeError:
                    continue
            self._field_index[index_key] = index
        return self._field_index[index_key].get(value, [])

    def retrieve(self, kind: str, *, filters: dict[str, Any] | None = None, text: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        if kind not in RETRIEVAL_KINDS:
            raise InvalidRequest(f"unsupported retrieval kind: {kind!r}; allowed: {sorted(RETRIEVAL_KINDS)}")
        if not isinstance(limit, int) or not 1 <= limit <= MAX_RETRIEVAL_LIMIT:
            raise InvalidRequest(f"limit must be an integer within 1..{MAX_RETRIEVAL_LIMIT}")
        filters = dict(filters or {})
        rows = self._base_rows(kind)
        remaining = dict(filters)
        for key, value in filters.items():
            hit = self._indexed(kind, key, value)
            if hit is not None:
                rows = hit
                remaining.pop(key)
                break
        rows = [r for r in rows if all(r.get(k) == v for k, v in remaining.items())]
        if text:
            scored = [(self._text_score(text, r["_text"]), r) for r in rows]
            ranked = sorted(((s, r) for s, r in scored if s > 0), key=lambda item: (-item[0], item[1]["id"]))
            out = [{**copy.deepcopy(r), "score": s} for s, r in ranked[:limit]]
        else:
            out = [copy.deepcopy(r) for r in rows[:limit]]
        for r in out:
            r.pop("_text", None)
        return out


def _in_quote(quote: str, values: list[Any]) -> bool:
    """All given (non-empty) string values appear verbatim in the quote."""

    for value in values:
        if value is None or value == "":
            continue
        if not isinstance(value, str) or value not in quote:
            return False
    return True


TRANSFER_VERB = re.compile(r"\b(paid|transferred|sent|funded|granted|wired|moved)\b")


def _in_order(quote: str, first: Any, second: Any) -> bool:
    """Sender and receiver each named exactly once, sender first, with a transfer verb between them.

    Requiring a single mention of each party stops a preface naming one party
    from flipping the direction of the clause that follows. Passive phrasing
    ("B received from A") is rejected rather than guessed.
    """

    if not isinstance(first, str) or not isinstance(second, str) or not first or not second or first == second:
        return False
    first_hits, second_hits = _token_spans(quote, first), _token_spans(quote, second)
    if len(first_hits) != 1 or len(second_hits) != 1:
        return False
    (_a_start, a_end), (b_start, _b_end) = first_hits[0], second_hits[0]
    return a_end <= b_start and TRANSFER_VERB.search(quote[a_end:b_start]) is not None


def _token_spans(quote: str, value: str) -> list[tuple[int, int]]:
    """Occurrences of ``value`` as a complete identifier (ACCT-A1 does not match inside ACCT-A10)."""

    pattern = rf"(?<![A-Za-z0-9_-]){re.escape(value)}(?![A-Za-z0-9_-])"
    return [m.span() for m in re.finditer(pattern, quote)]


def _amount_in_quote(quote: str, amount: Any) -> bool:
    """The amount appears as a complete, unsigned plain-digit token.

    120000 does not match inside 120000.75, 120,000, -120000, +120000 or 120000e3.
    """

    if amount is None:
        return True
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount < 0:
        return False
    text = str(int(amount)) if isinstance(amount, float) and amount.is_integer() else str(amount)
    return re.search(rf"(?<![\d.,+\-]){re.escape(text)}(?![\d]|[.,]\d|[eE][+\-]?\d)", quote) is not None


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", (text or "").lower())
