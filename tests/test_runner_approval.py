from __future__ import annotations

import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from runner.approval import GovernedReviewPromoter, ReviewDecisionError
from runner.cli import main
from runner.harness import GovernedSkillRunner, sha256_file
from runner.ledger import ArtifactLedger
from runner.schema_tools import validate_payload_against_schema


FIXTURE_SKILL = Path("tests") / "fixtures" / "runner" / "sample_skill.md"


class GovernedRunnerApprovalTests(unittest.TestCase):
    def test_approval_creates_execution_plan_without_live_ingestion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._seed_schemas(tmp_path)
            run_result = GovernedSkillRunner(tmp_path).run(FIXTURE_SKILL, allow_live_ingestion=True)

            run_state_before = self._read_json(run_result.run_state_path)
            self.assertEqual(run_state_before["status"], "needs_review")

            decision_result = GovernedReviewPromoter(tmp_path).decide(
                run_result.run_id,
                decision="approved",
                reviewer="unit-test",
                note="Approved for plan creation only.",
            )

            self.assertIsNotNone(decision_result.execution_plan_path)
            decision = self._read_json(decision_result.review_decision_path)
            plan = self._read_json(decision_result.execution_plan_path)
            run_state_after = self._read_json(run_result.run_state_path)
            self.assertEqual(decision["decision"], "approved")
            self.assertTrue(decision["creates_execution_plan"])
            self.assertEqual(plan["execution_mode"], "governed_plan_only")
            self.assertFalse(plan["live_ingestion_enabled"])
            self.assertFalse(plan["live_ingestion_attempted"])
            self.assertTrue(plan["requires_human_execution_review"])
            self.assertEqual(run_state_after["status"], "approved")
            self.assertFalse(run_state_after["live_ingestion_enabled"])
            self.assertEqual(len(run_state_after["review_history"]), 1)
            artifact_summary = run_result.artifact_summary_path.read_text(encoding="utf-8")
            self.assertIn("Review state: `approved`", artifact_summary)
            self.assertIn(decision_result.review_decision_path.name, artifact_summary)
            self.assertIn(decision_result.execution_plan_path.name, artifact_summary)
            self.assertIn(sha256_file(run_result.run_state_path), artifact_summary)
            ledger_records = ArtifactLedger(tmp_path).read_records()
            self.assertEqual(
                [record["record_type"] for record in ledger_records[-3:]],
                ["ReviewDecision", "StateTransition", "ExecutionPlan"],
            )
            self.assertEqual(ledger_records[-2]["payload"]["from_status"], "needs_review")
            self.assertEqual(ledger_records[-2]["payload"]["to_status"], "approved")
            self._assert_schema_valid(tmp_path, "review_decision.schema.json", decision)
            self._assert_schema_valid(tmp_path, "execution_plan.schema.json", plan)
            self._assert_schema_valid(tmp_path, "run_state.schema.json", run_state_after)

    def test_approve_cli_records_default_approved_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._seed_schemas(tmp_path)
            run_result = GovernedSkillRunner(tmp_path).run(FIXTURE_SKILL)

            with redirect_stdout(StringIO()):
                exit_code = main(["approve", "--run-id", run_result.run_id, "--project-root", str(tmp_path)])

            run_state = self._read_json(run_result.run_state_path)
            plan_path = Path(run_state["execution_plan_path"])
            decision_path = Path(run_state["review_decision_path"])
            self.assertEqual(exit_code, 0)
            self.assertEqual(run_state["status"], "approved")
            self.assertTrue(plan_path.exists())
            self.assertTrue(decision_path.exists())
            self._assert_schema_valid(tmp_path, "run_state.schema.json", run_state)

    def test_rejection_updates_run_state_from_needs_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._seed_schemas(tmp_path)
            run_result = GovernedSkillRunner(tmp_path).run(FIXTURE_SKILL)
            promoter = GovernedReviewPromoter(tmp_path)

            decision_result = promoter.decide(run_result.run_id, decision="rejected", reviewer="reviewer", note="Scope still too broad.")

            decision = self._read_json(decision_result.review_decision_path)
            run_state = self._read_json(run_result.run_state_path)
            self.assertEqual(run_state["status"], "rejected")
            self.assertNotIn("execution_plan_path", decision)
            self.assertEqual([item["decision"] for item in run_state["review_history"]], ["rejected"])
            self.assertEqual(len(decision["review_history"]), 1)
            self._assert_schema_valid(tmp_path, "review_decision.schema.json", decision)
            self._assert_schema_valid(tmp_path, "run_state.schema.json", run_state)

    def test_changes_requested_creates_revision_note(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._seed_schemas(tmp_path)
            run_result = GovernedSkillRunner(tmp_path).run(FIXTURE_SKILL)

            decision_result = GovernedReviewPromoter(tmp_path).decide(
                run_result.run_id,
                decision="changes_requested",
                reviewer="unit-test",
                note="Add a narrower source boundary before approval.",
            )

            self.assertIsNotNone(decision_result.revision_note_path)
            revision_note = decision_result.revision_note_path.read_text(encoding="utf-8")
            run_state = self._read_json(run_result.run_state_path)
            self.assertIn("Add a narrower source boundary before approval.", revision_note)
            self.assertIn("Live ingestion remains disabled.", revision_note)
            self.assertEqual(run_state["status"], "changes_requested")
            self.assertEqual(run_state["revision_note_path"], str(decision_result.revision_note_path))
            ledger_records = ArtifactLedger(tmp_path).read_records()
            self.assertEqual(
                [record["record_type"] for record in ledger_records[-2:]],
                ["ReviewDecision", "StateTransition"],
            )
            self.assertEqual(ledger_records[-2]["metadata"]["decision"], "changes_requested")
            self.assertEqual(ledger_records[-1]["payload"]["to_status"], "changes_requested")
            self._assert_schema_valid(tmp_path, "run_state.schema.json", run_state)

    def test_repeated_decisions_are_rejected_after_terminal_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._seed_schemas(tmp_path)
            run_result = GovernedSkillRunner(tmp_path).run(FIXTURE_SKILL)
            promoter = GovernedReviewPromoter(tmp_path)
            promoter.decide(run_result.run_id, decision="approved", reviewer="unit-test")

            with self.assertRaisesRegex(ReviewDecisionError, "terminal"):
                promoter.decide(run_result.run_id, decision="rejected", reviewer="unit-test")

            run_state = self._read_json(run_result.run_state_path)
            self.assertEqual(run_state["status"], "approved")
            self.assertEqual([item["decision"] for item in run_state["review_history"]], ["approved"])

    def test_changes_requested_requires_revised_run_before_later_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._seed_schemas(tmp_path)
            run_result = GovernedSkillRunner(tmp_path).run(FIXTURE_SKILL)
            promoter = GovernedReviewPromoter(tmp_path)
            promoter.decide(run_result.run_id, decision="changes_requested", reviewer="unit-test")

            with self.assertRaisesRegex(ReviewDecisionError, "revised run"):
                promoter.decide(run_result.run_id, decision="approved", reviewer="unit-test")

            run_state = self._read_json(run_result.run_state_path)
            self.assertEqual(run_state["status"], "changes_requested")
            self.assertEqual([item["decision"] for item in run_state["review_history"]], ["changes_requested"])

    def test_a_refused_decision_leaves_no_files_behind(self) -> None:
        def drop_summary(root: Path, run_state: Path) -> None:
            state = self._read_json(run_state)
            del state["summary"]
            run_state.write_text(json.dumps(state), encoding="utf-8")

        def break_project_state(root: Path, run_state: Path) -> None:
            (root / "runs" / "run_state.json").write_text("{", encoding="utf-8")

        def break_ledger(root: Path, run_state: Path) -> None:
            ArtifactLedger(root).ledger_path.write_text("{", encoding="utf-8")

        def drop_plan_schema(root: Path, run_state: Path) -> None:
            (root / "schemas" / "execution_plan.schema.json").unlink()

        for name, damage in (("run state", drop_summary), ("project state", break_project_state), ("ledger", break_ledger), ("plan schema", drop_plan_schema)):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                self._seed_schemas(tmp_path)
                run_result = GovernedSkillRunner(tmp_path).run(FIXTURE_SKILL)
                damage(tmp_path, run_result.run_state_path)
                before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}

                with redirect_stderr(StringIO()) as error:
                    code = main(["approve", "--run-id", run_result.run_id, "--project-root", str(tmp_path)])

                self.assertEqual(code, 2)
                self.assertTrue(error.getvalue().startswith("runner error: "), error.getvalue())
                self.assertEqual({path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}, before)

    def test_a_run_that_starts_during_an_approval_stays_the_current_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._seed_schemas(tmp_path)
            runner = GovernedSkillRunner(tmp_path)
            first = runner.run(FIXTURE_SKILL)
            write_text = Path.write_text
            newer = []

            def write_and_start_a_run(path: Path, *args: object, **kwargs: object) -> int:
                written = write_text(path, *args, **kwargs)
                if path.name.endswith(".execution_plan.json") and not newer:
                    newer.append(runner.run(FIXTURE_SKILL).run_id)
                return written

            with mock.patch.object(Path, "write_text", write_and_start_a_run):
                GovernedReviewPromoter(tmp_path).decide(first.run_id, decision="approved", reviewer="unit-test")

            self.assertEqual(self._read_json(tmp_path / "runs" / "run_state.json")["run_id"], newer[0])
            self.assertEqual(self._read_json(first.run_state_path)["status"], "approved")

    def test_a_problem_after_saving_says_so_and_stops_no_other_step(self) -> None:
        def break_state(root: Path) -> Path:
            path = root / "runs" / "run_state.json"
            path.write_bytes(b"")  # what a reader sees while another run replaces the file
            return path

        def break_ledger(root: Path) -> Path:
            path = ArtifactLedger(root).ledger_path
            path.write_bytes(b"{")
            return path

        def block_state(root: Path) -> Path:
            path = root / "runs" / "run_state.json"
            path.unlink()
            path.mkdir()
            return path

        def block_summary(root: Path) -> Path:
            path = next((root / "runs").glob("*/artifact_summary.md"))
            path.unlink()
            path.mkdir()
            return path

        def misname_summary(root: Path) -> Path:
            path = next((root / "runs").glob("*/artifact_summary.md"))
            refresh = GovernedReviewPromoter._refresh_artifact_summary

            def with_a_bad_name(promoter: GovernedReviewPromoter, *, run_state_path: Path, run_state: dict) -> None:
                refresh(promoter, run_state_path=run_state_path, run_state={**run_state, "artifact_summary_path": "a\0b"})

            patch = mock.patch.object(GovernedReviewPromoter, "_refresh_artifact_summary", with_a_bad_name)
            patch.start()
            self.addCleanup(patch.stop)
            return path

        for damage, part in (
            (break_state, "the project-wide state was not updated"),
            (block_state, "the project-wide state was not updated"),
            (block_summary, "the artifact summary was not updated"),
            (break_ledger, "the artifact ledger was not updated"),
            (misname_summary, "the artifact summary was not updated"),
        ):
            with self.subTest(damage.__name__), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                self._seed_schemas(tmp_path)
                run_result = GovernedSkillRunner(tmp_path).run(FIXTURE_SKILL)
                recorded = len(ArtifactLedger(tmp_path).read_records())
                write_text = Path.write_text

                def write_then_damage(path: Path, *args: object, damage: object = damage, root: Path = tmp_path, write: object = write_text, **kwargs: object) -> int:
                    written = write(path, *args, **kwargs)
                    if path.name == "run_state.json" and path.parent.name != "runs":  # the last file of the decision itself
                        damage(root)
                    return written

                with mock.patch.object(Path, "write_text", write_then_damage), redirect_stderr(StringIO()) as error:
                    code = main(["approve", "--run-id", run_result.run_id, "--project-root", str(tmp_path)])

                self.assertEqual(code, 1)
                self.assertIn(f"runner error: the decision was saved, but {part}", error.getvalue())
                self.assertEqual(self._read_json(run_result.run_state_path)["status"], "approved")
                if damage is not break_ledger:
                    self.assertEqual(len(ArtifactLedger(tmp_path).read_records()), recorded + 3)
                if damage not in (break_state, block_state):
                    self.assertEqual(self._read_json(tmp_path / "runs" / "run_state.json")["status"], "approved")

    def test_a_failed_write_is_not_reported_as_a_refusal(self) -> None:
        # By then the decision may be partly saved, so it must not look like nothing happened.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._seed_schemas(tmp_path)
            run_result = GovernedSkillRunner(tmp_path).run(FIXTURE_SKILL)
            write_text = Path.write_text

            def fail_on_the_decision(path: Path, *args: object, **kwargs: object) -> int:
                if path.name.endswith(".review_decision.json"):
                    raise OSError("disk full")
                return write_text(path, *args, **kwargs)

            with mock.patch.object(Path, "write_text", fail_on_the_decision), self.assertRaisesRegex(OSError, "disk full"):
                main(["approve", "--run-id", run_result.run_id, "--project-root", str(tmp_path)])

    def test_run_id_path_traversal_is_rejected_before_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._seed_schemas(tmp_path)
            run_result = GovernedSkillRunner(tmp_path).run(FIXTURE_SKILL)
            promoter = GovernedReviewPromoter(tmp_path)

            unsafe_run_ids = [
                f"{run_result.run_id}/child",
                f"{run_result.run_id}\\child",
                f"../{run_result.run_id}",
                f"{run_result.run_id}..",
                str(tmp_path / "runs" / run_result.run_id),
                f"C:{run_result.run_id}",
            ]
            for unsafe_run_id in unsafe_run_ids:
                with self.subTest(unsafe_run_id=unsafe_run_id):
                    with self.assertRaisesRegex(ReviewDecisionError, "run_id"):
                        promoter.decide(unsafe_run_id, decision="approved", reviewer="unit-test")

            run_state = self._read_json(run_result.run_state_path)
            self.assertEqual(run_state["status"], "needs_review")
            self.assertNotIn("review_history", run_state)

    def test_run_id_must_be_existing_direct_run_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._seed_schemas(tmp_path)
            runs_root = tmp_path / "runs"
            nested = runs_root / "parent" / "child"
            nested.mkdir(parents=True, exist_ok=True)
            (nested / "run_state.json").write_text("{}", encoding="utf-8")

            promoter = GovernedReviewPromoter(tmp_path)

            with self.assertRaisesRegex(ReviewDecisionError, "path separators"):
                promoter.decide("parent/child", decision="approved", reviewer="unit-test")
            with self.assertRaisesRegex(ReviewDecisionError, "not found"):
                promoter.decide("missing-run", decision="approved", reviewer="unit-test")

    def test_run_state_schema_supports_lifecycle_statuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            self._seed_schemas(tmp_path)
            run_result = GovernedSkillRunner(tmp_path).run(FIXTURE_SKILL)
            run_state = self._read_json(run_result.run_state_path)

            for status in (
                "needs_review",
                "approved",
                "rejected",
                "changes_requested",
                "execution_plan_created",
            ):
                candidate = dict(run_state)
                candidate["status"] = status
                self._assert_schema_valid(tmp_path, "run_state.schema.json", candidate)

    def _seed_schemas(self, tmp_path: Path) -> None:
        source_root = Path(__file__).resolve().parent.parent / "schemas"
        target_root = tmp_path / "schemas"
        target_root.mkdir(parents=True, exist_ok=True)
        for schema_path in source_root.glob("*.json"):
            target = target_root / schema_path.name
            target.write_text(schema_path.read_text(encoding="utf-8"), encoding="utf-8")
        source_skill = Path(__file__).resolve().parent.parent / FIXTURE_SKILL
        target_skill = tmp_path / FIXTURE_SKILL
        target_skill.parent.mkdir(parents=True, exist_ok=True)
        target_skill.write_text(source_skill.read_text(encoding="utf-8"), encoding="utf-8")

    def _read_json(self, path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8"))

    def _assert_schema_valid(self, project_root: Path, schema_name: str, payload: dict) -> None:
        validate_payload_against_schema(project_root / "schemas", schema_name, payload)


if __name__ == "__main__":
    unittest.main()
