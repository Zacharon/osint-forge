"""Acceptance suite for the provenance-preserving investigative assistant.

Everything here runs on the fictional fixture in tests/fixtures/investigation.
No network, no model provider and no real person, company or account is used.
"""

from __future__ import annotations

import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from osint_forge.investigation import (
    ActionDenied,
    IdempotencyConflict,
    InvalidRequest,
    InvestigationService,
    Principal,
    StateConflict,
    TransientToolError,
    load_case_file,
    match_mention,
)
from osint_forge.investigation.__main__ import main as investigation_main
from osint_forge.investigation.agent_tools import TOOL_SPECS, AgentToolAdapter
from osint_forge.investigation.graph import CaseGraph
from osint_forge.investigation.bench import reference_accuracy, run_benchmark
from osint_forge.investigation.model import SimulatedCrash
from osint_forge.investigation.verify import verify_finding
from runner.schema_tools import validate_evidence_contract_bundle


ROOT = Path(__file__).resolve().parents[1]
CASE_PATH = ROOT / "tests" / "fixtures" / "investigation" / "case_harbor_grants.json"
HUMAN = Principal(kind="human", actor_id="analyst-1")
AGENT = Principal(kind="agent", actor_id="agent-1")


def _questions(case: dict) -> dict[str, dict]:
    return {q["question_id"]: q for q in case["questions"]}


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / "investigation.db"
        self.case = load_case_file(CASE_PATH)
        self.q = _questions(self.case)
        self.svc = InvestigationService(self.db, sleep=lambda _seconds: None)
        self.ingest = self.svc.ingest_case(HUMAN, self.case)

    def tearDown(self) -> None:
        self.svc.close()
        self._tmp.cleanup()

    def ask(self, qid: str, key: str | None = None, principal: Principal = HUMAN, **kwargs) -> dict:
        return self.svc.ask(principal, self.case["case_id"], self.q[qid], key or f"key-{qid}", **kwargs)


class IngestionAndProvenanceTests(_Base):
    def test_unprovable_citations_and_pii_sources_are_rejected_before_the_graph(self) -> None:
        self.assertEqual(self.ingest["status"], "ingested")
        self.assertEqual(self.ingest["blocked_sources"], ["SRC-9"])
        self.assertEqual(self.ingest["rejected"]["AS-12"], "source_blocked")
        self.assertEqual(self.ingest["rejected"]["AS-13"], "citation_not_found")
        self.assertNotIn("AS-13", self.ingest["accepted_assertions"])
        self.svc.close()
        self.assertNotIn(b"tips@example.invalid", self.db.read_bytes())
        self.svc = InvestigationService(self.db, sleep=lambda _s: None)

    def test_reingest_is_idempotent_and_changed_case_conflicts(self) -> None:
        again = self.svc.ingest_case(HUMAN, self.case)
        self.assertEqual(again["status"], "unchanged")
        changed = copy.deepcopy(self.case)
        changed["sources"][1]["text"] += " Amended."
        with self.assertRaises(StateConflict):
            self.svc.ingest_case(HUMAN, changed)

    def test_agent_cannot_ingest(self) -> None:
        with self.assertRaises(ActionDenied):
            self.svc.ingest_case(AGENT, self.case)


class ReferenceAnswerTests(_Base):
    def test_every_fixture_question_matches_its_reference_answer(self) -> None:
        for qid, expected in self.case["reference_answers"].items():
            with self.subTest(question=qid):
                finding = self.ask(qid)["finding"]
                self.assertEqual(finding["status"], expected["status"])
                self.assertEqual(finding["review_required"], expected["review_required"])
                self.assertEqual(finding["citation_sources"], expected["citation_sources"])
                for field in ("path_accounts", "path_entities", "conflict_fields", "dead_ends", "unverified_claims"):
                    if field in expected:
                        self.assertEqual(finding[field], expected[field], field)
                if "reason" in expected:
                    self.assertEqual(finding["reason"], expected["reason"])
                if "excluded_evidence" in expected:
                    self.assertEqual(finding["excluded_evidence"], expected["excluded_evidence"])
                if "candidates" in expected:
                    self.assertEqual([c["entity_id"] for c in finding["candidates"]], expected["candidates"])

    def test_reference_accuracy_helper_reports_full_agreement(self) -> None:
        report = reference_accuracy(self.case)
        self.assertEqual(report["question_accuracy"], 1.0, report)
        self.assertEqual(report["retrieval_accuracy"], 1.0, report)


class KnownPathTests(_Base):
    def test_known_path_is_supported_with_provable_citations(self) -> None:
        finding = self.ask("Q1")["finding"]
        self.assertEqual(finding["status"], "supported_with_conflicts")
        self.assertTrue(finding["citations"])
        texts = {s["source_id"]: s["text"] for s in self.case["sources"]}
        for citation in finding["citations"]:
            self.assertIn(citation["quote"], texts[citation["source_id"]])
        result = verify_finding(finding, self.case)
        self.assertTrue(result["ok"], result)

    def test_independent_verifier_rejects_a_tampered_citation(self) -> None:
        finding = copy.deepcopy(self.ask("Q1")["finding"])
        finding["citations"][0]["quote"] = "ledger ACCT-A1 transferred 999 units"
        result = verify_finding(finding, self.case)
        self.assertFalse(result["ok"])
        self.assertTrue(any("quote" in problem for problem in result["problems"]))

    def test_corroboration_counts_independent_sources_not_copies(self) -> None:
        finding = self.ask("Q1")["finding"]
        edge = next(e for e in finding["edges"] if e["from"] == "ACCT-B1" and e["to"] == "ACCT-C1")
        self.assertEqual(sorted(edge["sources"]), ["SRC-3", "SRC-4", "SRC-5"])
        self.assertEqual(edge["independent_sources"], 2)
        self.assertEqual(edge["conflicts"][0]["field"], "amount")
        self.assertEqual(sorted(edge["conflicts"][0]["values"]), [80000, 95000])


class FalseAttributionTests(_Base):
    def test_registry_mismatch_beats_name_similarity(self) -> None:
        org_c = next(e for e in self.case["entities"] if e["entity_id"] == "ORG-C")
        result = match_mention({"name": "Coastal Supplies Corp", "registry_id": "FX-REG-3999"}, org_c)
        self.assertEqual(result["band"], "distinct")
        self.assertIn("registry_mismatch", result["reasons"])

    def test_name_only_match_is_never_same(self) -> None:
        org_d = next(e for e in self.case["entities"] if e["entity_id"] == "ORG-D")
        result = match_mention({"name": "Coastal Supplies Corp"}, org_d)
        self.assertEqual(result["band"], "possible")
        self.assertLess(result["score"], 0.95)

    def test_name_alike_target_does_not_borrow_the_known_path(self) -> None:
        finding = self.ask("Q2")["finding"]
        self.assertIsNone(finding["path_accounts"])
        self.assertNotIn("SRC-2", finding["citation_sources"])
        self.assertNotIn("SRC-3", finding["citation_sources"])
        self.assertEqual(finding["status"], "unverified_claim")
        self.assertTrue(all(c["relationship"] == "needs_review" for c in finding["citations"]))
        reasons = {item["assertion_id"]: item["reason"] for item in finding["excluded_detail"]}
        self.assertEqual(reasons, {"AS-12": "source_blocked", "AS-13": "citation_not_found"})

    def test_possible_match_requires_review_and_is_not_merged(self) -> None:
        finding = self.ask("Q6")["finding"]
        self.assertEqual(finding["status"], "possible_match")
        self.assertFalse(finding["auto_merged"])
        self.assertEqual({c["band"] for c in finding["candidates"]}, {"possible"})


