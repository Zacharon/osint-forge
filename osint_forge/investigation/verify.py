"""Independent finding verifier.

Deliberately imports nothing from the graph, matching or assistant modules: it
re-checks an exported finding against the original case file using only the
standard library, so a bug in the pipeline cannot also hide in its own check.

Each fact is established by one cited assertion and that assertion's own quote:

* every hop needs a cited ``transfer`` assertion for exactly that sender and
  receiver whose quote names each ledger once, sender first, with a transfer
  verb between them;
* every attributed ledger needs a cited ``controls`` assertion for exactly that
  ledger and organization whose quote names both. An intermediate ledger may be
  unattributed (``None``); both endpoints must be attributed;
* every citation must match the source and quote of the case assertion it
  names, and the quote must be verbatim in a source with the cited hash.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

POSITIVE = {"supported", "supported_with_conflicts", "unverified_claim", "possible_match"}
SUPPORT = {"supports", "partially_supports"}
VERB = re.compile(r"\b(paid|transferred|sent|funded|granted|wired|moved)\b")


def _spans(quote: str, value: str) -> list[tuple[int, int]]:
    return [m.span() for m in re.finditer(rf"(?<![A-Za-z0-9_-]){re.escape(value)}(?![A-Za-z0-9_-])", quote)]


def _directed(quote: str, sender: Any, receiver: Any) -> bool:
    if not isinstance(sender, str) or not isinstance(receiver, str) or sender == receiver:
        return False
    a, b = _spans(quote, sender), _spans(quote, receiver)
    return len(a) == 1 and len(b) == 1 and a[0][1] <= b[0][0] and VERB.search(quote[a[0][1] : b[0][0]]) is not None


def verify_finding(finding: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:  # noqa: C901 - over the limit before the limit existed
    # Ingest accepts some fields of the wrong type. Here they count as missing, so what cites them fails.
    texts = {s["source_id"]: s["text"] if isinstance(s.get("text"), str) else "" for s in case.get("sources", [])}
    entities = {e["entity_id"]: e for e in case.get("entities", [])}
    assertions = {a.get("assertion_id"): a for a in case.get("assertions", [])}
    problems: list[str] = []

    def check_quote(label: str, citation: dict[str, Any]) -> bool:
        sid = citation.get("source_id")
        text = texts.get(sid)
        if text is None:
            problems.append(f"{label}: unknown source {sid}")
            return False
        ok = True
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != citation.get("content_hash"):
            problems.append(f"{label}: content hash mismatch for {sid}")
            ok = False
        quote = citation.get("quote") or ""
        if len(quote) < 8 or quote not in text:
            problems.append(f"{label}: quote not found verbatim in {sid}")
            ok = False
        return ok

    citations = finding.get("citations", [])
    valid: list[tuple[dict[str, Any], dict[str, Any]]] = []  # (citation, original assertion) pairs that check out
    for index, citation in enumerate(citations):
        quote_ok = check_quote(f"citation {index}", citation)
        original = assertions.get(citation.get("assertion_id"))
        if original is None:
            problems.append(f"citation {index}: assertion {citation.get('assertion_id')} is not in the case file")
            continue
        cite = original["citation"] if isinstance(original.get("citation"), dict) else {}
        if cite.get("source_id") != citation.get("source_id") or cite.get("quote") != citation.get("quote"):
            problems.append(f"citation {index}: does not match the source and quote of assertion {citation.get('assertion_id')}")
            continue
        if quote_ok:
            valid.append((citation, original))

    for index, citation in enumerate(finding.get("endpoint_citations", [])):
        if check_quote(f"endpoint citation {index}", citation):
            entity = entities.get(citation.get("entity_id"), {})
            for field in ("name", "registry_id"):
                value = entity.get(field)
                if value and not (isinstance(value, str) and value in citation["quote"]):
                    problems.append(f"endpoint citation {index}: quote does not state the {field} of {citation.get('entity_id')}")

    def holder_established(account: str, entity_id: Any, relationships: set[str]) -> bool:
        name = (entities.get(entity_id) or {}).get("name")
        for citation, original in valid:
            if citation.get("relationship") not in relationships or original.get("type") != "controls":
                continue
            if original.get("account") == account and original.get("entity") == entity_id and name and isinstance(name, str):
                quote = original["citation"]["quote"]
                if len(_spans(quote, account)) == 1 and name in quote:
                    return True
        return False

    def hop_established(sender: str, receiver: str, assertion_id: str | None = None) -> bool:
        for citation, original in valid:
            if citation.get("relationship") not in SUPPORT or original.get("type") != "transfer":
                continue
            if assertion_id is not None and original.get("assertion_id") != assertion_id:
                continue
            if original.get("from_account") == sender and original.get("to_account") == receiver and _directed(original["citation"]["quote"], sender, receiver):
                return True
        return False

    status, kind = finding.get("status"), finding.get("kind")
    path = finding.get("path_accounts")

    if kind == "funds_path" and status in {"supported", "supported_with_conflicts"}:
        holders = finding.get("path_entities") or []
        if not path or len(path) < 2 or len(holders) != len(path):
            problems.append("supported path finding needs at least two ledgers and one holder slot per ledger")
        else:
            for left, right in zip(path, path[1:], strict=False):
                if not hop_established(left, right):
                    problems.append(f"hop {left}->{right} has no cited transfer assertion whose own quote states it")
            for position, (account, entity_id) in enumerate(zip(path, holders, strict=True)):
                endpoint = position in (0, len(path) - 1)
                if entity_id is None and not endpoint:
                    continue  # an unattributed intermediate ledger is allowed; its hops are checked above
                if entity_id is None or not holder_established(account, entity_id, SUPPORT):
                    problems.append(f"ledger {account} has no cited controls assertion establishing holder {entity_id}")
            ends = [c.get("entity_id") for c in finding.get("endpoint_citations", [])]
            if len(ends) != 2 or ends[0] != holders[0] or ends[1] != holders[-1]:
                problems.append("endpoint citations do not match the path's first and last organizations")
        if status == "supported_with_conflicts" and not finding.get("conflict_fields"):
            problems.append("conflict status without conflict fields")
    elif kind == "outflows" and status == "supported":
        if path:
            problems.append("outflow finding must not carry a path")
        ends = [c.get("entity_id") for c in finding.get("endpoint_citations", [])]
        if len(ends) != 1:
            problems.append("supported outflow needs exactly one endpoint citation")
        if not finding.get("edges"):
            problems.append("supported outflow has no transfers")
        for transfer in finding.get("edges", []):
            sender, receiver = transfer.get("from"), transfer.get("to")
            if not hop_established(sender, receiver, transfer.get("assertion_id")):
                problems.append(f"outflow {sender}->{receiver} has no cited transfer assertion whose own quote states it")
            elif ends and not holder_established(sender, ends[0], {"contextualizes", "supports"}):
                problems.append(f"outflow sender {sender} has no cited controls assertion for {ends[0]}")
    else:
        if path:
            problems.append(f"{status} finding must not carry a path")
        if status != "resolved" and any(c.get("relationship") in SUPPORT for c in citations):
            problems.append(f"{status} finding cites evidence as support")
    if status == "unverified_claim" and any(c.get("relationship") != "needs_review" for c in citations):
        problems.append("unverified claim cites evidence as anything but needs_review")
    if status in {"no_evidence", "limit_reached"} and "absence" not in (finding.get("answer", "") + " ".join(finding.get("limitations", []))).lower():
        problems.append("negative finding does not state that absence of evidence is not evidence of absence")
    if (status in POSITIVE) != bool(finding.get("review_required")):
        problems.append("review_required does not match status")
    if finding.get("auto_merged"):
        problems.append("finding claims an automatic entity merge")
    return {"ok": not problems, "problems": problems, "checked_citations": len(citations) + len(finding.get("endpoint_citations", []))}
