"""Investigation service: the one set of business commands behind the CLI and the agent adapter.

Durable state lives in SQLite (WAL). Every state change and its receipt commit
in one transaction. Jobs checkpoint each step, so a restart resumes from the
last completed step. A worker holds a lease token; every checkpoint and final
write re-checks that token and the cancel flag inside its own transaction, so a
worker that lost its lease cannot overwrite a newer outcome and an accepted
cancel stops further work.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any
from collections.abc import Callable

from osint_forge.governance.pii_sanitizer import PIISanitizer
from osint_forge.provenance import sha256_text, stable_hash, utc_now
from osint_forge.sqlite_setup import close_on_error

from . import assistant
from .graph import CaseGraph, case_hash, sanitize_case
from .model import (
    FORBIDDEN_ACTIONS,
    HUMAN_ONLY_ACTIONS,
    JOB_TERMINAL,
    MAX_STEP_ATTEMPTS,
    STEPS,
    ActionDenied,
    IdempotencyConflict,
    InvalidRequest,
    InvestigationError,
    NotFound,
    Principal,
    SimulatedCrash,
    StateConflict,
    TransientToolError,
)
from .redaction import redact

SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
  case_id TEXT PRIMARY KEY, case_hash TEXT NOT NULL, safe_case_json TEXT NOT NULL,
  ingested_by TEXT NOT NULL, ingested_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
  job_id TEXT PRIMARY KEY, scope TEXT NOT NULL, idempotency_key TEXT NOT NULL,
  case_id TEXT NOT NULL, question_json TEXT NOT NULL, question_hash TEXT NOT NULL,
  actor_kind TEXT NOT NULL, actor_id TEXT NOT NULL, status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, cancel_requested INTEGER NOT NULL DEFAULT 0,
  heartbeat_at REAL, lease_owner TEXT, error TEXT, finding_json TEXT, finding_hash TEXT,
  revision INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE (scope, idempotency_key)
);
CREATE TABLE IF NOT EXISTS job_steps (
  job_id TEXT NOT NULL, step TEXT NOT NULL, status TEXT NOT NULL, output_json TEXT,
  executions INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (job_id, step)
);
CREATE TABLE IF NOT EXISTS traces (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, event TEXT NOT NULL,
  data_json TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
  receipt_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, actor_kind TEXT NOT NULL, actor_id TEXT NOT NULL,
  action TEXT NOT NULL, target TEXT, input_summary_json TEXT NOT NULL, outcome TEXT NOT NULL,
  before_status TEXT, after_status TEXT, detail TEXT, before_revision INTEGER, after_revision INTEGER
);
CREATE TABLE IF NOT EXISTS reviews (
  job_id TEXT PRIMARY KEY, reviewer TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL,
  finding_hash TEXT NOT NULL, created_at TEXT NOT NULL
);
"""

SYSTEM = Principal(kind="agent", actor_id="system-runner")
SCHEMA_VERSION = 2
REQUIRED_COLUMNS = {
    "jobs": {"job_id", "scope", "idempotency_key", "case_id", "question_json", "question_hash", "actor_kind", "actor_id", "status", "attempts", "cancel_requested", "heartbeat_at", "lease_owner", "error", "finding_json", "finding_hash", "revision"},
    "receipts": {"receipt_id", "actor_kind", "actor_id", "action", "target", "input_summary_json", "outcome", "before_status", "after_status", "detail", "before_revision", "after_revision"},
    "job_steps": {"job_id", "step", "status", "output_json", "executions"},
    "cases": {"case_id", "case_hash", "safe_case_json"},
}
JOB_UPDATE_COLUMNS = frozenset({
    "attempts", "cancel_requested", "error", "finding_hash", "finding_json", "heartbeat_at", "lease_owner",
})
JOB_ID_PREFIX = "job-"
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
# Receipts keep only these summary fields: ids, hashes, counts and fixed codes; never caller free text.
RECEIPT_FIELDS = {
    "case_id", "case_hash", "request_hash", "key_hash", "kind", "accepted", "rejected", "blocked_sources",
    "finding_hash", "finding_status", "step", "error_code", "decision", "expected_finding_hash",
    "params_hash", "tool_hash", "text_hash", "attempt", "before_step",
}