class UnknownAndLimitTests(_Base):
    def test_unknown_entity_is_reported_as_unknown_not_as_no(self) -> None:
        finding = self.ask("Q3")["finding"]
        self.assertEqual(finding["status"], "no_evidence")
        self.assertEqual(finding["citations"], [])
        self.assertIn("absence of evidence", finding["answer"].lower())

    def test_depth_limit_is_inconclusive_and_named(self) -> None:
        finding = self.ask("Q5")["finding"]
        self.assertEqual(finding["status"], "limit_reached")
        self.assertTrue(finding["tool_limits"]["depth_limit_hit"])

    def test_same_entity_on_both_ends_is_not_a_path(self) -> None:
        question = {"kind": "funds_path", "from": {"registry_id": "FX-REG-1001"}, "to": {"registry_id": "FX-REG-1001"}, "max_depth": 4}
        finding = self.svc.ask(HUMAN, self.case["case_id"], question, "self-loop")["finding"]
        self.assertEqual((finding["status"], finding["reason"]), ("no_evidence", "same_entity"))
        self.assertIsNone(finding["path_accounts"])

    def test_requests_beyond_tool_caps_are_refused(self) -> None:
        question = dict(self.q["Q1"], max_depth=99)
        with self.assertRaises(InvalidRequest):
            self.svc.submit(HUMAN, self.case["case_id"], question, "too-deep")

    def test_typed_retrieval(self) -> None:
        rows = self.svc.retrieve(HUMAN, self.case["case_id"], "transfer", filters={"from_account": "ACCT-B1"})
        self.assertEqual(sorted(r["id"] for r in rows), ["AS-07", "AS-08"])
        self.assertTrue(all(r["citations"] for r in rows))
        top = self.svc.retrieve(HUMAN, self.case["case_id"], "source", text="payment ledger warehouse")[0]
        self.assertEqual(top["id"], "SRC-3")
        with self.assertRaises(InvalidRequest):
            self.svc.retrieve(HUMAN, self.case["case_id"], "person")


