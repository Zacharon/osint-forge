"""Operator smoke session: drives the real CLI as subprocesses on a throwaway DB.

Usage (from the repository root):
    python docs/evidence/investigative-assistant/operator_smoke.py [--out transcript.json]

Every step records the command, exit code and the fields that matter. The
script exits non-zero if any step's exit code differs from what the runbook says.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CASE = "tests/fixtures/investigation/case_harbor_grants.json"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out")
    args = parser.parse_args()
    transcript: list[dict] = []
    failures: list[str] = []

    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "smoke.db")

        def cli(label: str, expect: int, *argv: str, actor: str = "analyst-smoke") -> dict | list | None:
            cmd = [sys.executable, "-m", "osint_forge.investigation", "--db", db, "--actor-id", actor, *argv]
            proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=120)
            stream = proc.stdout if proc.stdout.strip() else proc.stderr
            try:
                payload = json.loads(stream)
            except json.JSONDecodeError:
                payload = {"raw": stream.strip()[:300]}
            transcript.append({"step": label, "argv": argv[:1], "exit": proc.returncode, "expected_exit": expect, "summary": summarize(payload)})
            if proc.returncode != expect:
                failures.append(f"{label}: exit {proc.returncode}, expected {expect}")
            return payload

        cli("ingest case (human)", 0, "ingest", "--case-file", CASE)
        q1 = cli("ask Q1", 0, "ask", "--case-file", CASE, "--question-id", "Q1", "--key", "smoke-q1")
        job, finding_hash = q1["job_id"], q1["finding_hash"]
        cli("ask Q1 again, same key", 0, "ask", "--case-file", CASE, "--question-id", "Q1", "--key", "smoke-q1")
        cli("same key, different question", 4, "ask", "--case-file", CASE, "--question-id", "Q2", "--key", "smoke-q1")
        cli("review with stale hash", 4, "review", "--job", job, "--decision", "approve", "--reason", "stale", "--finding-hash", "0" * 64)
        cli("agent tries review", 3, "agent-call", "--tool", "investigation.review", "--args", json.dumps({"job_id": job}))
        cli("agent tries deanonymize", 3, "agent-call", "--tool", "investigation.deanonymize", "--args", "{}")
        cli("independent verify", 0, "verify", "--job", job, "--case-file", CASE)
        cli("replay in fresh process", 0, "replay", "--job", job)
        cli("human approves", 0, "review", "--job", job, "--decision", "approve", "--reason", "citations checked against sources", "--finding-hash", finding_hash)
        cli("approve again", 4, "review", "--job", job, "--decision", "reject", "--reason", "again", "--finding-hash", finding_hash)
        q3 = cli("submit Q3 (queued)", 0, "submit", "--case-file", CASE, "--question-id", "Q3", "--key", "smoke-q3")
        cli("cancel queued job", 0, "cancel", "--job", q3["job_id"])
        cli("cancel finished job", 4, "cancel", "--job", q3["job_id"])
        agent_q = {"case_id": "CASE-HARBOR-001", "question": {"kind": "outflows", "entity": {"registry_id": "FX-REG-4004"}}, "idempotency_key": "agent-q4"}
        cli("agent asks Q4-style question", 0, "agent-call", "--tool", "investigation.ask", "--args", json.dumps(agent_q))
        cli("typed retrieval", 0, "retrieve", "--case-id", "CASE-HARBOR-001", "--kind", "transfer", "--filter", "from_account=ACCT-B1")
        cli("retrieval of an untyped kind", 2, "retrieve", "--case-id", "CASE-HARBOR-001", "--kind", "person")
        cli("recover orphaned jobs", 0, "recover")
        cli("receipts", 0, "receipts")
        cli("trace", 0, "trace", "--job", job)
        cli("export evidence bundle", 0, "export", "--job", job)
        email_in_db = b"tips@example.invalid" in Path(db).read_bytes()
        transcript.append({"step": "blocked source text absent from DB", "exit": 0 if not email_in_db else 1, "expected_exit": 0, "summary": {"email_bytes_found": email_in_db}})
        if email_in_db:
            failures.append("blocked source text persisted")

    report = {"evidence_class": "local runtime, real CLI subprocesses, fictional fixture", "python": sys.version.split()[0], "steps": transcript, "failures": failures}
    text = json.dumps(report, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 1 if failures else 0


def summarize(payload) -> dict:
    if isinstance(payload, list):
        return {"count": len(payload), "first": [p.get("event") or p.get("id") or p.get("outcome") for p in payload[:12]], "outcomes": sorted({p.get("outcome") for p in payload if isinstance(p, dict) and p.get("outcome")})}
    if not isinstance(payload, dict):
        return {}
    keep = {}
    for key in ("status", "replayed", "match", "ok", "error", "message", "blocked_sources", "recovered", "problems", "finding_hash"):
        if key in payload:
            keep[key] = payload[key]
    if isinstance(payload.get("finding"), dict):
        keep["finding_status"] = payload["finding"]["status"]
    if isinstance(payload.get("result"), dict):
        keep["result_status"] = payload["result"].get("status")
    if "evidence_links" in payload:
        keep["evidence_links"] = len(payload["evidence_links"])
    return keep


if __name__ == "__main__":
    raise SystemExit(main())