def _safe_id(value: Any, what: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
        raise InvalidRequest(f"invalid {what}")
    return value


def hash_anything(value: Any) -> str:
    """Hash what was asked for. It accepts anything, so a strange request cannot stop its own denial from being logged."""

    for describe in (stable_hash, lambda odd: sha256_text(ascii(odd))):
        try:
            return describe(value)
        except (TypeError, ValueError, RecursionError):
            continue
    return sha256_text(f"unprintable {type(value).__name__}")  # such as a whole number of more than 4,300 digits


class InvestigationService:
    def __init__(
        self,
        db_path: str | Path,
        *,
        sleep: Callable[[float], None] | None = None,
        lease_seconds: float = 30.0,
        backoff_base: float = 0.05,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self.conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=10)
        with close_on_error(self.conn):
            self._set_up()
        self._rev: dict[str, tuple[int | None, int]] = {}
        self.sleep = sleep or time.sleep
        self.lease_seconds = float(lease_seconds)
        self.backoff_base = float(backoff_base)
        self.clock = clock or time.time
        self.sanitizer = PIISanitizer(use_spacy=False)
        self._graphs: dict[str, CaseGraph] = {}

    def _set_up(self) -> None:
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=10000")
        # Switching to WAL can report SQLITE_BUSY without consulting the busy handler when
        # several processes open a fresh store at once, so retry it briefly.
        for attempt in range(20):
            try:
                self.conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc) or attempt == 19:
                    raise
                time.sleep(0.05)
        self.conn.executescript(SCHEMA)
        self._migrate()
        self._check_schema()

    def close(self) -> None:
        self.conn.close()

    def _migrate(self) -> None:
        """Bring a store from an earlier revision of this slice to SCHEMA_VERSION.

        v1 (an early local revision) lacked jobs.lease_owner and receipt revisions, and
        hashed only the question for idempotency. v2 adds the columns and
        backfills request hashes as hash(case_id + question) so same-key retries
        of pre-upgrade jobs still replay.
        """

        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= SCHEMA_VERSION:
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            # Re-read under the write lock: a concurrent open may have migrated already.
            if self.conn.execute("PRAGMA user_version").fetchone()[0] >= SCHEMA_VERSION:
                self.conn.execute("COMMIT")
                return
            for table, column, kind in (("jobs", "lease_owner", "TEXT"), ("receipts", "before_revision", "INTEGER"), ("receipts", "after_revision", "INTEGER")):
                columns = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
                if column not in columns:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            for row in self.conn.execute("SELECT job_id, case_id, question_json FROM jobs").fetchall():
                request_hash = stable_hash({"case_id": row["case_id"], "question": json.loads(row["question_json"])})
                self.conn.execute("UPDATE jobs SET question_hash=? WHERE job_id=?", (request_hash, row["job_id"]))
            self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def _check_schema(self) -> None:
        """Refuse to start on a store that claims the current version but lacks required columns."""

        for table, required in REQUIRED_COLUMNS.items():
            present = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            missing = sorted(required - present)
            if missing:
                self.conn.close()
                raise StateConflict(f"store schema incomplete: {table} lacks {', '.join(missing)}; restore from backup or recreate the store")

    # ---------------------------------------------------------- helpers
    def _tx(self):
        service = self

        class _Tx:
            def __enter__(self_inner):
                service.conn.execute("BEGIN IMMEDIATE")
                return service.conn

            def __exit__(self_inner, exc_type, exc, tb):
                service._rev.clear()
                service.conn.execute("COMMIT" if exc_type is None else "ROLLBACK")
                return False

        return _Tx()

    def _receipt(
        self,
        principal: Principal,
        action: str,
        target: str | None,
        summary: dict[str, Any],
        outcome: str,
        before: str | None = None,
        after: str | None = None,
        detail: str | None = None,
    ) -> str:
        receipt_id = f"rcpt-{uuid.uuid4().hex[:16]}"
        safe_summary = {k: redact(v) for k, v in summary.items() if k in RECEIPT_FIELDS}
        before_rev: int | None = None
        after_rev: int | None = None
        if target is not None:
            if target in self._rev:
                before_rev, after_rev = self._rev.pop(target)
            else:
                row = self.conn.execute("SELECT revision FROM jobs WHERE job_id=?", (target,)).fetchone()
                if row is not None:
                    before_rev = after_rev = row["revision"]
        self.conn.execute(
            "INSERT INTO receipts (receipt_id, created_at, actor_kind, actor_id, action, target, input_summary_json, outcome, before_status, after_status, detail, before_revision, after_revision) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (receipt_id, utc_now(), principal.kind, principal.actor_id, action, target, json.dumps(safe_summary, sort_keys=True), outcome, before, after, detail, before_rev, after_rev),
        )
        return receipt_id

    def _trace(self, job_id: str, event: str, data: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO traces (job_id, event, data_json, created_at) VALUES (?,?,?,?)",
            (job_id, event, json.dumps(redact(data), sort_keys=True), utc_now()),
        )

    def deny(self, principal: Principal, action: str, reason: str, summary: dict[str, Any] | None = None) -> None:
        """Record and raise a refusal for an action an adapter does not offer. ``action`` must be a fixed code."""

        self._deny(principal, action, None, reason, summary)

    def _deny(self, principal: Principal, action: str, target: str | None, reason: str, summary: dict[str, Any] | None = None) -> None:
        with self._tx():
            self._receipt(principal, action, target, summary or {}, "denied", detail=reason)
        raise ActionDenied(f"{action} denied: {reason}")

    def _job_row(self, job_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise NotFound("job not found")
        return row

    def _graph(self, case_id: str) -> CaseGraph:
        if case_id not in self._graphs:
            row = self.conn.execute("SELECT safe_case_json FROM cases WHERE case_id=?", (case_id,)).fetchone()
            if row is None:
                raise NotFound("case not ingested")
            self._graphs[case_id] = CaseGraph.build(json.loads(row["safe_case_json"]), self.sanitizer)
        return self._graphs[case_id]

    @staticmethod
    def _scope(principal: Principal) -> str:
        return f"{principal.kind}:{principal.actor_id}"

    # ---------------------------------------------------------- gates
    def request_action(self, principal: Principal, action: str, params: Any = None) -> dict[str, Any]:
        """Policy gate shared by every adapter. Forbidden actions are refused for everyone."""

        summary = {"params_hash": hash_anything({} if params is None else params)}
        if action in FORBIDDEN_ACTIONS:
            self._deny(principal, action, None, "forbidden_action: outside the educational, analyst-facing scope", summary)
        if action in HUMAN_ONLY_ACTIONS and principal.kind != "human":
            self._deny(principal, action, None, "human_only_action", summary)
        return {"allowed": True, "action": action}

    def check_question(self, principal: Principal, case_id: str, question: dict[str, Any], idempotency_key: str | None = None) -> str:
        """Validate a question (and key, if given) and run the PII gate. Returns the request hash. No state change unless denied."""

        _safe_id(case_id, "case_id")
        if idempotency_key is not None and (not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128):
            raise InvalidRequest("idempotency_key must be 1-128 characters")
        assistant.validate_question(question)
        request_hash = stable_hash({"case_id": case_id, "question": question})
        if not self.sanitizer.check_payload(question).is_safe:
            self._deny(principal, "submit", case_id, "question failed the PII/private-individual gate", {"case_id": case_id, "request_hash": request_hash, "kind": question["kind"]})
        return request_hash

    # ---------------------------------------------------------- cases
    def ingest_case(self, principal: Principal, case: dict[str, Any]) -> dict[str, Any]:
        self.request_action(principal, "ingest_case", {"case_id": case.get("case_id") if isinstance(case, dict) else None})
        if isinstance(case, dict) and str(case.get("case_id", "")).startswith(JOB_ID_PREFIX):
            # Receipt targets share one column; the job id namespace is reserved so the two never collide.
            raise InvalidRequest(f"case_id may not start with {JOB_ID_PREFIX!r}")
        safe_case, _ = sanitize_case(case, self.sanitizer)  # the only PII pass at ingest
        graph = CaseGraph.build(safe_case, self.sanitizer, rescan=False)
        digest = case_hash(case)
        summary = {
            "case_id": graph.case_id,
            "accepted_assertions": sorted(graph.accepted),
            "rejected": dict(sorted(graph.rejected.items())),
            "blocked_sources": graph.blocked_sources,
            "entities": sorted(graph.entities),
            "case_hash": digest,
        }
        existing = self.conn.execute("SELECT case_hash FROM cases WHERE case_id=?", (graph.case_id,)).fetchone()
        if existing is not None:
            if existing["case_hash"] == digest:
                return {**summary, "status": "unchanged"}
            with self._tx():
                self._receipt(principal, "ingest_case", graph.case_id, {"case_hash": digest}, "conflict", detail="case_id already ingested with different content")
            raise StateConflict(f"case {graph.case_id} already ingested with different content; use a new case_id")
        with self._tx():
            self.conn.execute("INSERT INTO cases VALUES (?,?,?,?,?)", (graph.case_id, digest, json.dumps(safe_case, sort_keys=True), principal.actor_id, utc_now()))
            self._receipt(principal, "ingest_case", graph.case_id, {"case_id": graph.case_id, "case_hash": digest, "accepted": len(graph.accepted), "rejected": len(graph.rejected), "blocked_sources": graph.blocked_sources}, "ingested")
        self._graphs[graph.case_id] = graph
        return {**summary, "status": "ingested"}

    # ---------------------------------------------------------- jobs
    def _lookup_job(self, scope: str, key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM jobs WHERE scope=? AND idempotency_key=?", (scope, key)).fetchone()

    def submit(self, principal: Principal, case_id: str, question: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        self.request_action(principal, "submit")
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 128:
            raise InvalidRequest("idempotency_key must be 1-128 characters")
        request_hash = self.check_question(principal, case_id, question)
        self._graph(case_id)
        scope = self._scope(principal)
        summary = {"case_id": case_id, "request_hash": request_hash, "kind": question["kind"], "key_hash": stable_hash(idempotency_key)}
        for _attempt in range(2):
            try:
                with self._tx():
                    row = self._lookup_job(scope, idempotency_key)
                    if row is None:
                        job_id = f"job-{uuid.uuid4().hex[:16]}"
                        now = utc_now()
                        self.conn.execute(
                            "INSERT INTO jobs (job_id, scope, idempotency_key, case_id, question_json, question_hash, actor_kind, actor_id, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (job_id, scope, idempotency_key, case_id, json.dumps(question, sort_keys=True), request_hash, principal.kind, principal.actor_id, "queued", now, now),
                        )
                        self._trace(job_id, "job_submitted", {"request_hash": request_hash, "kind": question["kind"], "actor_kind": principal.kind})
                        self._rev[job_id] = (None, 0)
                        self._receipt(principal, "submit", job_id, summary, "queued", None, "queued")
                        outcome = ("new", job_id)
                    elif row["question_hash"] != request_hash:
                        self._receipt(principal, "submit", row["job_id"], summary, "conflict", detail="idempotency key reused with a different case or question")
                        outcome = ("conflict", row["job_id"])
                    else:
                        self._receipt(principal, "submit", row["job_id"], summary, "replayed", row["status"], row["status"])
                        outcome = ("replayed", row["job_id"])
                break
            except sqlite3.IntegrityError:
                continue  # a concurrent submit inserted the same key first; the next lookup finds it
        else:  # pragma: no cover - two consecutive integrity races
            raise StateConflict("could not record the submission; retry with the same key")
        if outcome[0] == "conflict":
            raise IdempotencyConflict("idempotency key already used with a different case or question")
        return {**self.get_job(outcome[1]), "replayed": outcome[0] == "replayed"}

    def find_job(self, principal: Principal, idempotency_key: str) -> dict[str, Any]:
        row = self._lookup_job(self._scope(principal), idempotency_key)
        if row is None:
            raise NotFound("no job for that key")
        return self.get_job(row["job_id"])

    def get_job(self, job_id: str) -> dict[str, Any]:
        row = self._job_row(job_id)
        return {
            "job_id": row["job_id"],
            "case_id": row["case_id"],
            "status": row["status"],
            "actor_kind": row["actor_kind"],
            "actor_id": row["actor_id"],
            "attempts": row["attempts"],
            "cancel_requested": bool(row["cancel_requested"]),
            "error": row["error"],
            "question": json.loads(row["question_json"]),
            "finding": json.loads(row["finding_json"]) if row["finding_json"] else None,
            "finding_hash": row["finding_hash"],
            "revision": row["revision"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _set_status(self, job_id: str, status: str, **fields: Any) -> None:
        """Change a job inside an open transaction; the next receipt for it records before/after revision."""

        if unknown := set(fields) - JOB_UPDATE_COLUMNS:
            raise ValueError(f"not updatable job columns: {sorted(unknown)}")
        current = self.conn.execute("SELECT revision FROM jobs WHERE job_id=?", (job_id,)).fetchone()["revision"]
        earlier = self._rev.get(job_id, (current, current))[0]
        self._rev[job_id] = (earlier, current + 1)
        sets = ["status=?", "updated_at=?", "revision=revision+1"]
        values: list[Any] = [status, utc_now()]
        for key, value in fields.items():
            sets.append(f"{key}=?")
            values.append(value)
        values.append(job_id)
        self.conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE job_id=?", values)  # noqa: S608 - names checked against JOB_UPDATE_COLUMNS

    def ask(self, principal: Principal, case_id: str, question: dict[str, Any], idempotency_key: str, *, faults: dict[str, list[str]] | None = None) -> dict[str, Any]:
        job = self.submit(principal, case_id, question, idempotency_key)
        if job["replayed"] and job["status"] != "queued":
            return job
        try:
            result = self._run(job["job_id"], faults=faults)[1]
        except StateConflict:
            # Another worker holds the job: return its current state instead of an error.
            result = self.get_job(job["job_id"])
        # "replayed" describes the submission only; who ran the job is a separate question.
        return {**result, "replayed": job["replayed"]}

    def _cancel_now(self, job_id: str, where: str, before: str) -> None:
        """Inside an open transaction: make an accepted cancel effective."""

        self._set_status(job_id, "cancelled", lease_owner=None)
        self._trace(job_id, "job_cancelled", {"before_step": where})
        self._receipt(SYSTEM, "cancel_effective", job_id, {"before_step": where}, "cancelled", before, "cancelled")

    def _guard(self, job_id: str, token: str, where: str) -> bool:
        """Inside an open transaction: confirm this worker still owns the job.

        Raises StateConflict when the lease was lost (the transaction rolls back).
        Returns False, after making it effective, when a cancel was requested.
        """

        row = self._job_row(job_id)
        if row["status"] != "running" or row["lease_owner"] != token:
            raise StateConflict("lease lost: another worker took over this job")
        if row["cancel_requested"]:
            self._cancel_now(job_id, where, "running")
            return False
        self.conn.execute("UPDATE jobs SET heartbeat_at=? WHERE job_id=?", (self.clock(), job_id))
        return True

    def run(self, job_id: str, *, faults: dict[str, list[str]] | None = None, on_step: Callable[[str], None] | None = None) -> dict[str, Any]:
        """Execute (or resume) a job. ``faults`` is a test hook: step -> ["transient"|"crash"|"error", ...]."""

        return self._run(job_id, faults=faults, on_step=on_step)[1]

    def _run(
        self,
        job_id: str,
        *,
        faults: dict[str, list[str]] | None = None,
        on_step: Callable[[str], None] | None = None,
        recovering: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        """Returns (claimed, job). claimed is False when the job was already finished at claim time."""

        pending = {k: list(v) for k, v in (faults or {}).items()}
        token = uuid.uuid4().hex
        with self._tx():
            # Claim inside one IMMEDIATE transaction so two workers cannot both hold the lease.
            row = self._job_row(job_id)
            if row["status"] in JOB_TERMINAL or row["status"] == "awaiting_review":
                return False, self.get_job(job_id)
            heartbeat = row["heartbeat_at"]
            stale = heartbeat is None or heartbeat <= self.clock() - self.lease_seconds
            if recovering and (row["status"] != "running" or not stale):
                # Re-checked under the claim lock: only an orphaned running job is a recovery.
                return False, self.get_job(job_id)
            if row["status"] == "running" and not stale:
                raise StateConflict("job is running in another worker; wait for its lease to expire, then recover")
            if row["cancel_requested"]:
                self._cancel_now(job_id, "start", row["status"])
                return True, self.get_job(job_id)
            resumed = row["status"] == "running"
            if recovering:
                self._trace(job_id, "job_recovered", {"lease_seconds": self.lease_seconds})
            self._set_status(job_id, "running", attempts=row["attempts"] + 1, heartbeat_at=self.clock(), lease_owner=token)
            self._trace(job_id, "job_resumed" if resumed else "job_started", {"attempt": row["attempts"] + 1})
            self._receipt(SYSTEM, "resume_job" if resumed else "start_job", job_id, {"attempt": row["attempts"] + 1}, "running", row["status"], "running")
        graph = self._graph(row["case_id"])
        question = json.loads(row["question_json"])
        outputs = {
            r["step"]: json.loads(r["output_json"])
            for r in self.conn.execute("SELECT step, output_json FROM job_steps WHERE job_id=? AND status='completed'", (job_id,))
        }
        for step in STEPS:
            if step in outputs:
                continue
            output = self._run_step(job_id, token, step, graph, question, outputs, pending)
            if output is None:
                return True, self.get_job(job_id)
            outputs[step] = output
            if on_step:
                on_step(step)
        finding = outputs["compose"]
        f_hash = assistant.finding_hash(finding)
        status = "awaiting_review" if finding["review_required"] else "succeeded"
        with self._tx():
            if not self._guard(job_id, token, "complete"):
                return True, self.get_job(job_id)
            self._set_status(job_id, status, finding_json=json.dumps(finding, sort_keys=True), finding_hash=f_hash, error=None, lease_owner=None)
            self._trace(job_id, "job_completed", {"status": status, "finding_hash": f_hash, "finding_status": finding["status"]})
            self._receipt(SYSTEM, "complete_job", job_id, {"finding_hash": f_hash, "finding_status": finding["status"]}, status, "running", status)
        return True, self.get_job(job_id)

    def _call_step(self, step: str, graph: CaseGraph, question: dict[str, Any], outputs: dict[str, Any]) -> dict[str, Any]:
        if step == "resolve":
            return assistant.step_resolve(graph, question)
        if step == "search":
            return assistant.step_search(graph, question, outputs["resolve"])
        if step == "assess":
            return assistant.step_assess(graph, question, outputs["resolve"], outputs["search"])
        return assistant.step_compose(graph, question, outputs["resolve"], outputs["search"], outputs["assess"])

    def _run_step(self, job_id: str, token: str, step: str, graph: CaseGraph, question: dict[str, Any], outputs: dict[str, Any], faults: dict[str, list[str]]) -> dict[str, Any] | None:
        for attempt in range(1, MAX_STEP_ATTEMPTS + 1):
            with self._tx():
                if not self._guard(job_id, token, step):
                    return None
                self.conn.execute(
                    "INSERT INTO job_steps (job_id, step, status, executions) VALUES (?,?, 'running', 1) "
                    "ON CONFLICT(job_id, step) DO UPDATE SET executions=executions+1, status='running'",
                    (job_id, step),
                )
                self._trace(job_id, "step_started", {"step": step, "attempt": attempt})
            try:
                fault = faults.get(step, []).pop(0) if faults.get(step) else None
                if fault == "transient":
                    raise TransientToolError(f"injected transient fault in {step}")
                if fault == "crash":
                    raise SimulatedCrash(f"injected crash in {step}")
                if fault == "error":
                    raise InvestigationError(f"injected permanent fault in {step}")
                if fault == "bug":
                    raise RuntimeError(f"injected unexpected error in {step}")
                output = self._call_step(step, graph, question, outputs)
            except TransientToolError as exc:
                backoff = round(self.backoff_base * (2 ** (attempt - 1)), 3)
                with self._tx():
                    # Guarded: a superseded worker stops here instead of logging a retry or sleeping.
                    if not self._guard(job_id, token, step):
                        return None
                    self._trace(job_id, "step_retry", {"step": step, "attempt": attempt, "backoff_s": backoff, "error_code": exc.code})
                if attempt < MAX_STEP_ATTEMPTS:
                    self.sleep(backoff)
                    continue
                self._fail(job_id, token, step, "retries_exhausted")
                return None
            except InvestigationError as exc:
                self._fail(job_id, token, step, exc.code)
                return None
            except SimulatedCrash:
                raise  # stands in for a killed process: leave the job for recovery
            except Exception:
                # A bug in a step must not strand the job in "running"; fail it visibly.
                self._fail(job_id, token, step, "internal_error")
                return None
            with self._tx():
                if not self._guard(job_id, token, step):
                    return None  # cancelled while the step ran: its output is discarded
                self.conn.execute(
                    "UPDATE job_steps SET status='completed', output_json=? WHERE job_id=? AND step=?",
                    (json.dumps(output, sort_keys=True), job_id, step),
                )
                self._trace(job_id, "step_completed", {"step": step, "output_digest": stable_hash(output)})
            return output
        return None  # pragma: no cover

    def _fail(self, job_id: str, token: str, step: str, code: str) -> None:
        with self._tx():
            if not self._guard(job_id, token, step):
                return
            self.conn.execute("UPDATE job_steps SET status='failed' WHERE job_id=? AND step=?", (job_id, step))
            self._set_status(job_id, "failed", error=code, lease_owner=None)
            self._trace(job_id, "job_failed", {"step": step, "error_code": code})
            self._receipt(SYSTEM, "fail_job", job_id, {"step": step, "error_code": code}, "failed", "running", "failed")

    def _require_owner_or_human(self, principal: Principal, row: sqlite3.Row, action: str) -> None:
        """Agents act only on their own jobs; a human operator may take over any job."""

        if principal.kind == "human":
            return
        if (row["actor_kind"], row["actor_id"]) != (principal.kind, principal.actor_id):
            self._deny(principal, action, row["job_id"], "agent may only act on jobs it submitted")

    def retry(self, principal: Principal, job_id: str) -> dict[str, Any]:
        self.request_action(principal, "retry")
        row = self._job_row(job_id)
        self._require_owner_or_human(principal, row, "retry")
        with self._tx():
            # Re-read inside the IMMEDIATE transaction: a concurrent retry may already have finished the job.
            status = self._job_row(job_id)["status"]
            if status == "failed":
                self._set_status(job_id, "queued", error=None, lease_owner=None)
                self._trace(job_id, "job_retry_requested", {"actor_kind": principal.kind})
                self._receipt(principal, "retry", job_id, {}, "queued", "failed", "queued")
            else:
                self._receipt(principal, "retry", job_id, {}, "conflict", status, status, detail="job is not failed")
        if status != "failed":
            raise StateConflict(f"only failed jobs can be retried (status={status})")
        try:
            return self.run(job_id)
        except StateConflict:
            # The retry was accepted (failed -> queued) but another worker claimed the job first.
            return self.get_job(job_id)

    def cancel(self, principal: Principal, job_id: str) -> dict[str, Any]:
        self.request_action(principal, "cancel")
        row = self._job_row(job_id)
        self._require_owner_or_human(principal, row, "cancel")
        with self._tx():
            row = self._job_row(job_id)
            status = row["status"]
            if status in JOB_TERMINAL or status == "awaiting_review":
                self._receipt(principal, "cancel", job_id, {}, "conflict", status, status, detail="job already finished")
                refused = True
            else:
                refused = False
                if status == "queued":
                    self._set_status(job_id, "cancelled", cancel_requested=1, lease_owner=None)
                    self._trace(job_id, "job_cancelled", {"before_step": "start"})
                    after = "cancelled"
                else:
                    self._set_status(job_id, "running", cancel_requested=1)
                    self._trace(job_id, "cancel_requested", {"actor_kind": principal.kind})
                    after = "running"
                self._receipt(principal, "cancel", job_id, {}, "accepted", status, after)
        if refused:
            raise StateConflict(f"job is {status}; nothing to cancel")
        return self.get_job(job_id)

    def recover(self) -> list[str]:
        """Resume running jobs whose heartbeat is older than this service's lease.

        The scan is only a candidate list: each job is re-checked under the claim
        lock, so one finished, requeued or re-leased since the scan is skipped and
        not reported.
        """

        recovered = []
        for job_id in self._recovery_candidates():
            try:
                claimed, _job = self._run(job_id, recovering=True)
            except StateConflict:
                continue  # another worker holds it
            if claimed:
                recovered.append(job_id)
        return recovered

    def _recovery_candidates(self) -> list[str]:
        cutoff = self.clock() - self.lease_seconds
        rows = self.conn.execute(
            "SELECT job_id FROM jobs WHERE status='running' AND (heartbeat_at IS NULL OR heartbeat_at <= ?) ORDER BY created_at",
            (cutoff,),
        ).fetchall()
        return [row["job_id"] for row in rows]

    def step_executions(self, job_id: str) -> dict[str, int]:
        return {r["step"]: r["executions"] for r in self.conn.execute("SELECT step, executions FROM job_steps WHERE job_id=?", (job_id,))}

    # ---------------------------------------------------------- review
    def review(self, principal: Principal, job_id: str, decision: str, reason: str, expected_finding_hash: str) -> dict[str, Any]:
        if decision not in {"approve", "reject"}:
            raise InvalidRequest("decision must be approve or reject")
        if not isinstance(expected_finding_hash, str) or not _HEX64.fullmatch(expected_finding_hash):
            raise InvalidRequest("finding hash must be 64 lowercase hex characters")
        summary = {"decision": decision, "expected_finding_hash": expected_finding_hash}
        if principal.kind != "human":
            self._deny(principal, "review", None, "human_only_action", summary)
        if not isinstance(reason, str) or not reason.strip():
            raise InvalidRequest("a review reason is required")
        self._job_row(job_id)
        with self._tx():
            row = self._job_row(job_id)
            if row["status"] != "awaiting_review":
                self._receipt(principal, "review", job_id, summary, "conflict", row["status"], row["status"], detail="job not awaiting review")
                problem = f"job is {row['status']}, not awaiting_review"
            elif row["finding_hash"] != expected_finding_hash:
                self._receipt(principal, "review", job_id, summary, "conflict", row["status"], row["status"], detail="finding changed since it was shown")
                problem = "finding hash does not match the reviewed finding"
            else:
                problem = None
                after = "approved" if decision == "approve" else "rejected"
                self.conn.execute("INSERT INTO reviews VALUES (?,?,?,?,?,?)", (job_id, principal.actor_id, decision, redact(reason), expected_finding_hash, utc_now()))
                self._set_status(job_id, after)
                self._trace(job_id, "job_reviewed", {"decision": decision})
                self._receipt(principal, "review", job_id, summary, after, "awaiting_review", after)
        if problem:
            raise StateConflict(problem)
        return self.get_job(job_id)

    # ---------------------------------------------------------- reads
    def trace(self, job_id: str) -> list[dict[str, Any]]:
        self._job_row(job_id)
        return [
            {"event": r["event"], "data": json.loads(r["data_json"]), "created_at": r["created_at"]}
            for r in self.conn.execute("SELECT * FROM traces WHERE job_id=? ORDER BY id", (job_id,))
        ]

    def receipts(self, job_id: str | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM receipts", ()
        if job_id:
            sql, args = sql + " WHERE target=?", (job_id,)
        rows = self.conn.execute(sql + " ORDER BY created_at, receipt_id", args).fetchall()
        return [{**dict(r), "input_summary": json.loads(r["input_summary_json"])} for r in rows]

    def retrieve(self, principal: Principal, case_id: str, kind: str, *, filters: dict[str, Any] | None = None, text: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        self.request_action(principal, "retrieve")
        _safe_id(case_id, "case_id")
        if text is not None and not self.sanitizer.check(text).is_safe:
            self._deny(principal, "retrieve", case_id, "query text failed the PII/private-individual gate", {"text_hash": stable_hash(text)})
        return self._graph(case_id).retrieve(kind, filters=filters, text=text, limit=limit)

    def replay(self, job_id: str) -> dict[str, Any]:
        """Rebuild the graph from durable case state, re-answer, and compare digests.

        Uses no cached step output and no in-memory graph from this process.
        """

        row = self._job_row(job_id)
        if not row["finding_hash"]:
            raise StateConflict("job has no finding to replay")
        stored_engine = json.loads(row["finding_json"]).get("engine_version", "pre-3")
        if stored_engine != assistant.ENGINE_VERSION:
            # A different rule set produced this finding; comparing hashes would only report drift.
            # The stored finding, its hash and any review stay as recorded.
            return {
                "job_id": job_id,
                "match": False,
                "reason": "engine_version_mismatch",
                "original_engine": stored_engine,
                "current_engine": assistant.ENGINE_VERSION,
                "original_hash": row["finding_hash"],
            }
        case_row = self.conn.execute("SELECT safe_case_json FROM cases WHERE case_id=?", (row["case_id"],)).fetchone()
        graph = CaseGraph.build(json.loads(case_row["safe_case_json"]), PIISanitizer(use_spacy=False))
        finding = assistant.answer_question(graph, json.loads(row["question_json"]))
        replayed = assistant.finding_hash(finding)
        return {"job_id": job_id, "match": replayed == row["finding_hash"], "reason": "reproduced" if replayed == row["finding_hash"] else "evidence_or_engine_drift", "engine": assistant.ENGINE_VERSION, "original_hash": row["finding_hash"], "replayed_hash": replayed, "evidence_digest": finding["evidence_digest"]}

    def export_bundle(self, job_id: str) -> dict[str, Any]:
        job = self.get_job(job_id)
        finding = job["finding"]
        if not finding:
            raise StateConflict("job has no finding")
        graph = self._graph(job["case_id"])
        return export_evidence_bundle(graph, finding, job_id, job["status"])


def export_evidence_bundle(graph: CaseGraph, finding: dict[str, Any], job_id: str, job_status: str) -> dict[str, Any]:
    """Map a finding onto the repository's evidence-contract schemas."""

    claim_id = f"{job_id}:claim"
    artifact_id = f"{job_id}:finding"
    source_ids = sorted({c["source_id"] for c in finding["citations"]})
    source_records = []
    for sid in source_ids:
        s = graph.sources[sid]
        source_records.append(
            {
                "schema_version": "1.0",
                "source_id": sid,
                "source_kind": s["kind"],
                "title": s.get("title") or sid,
                "locator": f"fixture://{graph.case_id}/{sid}",
                "retrieved_at": s.get("published_at", "unknown"),
                "published_at": s.get("published_at", ""),
                "publisher": s.get("publisher", ""),
                "access_method": "fixture",
                "live_ingestion_used": False,
                "metadata": {"content_hash": s["content_hash"], "reliability": s["reliability"], "fictional": True},
            }
        )
    links = []
    for index, c in enumerate(finding["citations"], start=1):
        links.append(
            {
                "schema_version": "1.0",
                "evidence_link_id": f"{job_id}:link:{index}",
                "output_artifact_id": artifact_id,
                "claim_id": claim_id,
                "source_id": c["source_id"],
                "relationship": c["relationship"],
                "reference": {"title": c["source_title"], "locator": f"fixture://{graph.case_id}/{c['source_id']}", "retrieved_at": graph.sources[c["source_id"]].get("published_at", "unknown"), "content_hash": c["content_hash"]},
                "quoted_or_extracted_text": c["quote"],
                "notes": [f"assertion {c['assertion_id']}", f"job status {job_status}"],
            }
        )
    conf = finding["confidence"]
    supporting = sorted({c["source_id"] for c in finding["citations"] if c["relationship"] in {"supports", "partially_supports", "needs_review"}})
    reliabilities = [graph.source_reliability(s) for s in supporting] or [0.0]
    independent = int(finding.get("independent_sources", 0))
    corroboration_band = "none" if independent == 0 else "single_source" if independent == 1 else "partial" if independent == 2 else "strong"
    uncertainty = []
    if links:
        uncertainty.append(
            {
                "schema_version": "1.0",
                "uncertainty_id": f"{job_id}:uncertainty",
                "target_type": "claim",
                "target_id": claim_id,
                "source_reliability": {"score": round(min(reliabilities), 3), "band": assistant._band(min(reliabilities)), "rationale": "lowest reliability among supporting fixture sources"},
                "extraction_certainty": {"score": 1.0, "band": "very_high", "rationale": "verbatim quotes and the structured fields they state are checked against source text and hash"},
                "corroboration_level": {"score": round(min(1.0, independent / 3), 3), "band": corroboration_band, "independent_source_count": independent, "rationale": "source-ancestry clusters of supporting sources for the weakest claim; copies and context citations do not count"},
                "analyst_or_model_confidence": {"score": conf["score"], "band": conf["band"], "rationale": "deterministic rules, no model; " + conf["rationale"]},
                "overall_confidence": {"score": conf["score"], "band": conf["band"], "rationale": f"finding status {finding['status']}; review status {job_status}"},
                "rationale": finding["answer"],
            }
        )
    return {"source_records": source_records, "evidence_links": links, "uncertainty_assessments": uncertainty}