class OperationalTests(_Base):
    def test_same_key_and_payload_returns_original_job(self) -> None:
        first = self.ask("Q1", key="k1")
        second = self.ask("Q1", key="k1")
        self.assertEqual(first["job_id"], second["job_id"])
        self.assertTrue(second["replayed"])
        self.assertEqual(self.svc.step_executions(first["job_id"])["search"], 1)
        with self.assertRaises(IdempotencyConflict):
            self.svc.submit(HUMAN, self.case["case_id"], self.q["Q2"], "k1")

    def test_transient_failures_are_retried(self) -> None:
        job = self.ask("Q1", key="flaky", faults={"search": ["transient", "transient"]})
        self.assertEqual(job["status"], "awaiting_review")
        self.assertEqual(self.svc.step_executions(job["job_id"])["search"], 3)
        events = [e["event"] for e in self.svc.trace(job["job_id"])]
        self.assertEqual(events.count("step_retry"), 2)

    def test_exhausted_retries_fail_then_operator_retry_succeeds(self) -> None:
        job = self.ask("Q1", key="broken", faults={"search": ["transient"] * 5})
        self.assertEqual(job["status"], "failed")
        retried = self.svc.retry(HUMAN, job["job_id"])
        self.assertEqual(retried["status"], "awaiting_review")

    def test_restart_recovers_without_redoing_completed_steps(self) -> None:
        with self.assertRaises(SimulatedCrash):
            self.ask("Q1", key="crash", faults={"assess": ["crash"]})
        job_id = self.svc.find_job(HUMAN, "crash")["job_id"]
        self.assertEqual(self.svc.get_job(job_id)["status"], "running")
        self.svc.close()

        self.svc = InvestigationService(self.db, sleep=lambda _s: None, lease_seconds=0)
        recovered = self.svc.recover()
        self.assertEqual(recovered, [job_id])
        job = self.svc.get_job(job_id)
        self.assertEqual(job["status"], "awaiting_review")
        counts = self.svc.step_executions(job_id)
        self.assertEqual(counts, {"resolve": 1, "search": 1, "assess": 2, "compose": 1})

    def test_a_job_with_a_live_lease_is_not_run_twice(self) -> None:
        with self.assertRaises(SimulatedCrash):
            self.ask("Q1", key="live-lease", faults={"search": ["crash"]})
        job_id = self.svc.find_job(HUMAN, "live-lease")["job_id"]
        self.svc.close()
        self.svc = InvestigationService(self.db, sleep=lambda _s: None, lease_seconds=3600)
        with self.assertRaises(StateConflict):
            self.svc.run(job_id)
        self.assertEqual(self.svc.recover(), [])
        self.assertEqual(self.svc.step_executions(job_id)["search"], 1)

    def test_cancel_between_steps_and_terminal_cancel_is_refused(self) -> None:
        job = self.svc.submit(HUMAN, self.case["case_id"], self.q["Q1"], "cancel-me")

        def cancel_after_resolve(step: str) -> None:
            if step == "resolve":
                self.svc.cancel(HUMAN, job["job_id"])

        result = self.svc.run(job["job_id"], on_step=cancel_after_resolve)
        self.assertEqual(result["status"], "cancelled")
        self.assertNotIn("assess", self.svc.step_executions(job["job_id"]))
        with self.assertRaises(StateConflict):
            self.svc.cancel(HUMAN, job["job_id"])

    def test_job_update_refuses_a_column_it_does_not_know(self) -> None:
        job = self.svc.submit(HUMAN, self.case["case_id"], self.q["Q1"], "bad-column")
        with self.assertRaises(ValueError):
            self.svc._set_status(job["job_id"], "running", **{"status='done', error": "x"})
        self.assertEqual(self.svc.get_job(job["job_id"])["status"], "queued")

    def test_forbidden_actions_are_denied_with_a_receipt(self) -> None:
        for action in ("deanonymize", "live_fetch", "identify_person"):
            with self.assertRaises(ActionDenied):
                self.svc.request_action(AGENT, action, {"target": "ACCT-B1"})
        denied = [r for r in self.svc.receipts() if r["outcome"] == "denied"]
        self.assertGreaterEqual(len(denied), 3)

    def test_malformed_arguments_do_not_skip_the_denial_receipt(self) -> None:
        adapter = AgentToolAdapter(self.svc, AGENT)
        hashes = set()
        requests = ({}, [["url", "x"]], [1], "x", 5, [], 0, False, "", {"malformed_arguments": [1]}, [[1, 2], ["a", 3]], {1: 2, "a": 3}, "\ud800", {"url": "\ud801"}, {"amount": 10**4500})
        for count, arguments in enumerate(requests, start=1):
            with self.subTest(request=count):
                self.assertEqual(adapter.call("investigation.live_fetch", arguments)["error"]["code"], "denied")
                denied = [r for r in self.svc.receipts() if (r["action"], r["outcome"]) == ("live_fetch", "denied")]
                self.assertEqual(len(denied), count)
                hashes = {r["input_summary"]["params_hash"] for r in denied}
        self.assertEqual(len(hashes), len(requests), "different arguments must leave different receipts")
        self.assertEqual(adapter.call("tool \ud800")["error"]["code"], "denied")
        self.assertEqual(adapter.call("investigation.status", [1])["error"]["code"], "invalid_request")

    def test_a_forbidden_action_with_broken_json_is_denied_and_logged(self) -> None:
        with redirect_stdout(io.StringIO()):
            self.assertEqual(investigation_main(["--db", str(self.db), "agent-call", "--tool", "investigation.live_fetch", "--args", "{"]), 3)
        self.assertEqual([r["outcome"] for r in self.svc.receipts() if r["action"] == "live_fetch"], ["denied"])

    def test_json_that_cannot_be_used_is_an_invalid_request(self) -> None:
        ask = ["ask", "--case-id", "c", "--key", "k", "--question-json"]
        call = ["agent-call", "--tool", "investigation.status", "--args"]
        for argv, reason in (
            ([*call, "{"], "--args is not valid JSON"),
            ([*call, '{"job_id": "\\ud800"}'], "--args holds half a character"),
            ([*ask, "{"], "--question-json is not valid JSON"),
            ([*ask, '{"kind": "\\ud800"}'], "--question-json holds half a character"),
            ([*ask, '{"kind": []}'], "unsupported question kind"),
        ):
            with self.subTest(argv=argv), redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as error:
                self.assertEqual(investigation_main(["--db", str(self.db), *argv]), 2)
                self.assertEqual(output.getvalue(), "")
                self.assertIn(reason, error.getvalue())
        path = self.tmp / "case.json"
        for written, usable in (("\\ud800", False), ("\\ud83d\\ude00", True)):
            path.write_text(json.dumps(self.case)[:-1] + f', "note": "{written}"}}', encoding="utf-8")
            with self.subTest(written=written):
                if usable:
                    self.assertEqual(load_case_file(path)["note"], "\U0001f600")
                else:
                    with self.assertRaisesRegex(InvalidRequest, "case.json holds half a character"):
                        load_case_file(path)

    def test_a_case_file_with_a_damaged_question_list_is_not_ingested(self) -> None:
        db, path = self.tmp / "damaged.db", self.tmp / "case.json"
        argv = ["--db", str(db), "ask", "--case-file", str(path), "--question-id", "Q1", "--key", "x"]
        for damaged in ([None, *self.case["questions"]], [*self.case["questions"], {}], {"Q1": self.q["Q1"]}, None):
            path.write_text(json.dumps({**self.case, "questions": damaged}), encoding="utf-8")
            with self.subTest(questions=str(damaged)[:20]), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(investigation_main(argv), 2)
        path.write_text(json.dumps(self.case), encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(investigation_main(argv), 0)  # nothing was left behind, so the repaired file is new

    def test_verify_fails_a_finding_whose_evidence_has_the_wrong_type(self) -> None:
        finding = self.ask("Q1")["finding"]
        self.assertTrue(verify_finding(finding, self.case)["ok"])
        for part, field, wrong in (("sources", "text", 5), ("entities", "name", 5), ("entities", "registry_id", [1]), ("assertions", "citation", [1])):
            case = copy.deepcopy(self.case)
            for record in case[part]:
                record[field] = wrong
            with self.subTest(part=part, field=field):
                self.assertFalse(verify_finding(finding, case)["ok"])

    def test_agent_cannot_approve_and_review_is_bound_to_hash(self) -> None:
        job = self.ask("Q1")
        finding_hash = job["finding_hash"]
        with self.assertRaises(ActionDenied):
            self.svc.review(AGENT, job["job_id"], "approve", "agent tries", finding_hash)
        with self.assertRaises(StateConflict):
            self.svc.review(HUMAN, job["job_id"], "approve", "stale", "0" * 64)
        self.assertEqual(self.svc.get_job(job["job_id"])["status"], "awaiting_review")
        approved = self.svc.review(HUMAN, job["job_id"], "approve", "checked citations", finding_hash)
        self.assertEqual(approved["status"], "approved")
        with self.assertRaises(StateConflict):
            self.svc.review(HUMAN, job["job_id"], "reject", "again", finding_hash)

    def test_agent_cannot_cancel_another_principals_job_but_a_human_can_take_over(self) -> None:
        human_job = self.svc.submit(HUMAN, self.case["case_id"], self.q["Q1"], "owned-by-human")
        with self.assertRaises(ActionDenied):
            self.svc.cancel(AGENT, human_job["job_id"])
        self.assertEqual(self.svc.get_job(human_job["job_id"])["status"], "queued")
        agent_job = self.svc.submit(AGENT, self.case["case_id"], self.q["Q1"], "owned-by-agent")
        self.assertEqual(self.svc.cancel(HUMAN, agent_job["job_id"])["status"], "cancelled")

    def test_state_and_receipt_commit_together(self) -> None:
        job = self.ask("Q1")
        original = self.svc._receipt

        def failing_receipt(*args, **kwargs):
            raise RuntimeError("receipt store unavailable")

        self.svc._receipt = failing_receipt
        try:
            with self.assertRaises(RuntimeError):
                self.svc.review(HUMAN, job["job_id"], "approve", "checked", job["finding_hash"])
        finally:
            self.svc._receipt = original
        self.assertEqual(self.svc.get_job(job["job_id"])["status"], "awaiting_review")
        approved = self.svc.review(HUMAN, job["job_id"], "approve", "checked", job["finding_hash"])
        self.assertEqual(approved["status"], "approved")

    def test_pii_question_is_denied_and_traces_are_redacted(self) -> None:
        question = dict(self.q["Q1"], note="please follow up with tips@example.invalid")
        with self.assertRaises(ActionDenied):
            self.svc.submit(AGENT, self.case["case_id"], question, "pii")
        job = self.ask("Q1", key="clean")
        dumped = json.dumps(self.svc.receipts()) + json.dumps(self.svc.trace(job["job_id"]))
        self.assertNotIn("tips@example.invalid", dumped)
        self.assertNotIn("for warehouse supplies", dumped)
        denied = [r for r in self.svc.receipts() if r["outcome"] == "denied" and r["action"] == "submit"]
        self.assertEqual(len(denied), 1)
        self.assertIn("request_hash", denied[0]["input_summary"])

    def test_agent_and_human_paths_share_commands_and_state(self) -> None:
        adapter = AgentToolAdapter(self.svc, AGENT)
        names = {spec["name"] for spec in TOOL_SPECS}
        self.assertIn("investigation.ask", names)
        self.assertNotIn("investigation.review", names)
        agent_job = adapter.call("investigation.ask", {"case_id": self.case["case_id"], "question": self.q["Q1"], "idempotency_key": "a1"})
        self.assertTrue(agent_job["ok"], agent_job)
        denied = adapter.call("investigation.review", {"job_id": agent_job["result"]["job_id"]})
        self.assertFalse(denied["ok"])
        human_job = self.ask("Q1", key="h1")
        self.assertEqual(agent_job["result"]["finding_hash"], human_job["finding_hash"])
        self.svc.close()
        self.svc = InvestigationService(self.db, sleep=lambda _s: None)
        self.assertEqual(self.svc.get_job(agent_job["result"]["job_id"])["actor_kind"], "agent")

    def test_independent_replay_in_a_fresh_process(self) -> None:
        job = self.ask("Q1")
        self.assertTrue(self.svc.replay(job["job_id"])["match"])
        self.svc.close()
        completed = subprocess.run(
            [sys.executable, "-m", "osint_forge.investigation", "--db", str(self.db), "replay", "--job", job["job_id"]],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.svc = InvestigationService(self.db, sleep=lambda _s: None)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertTrue(payload["match"], payload)
        self.assertEqual(payload["original_hash"], job["finding_hash"])

    def test_cli_human_path_runs_the_same_question(self) -> None:
        self.svc.close()
        completed = subprocess.run(
            [
                sys.executable, "-m", "osint_forge.investigation", "--db", str(self.db),
                "--actor-id", "analyst-cli", "ask", "--case-file", str(CASE_PATH), "--question-id", "Q1", "--key", "cli-1",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.svc = InvestigationService(self.db, sleep=lambda _s: None)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["finding"]["status"], "supported_with_conflicts")
        self.assertEqual(payload["finding_hash"], self.ask("Q1", key="lib-1")["finding_hash"])

    def test_evidence_bundle_validates_against_repository_schemas(self) -> None:
        job = self.ask("Q1")
        bundle = self.svc.export_bundle(job["job_id"])
        validate_evidence_contract_bundle(ROOT / "schemas", **bundle)
        self.assertTrue(all(not s["live_ingestion_used"] for s in bundle["source_records"]))


class ReviewRegressionTests(_Base):
    """Regressions for the first independent review; each failed before its fix."""

    def _fresh(self, case: dict) -> tuple[InvestigationService, Path]:
        db = self.tmp / f"{case['case_id']}.db"
        svc = InvestigationService(db, sleep=lambda _s: None)
        svc.ingest_case(HUMAN, case)
        return svc, db

    def test_denied_cli_ask_does_not_ingest_first(self) -> None:
        db = self.tmp / "denied-cli.db"
        question = json.dumps(dict(self.q["Q1"], note="follow up with tips@example.invalid"))
        completed = subprocess.run(
            [sys.executable, "-m", "osint_forge.investigation", "--db", str(db), "ask", "--case-file", str(CASE_PATH), "--question-json", question, "--key", "x"],
            cwd=ROOT, capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(completed.returncode, 3, completed.stderr)
        probe = InvestigationService(db)
        try:
            self.assertEqual(probe.conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0], 0)
        finally:
            probe.close()

    def test_a_file_that_is_not_a_case_does_not_skip_the_question_gate(self) -> None:
        path = self.tmp / "case.json"
        path.write_text("[]", encoding="utf-8")
        question = json.dumps(dict(self.q["Q1"], note="follow up with tips@example.invalid"))
        argv = ["--db", str(self.db), "ask", "--case-id", "c", "--case-file", str(path), "--question-json", question, "--key", "x"]
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(investigation_main(argv), 3)
        self.assertEqual([r["outcome"] for r in self.svc.receipts() if r["action"] == "submit"], ["denied"])

    def test_name_only_endpoint_does_not_start_a_path_search(self) -> None:
        question = dict(self.q["Q1"], **{"from": {"name": "Harbor Relief Foundation"}})
        finding = self.svc.ask(HUMAN, self.case["case_id"], question, "name-only")["finding"]
        self.assertEqual(finding["status"], "no_evidence")
        self.assertEqual(finding["reason"], "endpoint_needs_registry_id")
        self.assertIsNone(finding["path_accounts"])
        self.assertIn("ORG-A", [c["entity_id"] for c in finding["candidates"]])

    def test_structured_fields_must_be_in_the_quote(self) -> None:
        case = copy.deepcopy(self.case)
        case["case_id"] = "CASE-FIELDS"
        as06 = next(a for a in case["assertions"] if a["assertion_id"] == "AS-06")
        as06["amount"] = 120001
        as07 = next(a for a in case["assertions"] if a["assertion_id"] == "AS-07")
        as07["from_account"], as07["to_account"] = as07["to_account"], as07["from_account"]
        svc, _ = self._fresh(case)
        try:
            graph = svc._graph("CASE-FIELDS")
            self.assertEqual(graph.rejected["AS-06"], "structured_fields_not_in_quote")
            self.assertEqual(graph.rejected["AS-07"], "structured_fields_not_in_quote")
        finally:
            svc.close()

    def test_export_counts_only_independent_supporting_sources(self) -> None:
        question = {"question_id": "QB", "kind": "outflows", "entity": {"registry_id": "FX-REG-2002"}}
        job = self.svc.ask(HUMAN, self.case["case_id"], question, "outflows-b")
        self.assertEqual(job["finding"]["status"], "supported")
        bundle = self.svc.export_bundle(job["job_id"])
        self.assertEqual(bundle["uncertainty_assessments"][0]["corroboration_level"]["independent_source_count"], 1)

    def test_expansion_cap_keeps_a_discovered_path(self) -> None:
        graph = copy.deepcopy(self.svc._graph(self.case["case_id"]))
        graph.out_edges = {"S": {"X": [], "Y": []}, "X": {"T": []}, "Y": {"Z": []}, "T": {}, "Z": {}}
        result = graph.search_paths(["S"], ["T"], max_depth=4, max_expansions=2)
        self.assertEqual(result["path"], ["S", "X", "T"])
        self.assertTrue(result["expansion_limit_hit"])

    def test_blocked_and_rejected_material_never_reaches_sqlite(self) -> None:
        case = copy.deepcopy(self.case)
        case["case_id"] = "CASE-SCRUB"
        forum = next(s for s in case["sources"] if s["source_id"] == "SRC-6")
        forum["blocked"] = True  # pre-marked, text still present
        case["entities"].append({"entity_id": "ORG-P", "name": "Jordan Avery", "registry_id": "FX-REG-9000", "citation": {"source_id": "SRC-1", "quote": "Synthetic registry extract"}})
        case["questions"].append({"question_id": "QX", "note": "sensitive operator text"})
        svc, db = self._fresh(case)
        svc.close()
        raw = db.read_bytes()
        for fragment in (b"Rumor says", b"funded Coastal Supplies Corp directly", b"Jordan Avery", b"sensitive operator text"):
            self.assertNotIn(fragment, raw)

    def test_receipts_and_traces_keep_no_caller_text(self) -> None:
        AgentToolAdapter(self.svc, AGENT).call("investigation.leak-this-caller-text", {})
        question = dict(self.q["Q1"], note="please follow up with tips@example.invalid")
        with self.assertRaises(ActionDenied):
            self.svc.submit(AGENT, self.case["case_id"], question, "pii-2")
        dumped = json.dumps(self.svc.receipts())
        for fragment in ("leak-this-caller-text", "please follow up", "tips@example.invalid"):
            self.assertNotIn(fragment, dumped)

    def test_idempotency_key_is_bound_to_the_case(self) -> None:
        other = copy.deepcopy(self.case)
        other["case_id"] = "CASE-HARBOR-002"
        self.svc.ingest_case(HUMAN, other)
        self.ask("Q1", key="shared")
        with self.assertRaises(IdempotencyConflict):
            self.svc.submit(HUMAN, "CASE-HARBOR-002", self.q["Q1"], "shared")

    def test_concurrent_insert_returns_the_original_job(self) -> None:
        first = self.svc.submit(HUMAN, self.case["case_id"], self.q["Q1"], "race")
        other = InvestigationService(self.db, sleep=lambda _s: None)
        try:
            calls = {"n": 0}
            original = other._lookup_job

            def miss_once(*args):
                calls["n"] += 1
                return None if calls["n"] == 1 else original(*args)

            other._lookup_job = miss_once
            second = other.submit(HUMAN, self.case["case_id"], self.q["Q1"], "race")
        finally:
            other.close()
        self.assertEqual(second["job_id"], first["job_id"])
        self.assertTrue(second["replayed"])

    def test_a_worker_that_lost_its_lease_cannot_overwrite_the_review(self) -> None:
        job = self.svc.submit(HUMAN, self.case["case_id"], self.q["Q1"], "two-workers")
        job_id = job["job_id"]
        holder: dict[str, str] = {}

        def takeover(step: str) -> None:
            if step != "resolve" or holder:
                return
            other = InvestigationService(self.db, sleep=lambda _s: None, lease_seconds=0)
            try:
                finished = other.run(job_id)
                holder["status"] = other.review(HUMAN, job_id, "approve", "ok", finished["finding_hash"])["status"]
            finally:
                other.close()

        with self.assertRaises(StateConflict):
            self.svc.run(job_id, on_step=takeover)
        self.assertEqual(holder["status"], "approved")
        self.assertEqual(self.svc.get_job(job_id)["status"], "approved")
        self.assertEqual(self.svc.step_executions(job_id)["search"], 1)

    def test_cancel_during_retry_backoff_stops_further_attempts(self) -> None:
        job = self.svc.submit(HUMAN, self.case["case_id"], self.q["Q1"], "cancel-backoff")
        self.svc.sleep = lambda _s: self.svc.cancel(HUMAN, job["job_id"])
        result = self.svc.run(job["job_id"], faults={"search": ["transient", "transient"]})
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.svc.step_executions(job["job_id"])["search"], 1)

    def test_cancel_after_the_last_step_wins(self) -> None:
        job = self.svc.submit(HUMAN, self.case["case_id"], self.q["Q1"], "cancel-late")

        def cancel_after_compose(step: str) -> None:
            if step == "compose":
                self.svc.cancel(HUMAN, job["job_id"])

        result = self.svc.run(job["job_id"], on_step=cancel_after_compose)
        self.assertEqual(result["status"], "cancelled")
        self.assertIsNone(result["finding"])

    def test_starting_a_job_writes_a_receipt(self) -> None:
        job = self.ask("Q1", key="receipted")
        actions = [r["action"] for r in self.svc.receipts(job["job_id"])]
        self.assertIn("start_job", actions)

    def test_verifier_checks_direction_kind_and_endpoints(self) -> None:
        q1 = self.ask("Q1")["finding"]
        self.assertTrue(verify_finding(q1, self.case)["ok"])
        # A fully consistent reversal (ledgers, holders and endpoints all flipped) must fail on direction alone.
        reversed_path = copy.deepcopy(q1)
        reversed_path["path_accounts"] = list(reversed(q1["path_accounts"]))
        reversed_path["path_entities"] = list(reversed(q1["path_entities"]))
        reversed_path["endpoint_citations"] = list(reversed(q1["endpoint_citations"]))
        problems = verify_finding(reversed_path, self.case)["problems"]
        self.assertTrue(problems)
        self.assertTrue(all("hop" in p for p in problems), problems)
        bad_endpoint = copy.deepcopy(q1)
        bad_endpoint["endpoint_citations"][0]["quote"] = "Harbor Relief Foundation, registry FX-REG-9999"
        self.assertFalse(verify_finding(bad_endpoint, self.case)["ok"])
        outflow = self.svc.ask(HUMAN, self.case["case_id"], {"kind": "outflows", "entity": {"registry_id": "FX-REG-2002"}}, "outflows-verify")["finding"]
        self.assertEqual(outflow["status"], "supported")
        self.assertTrue(verify_finding(outflow, self.case)["ok"], verify_finding(outflow, self.case))


class RecheckRegressionTests(_Base):
    """Regressions for the first recheck; each failed before its fix."""

    def _fresh(self, case: dict) -> tuple[InvestigationService, Path]:
        db = self.tmp / f"{case['case_id']}.db"
        svc = InvestigationService(db, sleep=lambda _s: None)
        svc.ingest_case(HUMAN, case)
        return svc, db

    def _failed_job(self, key: str) -> str:
        return self.ask("Q1", key=key, faults={"search": ["transient"] * 5})["job_id"]

    def test_retry_rechecks_status_inside_its_transaction(self) -> None:
        job_id = self._failed_job("retry-race")
        stale = self.svc._job_row(job_id)
        other = InvestigationService(self.db, sleep=lambda _s: None)
        try:
            done = other.retry(HUMAN, job_id)
            other.review(HUMAN, job_id, "approve", "ok", done["finding_hash"])
        finally:
            other.close()
        real = self.svc._job_row
        calls = {"n": 0}

        def stale_once(jid):
            calls["n"] += 1
            return stale if calls["n"] == 1 else real(jid)

        self.svc._job_row = stale_once
        try:
            with self.assertRaises(StateConflict):
                self.svc.retry(HUMAN, job_id)
        finally:
            self.svc._job_row = real
        self.assertEqual(self.svc.get_job(job_id)["status"], "approved")

    def test_a_database_from_the_first_commit_is_migrated(self) -> None:
        job = self.svc.submit(HUMAN, self.case["case_id"], self.q["Q1"], "legacy")
        self.svc.close()
        import sqlite3
        from osint_forge.provenance import stable_hash

        raw = sqlite3.connect(self.db)
        raw.execute("ALTER TABLE jobs DROP COLUMN lease_owner")
        raw.execute("ALTER TABLE receipts DROP COLUMN before_revision")
        raw.execute("ALTER TABLE receipts DROP COLUMN after_revision")
        raw.execute("UPDATE jobs SET question_hash=?", (stable_hash(self.q["Q1"]),))
        raw.execute("PRAGMA user_version=0")
        raw.commit()
        raw.close()
        self.svc = InvestigationService(self.db, sleep=lambda _s: None)
        again = self.svc.submit(HUMAN, self.case["case_id"], self.q["Q1"], "legacy")
        self.assertTrue(again["replayed"])
        self.assertEqual(again["job_id"], job["job_id"])
        self.assertEqual(self.svc.run(job["job_id"])["status"], "awaiting_review")

    def test_amount_prefix_and_repeated_party_are_rejected(self) -> None:
        case = copy.deepcopy(self.case)
        case["case_id"] = "CASE-BIND"
        src2 = next(s for s in case["sources"] if s["source_id"] == "SRC-2")
        src2["text"] = src2["text"].replace("120000 units", "120000.75 units")
        as06 = next(a for a in case["assertions"] if a["assertion_id"] == "AS-06")
        as06["citation"]["quote"] = as06["citation"]["quote"].replace("120000 units", "120000.75 units")
        case["sources"].append({"source_id": "SRC-X", "kind": "document", "title": "synthetic note", "publisher": "x", "domain": "x.example", "published_at": "2026-03-06", "reliability": 0.5, "text": "Earlier ACCT-A1 paid a fee. On 2026-03-05 ledger ACCT-B1 paid 500 units to ledger ACCT-A1."})
        case["assertions"].append({"assertion_id": "AS-X", "type": "transfer", "from_account": "ACCT-A1", "to_account": "ACCT-B1", "amount": 500, "date": "2026-03-05", "citation": {"source_id": "SRC-X", "quote": "Earlier ACCT-A1 paid a fee. On 2026-03-05 ledger ACCT-B1 paid 500 units to ledger ACCT-A1"}})
        svc, _ = self._fresh(case)
        try:
            graph = svc._graph("CASE-BIND")
            self.assertEqual(graph.rejected["AS-06"], "structured_fields_not_in_quote")
            self.assertEqual(graph.rejected["AS-X"], "structured_fields_not_in_quote")
        finally:
            svc.close()

    def test_persisted_case_holds_no_caller_free_text_and_rebuild_is_stable(self) -> None:
        from osint_forge.investigation.graph import sanitize_case

        case = copy.deepcopy(self.case)
        case["case_id"] = "CASE-SCRUB-2"
        case["title"] = "Synthetic case, contact marker@example.invalid"
        forum = next(s for s in case["sources"] if s["source_id"] == "SRC-6")
        forum.update({"blocked": True, "blocked_reason": "marker-alpha reason", "text_sha256": "marker-beta"})
        next(a for a in case["assertions"] if a["assertion_id"] == "AS-06")["note"] = "marker-delta"
        case["assertions"].append({"assertion_id": "AS-P", "type": "mention", "mention": {"name": "Jordan Avery"}, "citation": {"source_id": "SRC-1", "quote": "Synthetic registry extract"}})
        svc, db = self._fresh(case)
        stored = json.loads(svc.conn.execute("SELECT safe_case_json FROM cases WHERE case_id='CASE-SCRUB-2'").fetchone()[0])
        svc.close()
        raw = db.read_bytes()
        for fragment in (b"marker@example.invalid", b"marker-alpha", b"marker-beta", b"marker-delta", b"ledger ACCT-C1 paid 50000 units", b"Jordan Avery"):
            self.assertNotIn(fragment, raw)
        self.assertEqual(sanitize_case(stored)[0], stored)

    def test_declared_primary_and_its_derivatives_count_once(self) -> None:
        case = copy.deepcopy(self.case)
        case["case_id"] = "CASE-PRIMARY"
        for source in case["sources"]:
            if source["source_id"] in {"SRC-4", "SRC-5"}:
                source["primary_source_id"] = "SRC-3"
        svc, _ = self._fresh(case)
        try:
            job = svc.ask(HUMAN, "CASE-PRIMARY", self.q["Q1"], "primary")
            edge = next(e for e in job["finding"]["edges"] if e["from"] == "ACCT-B1" and e["to"] == "ACCT-C1")
            self.assertEqual(edge["independent_sources"], 1)
            bundle = svc.export_bundle(job["job_id"])
            self.assertEqual(bundle["uncertainty_assessments"][0]["corroboration_level"]["independent_source_count"], 1)
        finally:
            svc.close()

    def test_verifier_requires_holder_and_edge_evidence(self) -> None:
        q1 = copy.deepcopy(self.ask("Q1")["finding"])
        q1["citations"] = [c for c in q1["citations"] if c["assertion_id"] != "AS-01"]
        self.assertFalse(verify_finding(q1, self.case)["ok"])
        outflow = copy.deepcopy(self.svc.ask(HUMAN, self.case["case_id"], {"kind": "outflows", "entity": {"registry_id": "FX-REG-2002"}}, "outflow-empty")["finding"])
        outflow["edges"], outflow["citations"] = [], []
        self.assertFalse(verify_finding(outflow, self.case)["ok"])

    def test_superseded_worker_writes_no_retry_trace_after_takeover(self) -> None:
        job = self.svc.submit(HUMAN, self.case["case_id"], self.q["Q1"], "stale-retry")
        job_id = job["job_id"]
        real_call = self.svc._call_step

        def takeover_then_fail(step, *args):
            if step == "search":
                other = InvestigationService(self.db, sleep=lambda _s: None, lease_seconds=0)
                try:
                    finished = other.run(job_id)
                    other.review(HUMAN, job_id, "approve", "ok", finished["finding_hash"])
                finally:
                    other.close()
                raise TransientToolError("late transient")
            return real_call(step, *args)

        self.svc._call_step = takeover_then_fail
        with self.assertRaises(StateConflict):
            self.svc.run(job_id)
        events = [e["event"] for e in self.svc.trace(job_id)]
        self.assertNotIn("step_retry", events[events.index("job_reviewed"):])

    def test_recover_reports_only_jobs_it_actually_resumed(self) -> None:
        with self.assertRaises(SimulatedCrash):
            self.ask("Q1", key="recover-race", faults={"assess": ["crash"]})
        job_id = self.svc.find_job(HUMAN, "recover-race")["job_id"]
        self.svc.close()
        self.svc = InvestigationService(self.db, sleep=lambda _s: None, lease_seconds=0)
        real = self.svc._run

        def finished_elsewhere_first(jid, **kwargs):
            other = InvestigationService(self.db, sleep=lambda _s: None, lease_seconds=0)
            try:
                other.run(jid)
            finally:
                other.close()
            return real(jid, **kwargs)

        self.svc._run = finished_elsewhere_first
        self.assertEqual(self.svc.recover(), [])
        self.assertEqual(self.svc.get_job(job_id)["status"], "awaiting_review")

    def test_same_key_ask_returns_the_job_when_another_worker_holds_it(self) -> None:
        real_submit = self.svc.submit

        def submit_then_claimed_elsewhere(*args):
            job = real_submit(*args)
            other = InvestigationService(self.db, sleep=lambda _s: None, lease_seconds=3600)
            try:
                with self.assertRaises(SimulatedCrash):
                    other.run(job["job_id"], faults={"search": ["crash"]})
            finally:
                other.close()
            return job

        self.svc.submit = submit_then_claimed_elsewhere
        result = self.svc.ask(HUMAN, self.case["case_id"], self.q["Q1"], "claimed-elsewhere")
        self.assertFalse(result["replayed"])  # it was the original submission; another worker just holds it
        self.assertEqual(result["status"], "running")

    def test_actor_and_key_validation(self) -> None:
        with self.assertRaises(InvalidRequest):
            Principal(kind="human", actor_id="analyst-review\n")
        db = self.tmp / "cli-validation.db"
        for argv in (["--actor-id", "bad id", "status", "--job", "x"], ["ask", "--case-file", str(CASE_PATH), "--question-id", "Q1", "--key", ""]):
            completed = subprocess.run([sys.executable, "-m", "osint_forge.investigation", "--db", str(db), *argv], cwd=ROOT, capture_output=True, text=True, timeout=120)
            self.assertEqual(completed.returncode, 2, completed.stderr)
            self.assertIn("invalid_request", completed.stderr)
        probe = InvestigationService(db)
        try:
            self.assertEqual(probe.conn.execute("SELECT COUNT(*) FROM cases").fetchone()[0], 0)
        finally:
            probe.close()

    def test_verify_refuses_a_file_that_is_not_a_case(self) -> None:
        job = self.ask("Q1")["job_id"]
        path = self.tmp / "case.json"
        # The empty object has the right shape, so the finding is checked against it and fails with exit 6.
        for text, expected in (("[]", 2), ('{"sources": [1]}', 2), ('{"sources": [{}]}', 2), ('{"entities": [{}]}', 2), ('{"assertions": [{"assertion_id": []}]}', 2), ("{}", 6)):
            path.write_text(text, encoding="utf-8")
            with self.subTest(case=text), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(investigation_main(["--db", str(self.db), "verify", "--job", job, "--case-file", str(path)]), expected)

    def test_job_receipts_carry_before_and_after_revisions(self) -> None:
        job = self.ask("Q1", key="revisions")
        self.svc.review(HUMAN, job["job_id"], "approve", "ok", job["finding_hash"])
        review = next(r for r in self.svc.receipts(job["job_id"]) if r["action"] == "review")
        self.assertIsNotNone(review["before_revision"])
        self.assertEqual(review["after_revision"], review["before_revision"] + 1)
        self.assertEqual(review["after_revision"], self.svc.get_job(job["job_id"])["revision"])


class SecondRecheckRegressionTests(_Base):
    """Regressions for the second recheck; each failed before its fix."""

    def _fresh(self, case: dict) -> InvestigationService:
        svc = InvestigationService(self.tmp / f"{case['case_id']}.db", sleep=lambda _s: None)
        svc.ingest_case(HUMAN, case)
        return svc

    def test_verifier_rebinds_each_fact_to_its_own_quote(self) -> None:
        finding = self.ask("Q1")["finding"]
        holder_swap = copy.deepcopy(self.case)
        as01 = next(a for a in holder_swap["assertions"] if a["assertion_id"] == "AS-01")
        as01["citation"]["quote"] = "Ledger ACCT-B1 is held by Bayside Logistics Company"
        tampered = copy.deepcopy(finding)
        for c in tampered["citations"]:
            if c["assertion_id"] == "AS-01":
                c["quote"] = as01["citation"]["quote"]
        self.assertFalse(verify_finding(tampered, holder_swap)["ok"])
        short = copy.deepcopy(self.case)
        as06 = next(a for a in short["assertions"] if a["assertion_id"] == "AS-06")
        as06["citation"]["quote"] = "On 2026-03-02 ledger ACCT-A1 transferred"
        tampered = copy.deepcopy(finding)
        for c in tampered["citations"]:
            if c["assertion_id"] == "AS-06":
                c["quote"] = as06["citation"]["quote"]
        self.assertFalse(verify_finding(tampered, short)["ok"])

    def test_verifier_accepts_an_unattributed_intermediate_ledger(self) -> None:
        case = copy.deepcopy(self.case)
        case["case_id"] = "CASE-NOHOLDER"
        case["assertions"] = [a for a in case["assertions"] if a["assertion_id"] != "AS-02"]
        svc = self._fresh(case)
        try:
            finding = svc.ask(HUMAN, "CASE-NOHOLDER", self.q["Q1"], "noholder")["finding"]
        finally:
            svc.close()
        self.assertEqual(finding["path_entities"], ["ORG-A", None, "ORG-C"])
        self.assertTrue(verify_finding(finding, case)["ok"], verify_finding(finding, case))

    def test_case_ids_cannot_collide_with_job_ids(self) -> None:
        job = self.ask("Q1", key="collide")
        clash = copy.deepcopy(self.case)
        clash["case_id"] = job["job_id"]
        with self.assertRaises(InvalidRequest):
            self.svc.ingest_case(HUMAN, clash)

    def test_replay_reports_an_engine_version_mismatch(self) -> None:
        job = self.ask("Q1", key="old-engine")
        stored = json.loads(self.svc.conn.execute("SELECT finding_json FROM jobs WHERE job_id=?", (job["job_id"],)).fetchone()[0])
        stored.pop("engine_version")
        with self.svc._tx():
            self.svc.conn.execute("UPDATE jobs SET finding_json=? WHERE job_id=?", (json.dumps(stored), job["job_id"]))
        result = self.svc.replay(job["job_id"])
        self.assertFalse(result["match"])
        self.assertEqual(result["reason"], "engine_version_mismatch")

    def test_a_malformed_citation_is_never_stored_verbatim(self) -> None:
        case = copy.deepcopy(self.case)
        case["case_id"] = "CASE-BADCITE"
        case["entities"].append({"entity_id": "ORG-Q", "name": "Quay Holdings Company", "registry_id": "FX-REG-7000", "citation": "see marker-epsilon@example.invalid"})
        svc = self._fresh(case)
        db = Path(svc.db_path)
        try:
            self.assertIn("ORG-Q", svc._graph("CASE-BADCITE").rejected)
        finally:
            svc.close()
        self.assertNotIn(b"marker-epsilon", db.read_bytes())

    def test_malformed_ancestry_metadata_is_refused_at_ingest(self) -> None:
        case = copy.deepcopy(self.case)
        case["case_id"] = "CASE-BADMETA"
        next(s for s in case["sources"] if s["source_id"] == "SRC-4")["primary_source_id"] = ["SRC-3"]
        with self.assertRaises(InvalidRequest):
            self.svc.ingest_case(HUMAN, case)

    def test_a_field_of_the_wrong_type_is_refused_or_rejected_at_ingest(self) -> None:
        def damaged(part: str, field: str, wrong: object, kind: str | None = None) -> dict:
            case = copy.deepcopy(self.case)
            case["case_id"] = "CASE-WRONGTYPE"
            record = next(item for item in case[part] if kind in (None, item.get("type")))
            record[field] = wrong
            return case

        for wrong in ([], {}, [1]):
            with self.subTest(field="source kind", wrong=wrong), self.assertRaisesRegex(InvalidRequest, "unsupported source kind"):
                CaseGraph.build(damaged("sources", "kind", wrong))
        for wrong in (True, 10**400, -1, "1", None, float("nan")):
            with self.subTest(field="reliability", wrong=str(wrong)[:9]), self.assertRaisesRegex(InvalidRequest, "reliability must be within"):
                CaseGraph.build(damaged("sources", "reliability", wrong))
        for field, kind, wrongs, reason in (
            ("type", None, ([], {}, [1]), "unsupported_type"),
            ("entity", "controls", ([], {}, [1]), "unknown_entity"),
            ("amount", "transfer", (10**400, float("inf"), "x", [1], True), "structured_fields_not_in_quote"),
            ("from_mention", "entity_transfer", (5, "x", [1], True), "structured_fields_not_in_quote"),
            ("to_mention", "entity_transfer", (5, "x", [1], True), "structured_fields_not_in_quote"),
        ):
            for wrong in wrongs:
                with self.subTest(field=field, wrong=str(wrong)[:9]):
                    case = damaged("assertions", field, wrong, kind)
                    changed = next(new for new, old in zip(case["assertions"], self.case["assertions"], strict=True) if new != old)
                    self.assertEqual(CaseGraph.build(case).rejected[changed["assertion_id"]], reason)

    def test_an_unexpected_step_error_fails_the_job_instead_of_stranding_it(self) -> None:
        job = self.ask("Q1", key="bug", faults={"assess": ["bug"]})
        self.assertEqual(job["status"], "failed")
        self.assertIn("internal_error", job["error"])

    def test_ledger_ids_and_amounts_match_as_whole_tokens(self) -> None:
        case = copy.deepcopy(self.case)
        case["case_id"] = "CASE-TOKENS"
        case["sources"].append({"source_id": "SRC-T", "kind": "document", "title": "synthetic token note", "publisher": "x", "domain": "x.example", "published_at": "2026-03-07", "reliability": 0.5,
                                "text": "On 2026-03-07 ledger ACCT-A1 paid 500 units to ledger ACCT-A10. On 2026-03-08 ledger ACCT-B10 paid 700 units to ledger ACCT-C1. On 2026-03-09 ledger ACCT-C1 paid -120000 units to ledger ACCT-E1."})
        case["assertions"] += [
            {"assertion_id": "AS-T1", "type": "transfer", "from_account": "ACCT-A1", "to_account": "ACCT-A10", "amount": 500, "date": "2026-03-07", "citation": {"source_id": "SRC-T", "quote": "On 2026-03-07 ledger ACCT-A1 paid 500 units to ledger ACCT-A10"}},
            {"assertion_id": "AS-T2", "type": "transfer", "from_account": "ACCT-B1", "to_account": "ACCT-C1", "amount": 700, "date": "2026-03-08", "citation": {"source_id": "SRC-T", "quote": "On 2026-03-08 ledger ACCT-B10 paid 700 units to ledger ACCT-C1"}},
            {"assertion_id": "AS-T3", "type": "transfer", "from_account": "ACCT-C1", "to_account": "ACCT-E1", "amount": 120000, "date": "2026-03-09", "citation": {"source_id": "SRC-T", "quote": "On 2026-03-09 ledger ACCT-C1 paid -120000 units to ledger ACCT-E1"}},
        ]
        svc = self._fresh(case)
        try:
            graph = svc._graph("CASE-TOKENS")
            self.assertIn("AS-T1", graph.accepted)
            self.assertEqual(graph.rejected["AS-T2"], "structured_fields_not_in_quote")
            self.assertEqual(graph.rejected["AS-T3"], "structured_fields_not_in_quote")
        finally:
            svc.close()

    def test_an_incomplete_v2_store_is_refused_at_open(self) -> None:
        self.svc.close()
        import sqlite3

        raw = sqlite3.connect(self.db)
        raw.execute("ALTER TABLE receipts DROP COLUMN after_revision")
        raw.commit()
        raw.close()
        with self.assertRaises(StateConflict):
            InvestigationService(self.db)
        self.svc = InvestigationService(self.tmp / "replacement.db", sleep=lambda _s: None)

    def test_ask_keeps_the_submission_replay_flag(self) -> None:
        real_submit = self.svc.submit

        def submit_then_cancelled_elsewhere(*args):
            job = real_submit(*args)
            other = InvestigationService(self.db, sleep=lambda _s: None)
            try:
                other.cancel(HUMAN, job["job_id"])
            finally:
                other.close()
            return job

        self.svc.submit = submit_then_cancelled_elsewhere
        result = self.svc.ask(HUMAN, self.case["case_id"], self.q["Q1"], "first-ask")
        self.assertFalse(result["replayed"])
        self.assertEqual(result["status"], "cancelled")

    def test_retry_that_loses_its_claim_returns_current_state(self) -> None:
        job_id = self.ask("Q1", key="retry-claim", faults={"search": ["transient"] * 5})["job_id"]
        real_run = self.svc.run

        def claimed_elsewhere(jid, **kwargs):
            other = InvestigationService(self.db, sleep=lambda _s: None, lease_seconds=3600)
            try:
                with self.assertRaises(SimulatedCrash):
                    other.run(jid, faults={"search": ["crash"]})
            finally:
                other.close()
            return real_run(jid, **kwargs)

        self.svc.run = claimed_elsewhere
        result = self.svc.retry(HUMAN, job_id)
        self.assertEqual(result["status"], "running")

    def test_recover_does_not_start_a_requeued_job(self) -> None:
        with self.assertRaises(SimulatedCrash):
            self.ask("Q1", key="requeue", faults={"assess": ["crash"]})
        job_id = self.svc.find_job(HUMAN, "requeue")["job_id"]
        self.svc.close()
        self.svc = InvestigationService(self.db, sleep=lambda _s: None, lease_seconds=0)
        with self.svc._tx():
            self.svc.conn.execute("UPDATE jobs SET status='queued' WHERE job_id=?", (job_id,))
        # Simulate a scan taken while the job was still orphaned and running.
        self.svc._recovery_candidates = lambda: [job_id]
        self.assertEqual(self.svc.recover(), [])
        self.assertEqual(self.svc.get_job(job_id)["status"], "queued")


class BenchmarkTests(unittest.TestCase):
    def test_small_benchmark_runs_and_reports_latency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            report = run_benchmark(sizes=[40], queries=20, work_dir=Path(tmp))
        size = report["sizes"][0]
        self.assertEqual(size["organizations"], 40)
        for key in ("ingest_seconds", "path_p50_ms", "path_p95_ms", "retrieval_p50_ms"):
            self.assertIn(key, size)
        self.assertEqual(report["reference"]["question_accuracy"], 1.0)


if __name__ == "__main__":
    unittest.main()
