"""Local benchmarks and reference-answer scoring.

Numbers are local-runtime evidence for one machine and a synthetic graph; they
are not production or hosted measurements.
"""

from __future__ import annotations

import json
import platform
import random
import sys
import time
from pathlib import Path
from typing import Any

from .assistant import answer_question
from .graph import CaseGraph
from .model import Principal
from .service import InvestigationService

_COMPARED = ("status", "review_required", "citation_sources", "path_accounts", "path_entities", "conflict_fields", "dead_ends", "unverified_claims", "reason", "excluded_evidence")


def compare_to_reference(finding: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    diffs = [field for field in _COMPARED if field in expected and finding.get(field) != expected[field]]
    if "candidates" in expected and [c["entity_id"] for c in finding.get("candidates", [])] != expected["candidates"]:
        diffs.append("candidates")
    return diffs


def reference_accuracy(case: dict[str, Any]) -> dict[str, Any]:
    graph = CaseGraph.build(case)
    questions = {q["question_id"]: q for q in case["questions"]}
    details: dict[str, Any] = {}
    correct = 0
    for qid, expected in case.get("reference_answers", {}).items():
        diffs = compare_to_reference(answer_question(graph, questions[qid]), expected)
        details[qid] = diffs or "ok"
        correct += not diffs
    r_correct = 0
    for ref in case.get("retrieval_reference", []):
        rows = graph.retrieve(ref["kind"], filters=ref.get("filters"), text=ref.get("text"), limit=10)
        ids = [r["id"] for r in rows]
        ok = (sorted(ids) == sorted(ref["expected"])) if "expected" in ref else bool(ids) and ids[0] == ref["expected_top"]
        details[ref["query_id"]] = "ok" if ok else ids
        r_correct += ok
    n_q = max(1, len(case.get("reference_answers", {})))
    n_r = max(1, len(case.get("retrieval_reference", [])))
    return {"question_accuracy": round(correct / n_q, 3), "retrieval_accuracy": round(r_correct / n_r, 3), "questions": n_q, "retrieval_queries": n_r, "details": details}


def synthetic_case(organizations: int, transfers_per_org: int = 3, seed: int = 7) -> dict[str, Any]:
    """Deterministic fictional graph. Names are lower-case codes, never person-like."""

    rng = random.Random(seed)  # noqa: S311 - repeatable test data, not a secret
    sources, entities, assertions = [], [], []
    for i in range(organizations):
        code = f"{i:05d}"
        text = f"Registry line for company {code}, registry FX-{code}. Ledger ACCT-{code} is held by company {code}."
        sources.append({"source_id": f"REG-{code}", "kind": "dataset", "title": f"synthetic registry line {code}", "publisher": "synthetic registry", "domain": "registry.example", "published_at": "2026-01-01", "reliability": 0.9, "text": text})
        entities.append({"entity_id": f"ORG-{code}", "name": f"company {code}", "registry_id": f"FX-{code}", "jurisdiction": "fictland", "citation": {"source_id": f"REG-{code}", "quote": f"company {code}, registry FX-{code}"}})
        assertions.append({"assertion_id": f"CTL-{code}", "type": "controls", "account": f"ACCT-{code}", "entity": f"ORG-{code}", "citation": {"source_id": f"REG-{code}", "quote": f"Ledger ACCT-{code} is held by company {code}"}})
    n = 0
    for i in range(organizations):
        for _ in range(transfers_per_org):
            j = rng.randrange(organizations)
            if j == i:
                continue
            n += 1
            tid = f"{n:07d}"
            amount = rng.randrange(1, 500) * 100
            quote = f"On 2026-02-01 ledger ACCT-{i:05d} paid {amount} units to ledger ACCT-{j:05d}"
            sources.append({"source_id": f"TX-{tid}", "kind": "document", "title": f"synthetic ledger line {tid}", "publisher": f"publisher {i % 50}", "domain": f"pub{i % 50}.example", "published_at": "2026-02-01", "reliability": 0.7, "text": f"{quote}."})
            assertions.append({"assertion_id": f"T-{tid}", "type": "transfer", "from_account": f"ACCT-{i:05d}", "to_account": f"ACCT-{j:05d}", "amount": amount, "date": "2026-02-01", "citation": {"source_id": f"TX-{tid}", "quote": quote}})
    return {"case_id": f"SYN-{organizations}", "title": "synthetic benchmark case", "sources": sources, "entities": entities, "assertions": assertions}


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return round(ordered[index], 3)


def run_benchmark(sizes: list[int], queries: int = 100, work_dir: str | Path | None = None, seed: int = 11) -> dict[str, Any]:
    from tempfile import TemporaryDirectory

    human = Principal(kind="human", actor_id="bench")
    results = []
    with TemporaryDirectory() as tmp:
        base = Path(work_dir) if work_dir else Path(tmp)
        for size in sizes:
            case = synthetic_case(size)
            db = base / f"bench-{size}.db"
            if db.exists():
                db.unlink()
            svc = InvestigationService(db, sleep=lambda _s: None)
            try:
                started = time.perf_counter()
                svc.ingest_case(human, case)
                graph = svc._graph(case["case_id"])
                ingest_seconds = time.perf_counter() - started
                rng = random.Random(seed)  # noqa: S311 - repeatable test data, not a secret
                path_ms, answer_ms, retrieval_ms, statuses = [], [], [], {}
                by_status: dict[str, list[float]] = {}
                for _ in range(queries):
                    a, b = rng.randrange(size), rng.randrange(size)
                    t0 = time.perf_counter()
                    graph.search_paths([f"ACCT-{a:05d}"], [f"ACCT-{b:05d}"], max_depth=6)
                    path_ms.append((time.perf_counter() - t0) * 1000)
                    question = {"kind": "funds_path", "from": {"registry_id": f"FX-{a:05d}"}, "to": {"registry_id": f"FX-{b:05d}"}, "max_depth": 6}
                    t0 = time.perf_counter()
                    finding = answer_question(graph, question)
                    answer_ms.append((time.perf_counter() - t0) * 1000)
                    statuses[finding["status"]] = statuses.get(finding["status"], 0) + 1
                    by_status.setdefault(finding["status"], []).append(answer_ms[-1])
                    t0 = time.perf_counter()
                    graph.retrieve("transfer", filters={"from_account": f"ACCT-{a:05d}"}, limit=20)
                    retrieval_ms.append((time.perf_counter() - t0) * 1000)
                job_t0 = time.perf_counter()
                svc.ask(human, case["case_id"], {"kind": "funds_path", "from": {"registry_id": "FX-00000"}, "to": {"registry_id": f"FX-{size - 1:05d}"}, "max_depth": 6}, "bench-job")
                job_ms = (time.perf_counter() - job_t0) * 1000
            finally:
                svc.close()
            results.append(
                {
                    "organizations": size,
                    "accepted_assertions": len(graph.accepted),
                    "sources": len(graph.sources),
                    "ingest_seconds": round(ingest_seconds, 3),
                    "path_p50_ms": _pct(path_ms, 0.5),
                    "path_p95_ms": _pct(path_ms, 0.95),
                    "answer_p50_ms": _pct(answer_ms, 0.5),
                    "answer_p95_ms": _pct(answer_ms, 0.95),
                    "retrieval_p50_ms": _pct(retrieval_ms, 0.5),
                    "retrieval_p95_ms": _pct(retrieval_ms, 0.95),
                    "durable_job_ms": round(job_ms, 3),
                    "status_counts": dict(sorted(statuses.items())),
                    "answer_p50_ms_by_status": {k: _pct(v, 0.5) for k, v in sorted(by_status.items())},
                    "workload": "random (from, to) organization pairs, max_depth 6; most pairs in larger graphs are farther than 6 hops, so they end limit_reached",
                    "queries": queries,
                }
            )
    fixture = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "investigation" / "case_harbor_grants.json"
    reference = reference_accuracy(json.loads(fixture.read_text(encoding="utf-8"))) if fixture.exists() else {"question_accuracy": None}
    return {
        "evidence_class": "local runtime (synthetic data, single machine); not hosted or production",
        "environment": {"python": sys.version.split()[0], "platform": platform.platform(), "machine": platform.machine()},
        "sizes": results,
        "reference": reference,
    }
