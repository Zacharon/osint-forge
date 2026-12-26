"""Human CLI for the investigative assistant. Prints JSON.

Exit codes: 0 ok, 1 other failure (such as a database that cannot be used), 2 invalid request, 3 denied,
4 conflict, 5 not found, 6 verification failed.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from osint_forge.input_files import parse_json

from .agent_tools import TOOL_SPECS, AgentToolAdapter
from .graph import check_case_shape, load_case_file
from .model import ActionDenied, DatabaseUnavailable, InvalidRequest, InvestigationError, NotFound, Principal, StateConflict
from .service import InvestigationService
from .verify import verify_finding

EXIT = {InvalidRequest: 2, ActionDenied: 3, StateConflict: 4, NotFound: 5}


def _refuse(exc: InvestigationError) -> int:
    """Print the reason as JSON on stderr and return the exit code."""
    print(json.dumps({"error": exc.code, "message": str(exc)}), file=sys.stderr)
    return next((code for kind, code in EXIT.items() if isinstance(exc, kind)), 1)


def _open(db: str) -> InvestigationService:
    try:
        return InvestigationService(db)
    except sqlite3.Error as exc:
        raise DatabaseUnavailable(f"cannot use database {db}: {exc}") from exc


def _arguments(tool: str, text: str) -> Any:
    try:
        return parse_json(text, "--args", InvalidRequest)
    except InvalidRequest:
        if any(spec["name"] == tool for spec in TOOL_SPECS):
            raise
        return text  # a tool that agents may not use is still denied and logged


def _above_zero(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        raise argparse.ArgumentTypeError("give whole numbers above 0")
    return value


def _sizes(text: str) -> list[int]:
    return [_above_zero(part) for part in text.split(",")]


def _filter(text: str) -> tuple[str, str]:
    key, separator, value = text.partition("=")
    if not separator:
        raise argparse.ArgumentTypeError("give each filter as key=value")
    return key, value


def _question(args: argparse.Namespace) -> tuple[str, dict]:
    case = load_case_file(args.case_file) if getattr(args, "case_file", None) else None
    fields = case if isinstance(case, dict) else {}  # ingest refuses any other shape, after the question passed its gate
    if args.question_json:
        question = parse_json(args.question_json, "--question-json", InvalidRequest)
    elif case and args.question_id:
        questions = fields.get("questions")
        if not isinstance(questions, list) or not all(isinstance(q, dict) and "question_id" in q for q in questions):
            raise InvalidRequest("the case file needs a list of questions, each with a question_id")
        matches = [q for q in questions if q["question_id"] == args.question_id]
        if not matches:
            raise InvalidRequest(f"question {args.question_id} not in case file")
        question = matches[0]
    else:
        raise InvalidRequest("give --question-json, or --case-file with --question-id")
    case_id = args.case_id or fields.get("case_id")
    if not case_id:
        raise InvalidRequest("give --case-id or --case-file")
    return case_id, question


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m osint_forge.investigation", description="Investigative assistant over fictional case files (fixture-only).")
    p.add_argument("--db", default="investigation.db")
    p.add_argument("--actor-id", default="local-analyst", help="label for the human operator; not authenticated")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("ingest", help="ingest a case file (human only)")
    s.add_argument("--case-file", required=True)

    for name in ("ask", "submit"):
        s = sub.add_parser(name, help="submit a question (ask also runs it)")
        s.add_argument("--case-file")
        s.add_argument("--case-id")
        s.add_argument("--question-id")
        s.add_argument("--question-json")
        s.add_argument("--key", required=True, help="idempotency key")

    for name in ("run", "status", "cancel", "retry", "trace", "replay", "export"):
        s = sub.add_parser(name)
        s.add_argument("--job", required=True)

    sub.add_parser("recover", help="resume running jobs whose heartbeat expired")

    s = sub.add_parser("receipts")
    s.add_argument("--job")

    s = sub.add_parser("review", help="approve or reject a finding (human only)")
    s.add_argument("--job", required=True)
    s.add_argument("--decision", choices=["approve", "reject"], required=True)
    s.add_argument("--reason", required=True)
    s.add_argument("--finding-hash", required=True, help="hash of the finding you read; stale hashes are refused")

    s = sub.add_parser("retrieve")
    s.add_argument("--case-id", required=True)
    s.add_argument("--kind", required=True)
    s.add_argument("--filter", action="append", type=_filter, default=[], help="key=value exact filter")
    s.add_argument("--text")
    s.add_argument("--limit", type=int, default=10)

    s = sub.add_parser("verify", help="independently re-check a job's finding against the original case file")
    s.add_argument("--job", required=True)
    s.add_argument("--case-file", required=True)

    s = sub.add_parser("bench")
    s.add_argument("--sizes", type=_sizes, default="200,2000,10000")
    s.add_argument("--queries", type=_above_zero, default=100)
    s.add_argument("--out")

    sub.add_parser("tools", help="print the agent tool specs")

    s = sub.add_parser("agent-call", help="invoke a documented agent tool (acts as an agent principal)")
    s.add_argument("--tool", required=True)
    s.add_argument("--args", default="{}")
    s.add_argument("--agent-id", default="local-agent")
    return p


def main(argv: list[str] | None = None) -> int:  # noqa: C901 - over the limit before the limit existed
    args = build_parser().parse_args(argv)
    if args.command == "tools":
        print(json.dumps(TOOL_SPECS, indent=2))
        return 0
    if args.command == "bench":
        from .bench import run_benchmark

        report = run_benchmark(args.sizes, queries=args.queries)
        text = json.dumps(report, indent=2, sort_keys=True)
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(text + "\n", encoding="utf-8")
        print(text)
        return 0

    try:
        human = Principal(kind="human", actor_id=args.actor_id)
        svc = _open(args.db)
    except InvestigationError as exc:
        return _refuse(exc)
    try:
        c = args.command
        if c == "ingest":
            result = svc.ingest_case(human, load_case_file(args.case_file))
        elif c in {"ask", "submit"}:
            case_id, question = _question(args)
            # Gate the question before any implicit ingest, so a refusal leaves no case behind.
            svc.check_question(human, case_id, question, args.key)
            if args.case_file:
                svc.ingest_case(human, load_case_file(args.case_file))
            fn = svc.ask if c == "ask" else svc.submit
            result = fn(human, case_id, question, args.key)
        elif c == "run":
            result = svc.run(args.job)
        elif c == "status":
            result = svc.get_job(args.job)
        elif c == "cancel":
            result = svc.cancel(human, args.job)
        elif c == "retry":
            result = svc.retry(human, args.job)
        elif c == "trace":
            result = svc.trace(args.job)
        elif c == "replay":
            result = svc.replay(args.job)
        elif c == "export":
            result = svc.export_bundle(args.job)
        elif c == "recover":
            result = {"recovered": svc.recover()}
        elif c == "receipts":
            result = svc.receipts(args.job)
        elif c == "review":
            result = svc.review(human, args.job, args.decision, args.reason, args.finding_hash)
        elif c == "retrieve":
            result = svc.retrieve(human, args.case_id, args.kind, filters=dict(args.filter), text=args.text, limit=args.limit)
        elif c == "verify":
            job = svc.get_job(args.job)
            case = load_case_file(args.case_file)
            check_case_shape(case)
            result = verify_finding(job["finding"] or {}, case)
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0 if result["ok"] else 6
        else:  # agent-call
            adapter = AgentToolAdapter(svc, Principal(kind="agent", actor_id=args.agent_id))
            result = adapter.call(args.tool, _arguments(args.tool, args.args))
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0 if result["ok"] else 3 if result["error"]["code"] == "denied" else 1
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except InvestigationError as exc:
        return _refuse(exc)
    finally:
        svc.close()


if __name__ == "__main__":
    raise SystemExit(main())
