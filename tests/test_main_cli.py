from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from osint_forge.main import main
from osint_forge.orchestrator.mission_store import MissionStore
from osint_forge.review.review_cli import main as review_main


FIXTURES = Path(__file__).parent / "fixtures" / "gdelt"
SAT_ARTIFACTS = (
    "output/sat/ach-evidence-matrix.md",
    "output/sat/devil-advocate-counterarguments.md",
)


class MainCliTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(directory.name)

    def run_cli(self, *args: str) -> tuple[int, dict]:
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["--db", "forge.db", *args])
        return code, json.loads(output.getvalue())

    def dry_run(self) -> tuple[int, dict]:
        return self.run_cli(
            "dry-run", "--mission", "m-cli", "--query", "Analyze public event trends", "--gdelt-fixture-dir", str(FIXTURES)
        )

    def complete_mission(self) -> None:
        self.dry_run()
        for path in SAT_ARTIFACTS:
            with redirect_stdout(io.StringIO()):
                code = review_main(["--db", "forge.db", "--mission", "m-cli", "approve", path, "--reviewer", "tester"])
            self.assertEqual(code, 0)
        code, result = self.run_cli("report", "--mission", "m-cli")
        self.assertEqual((code, result["status"]), (0, "completed"))

    def stored_status(self) -> str:
        store = MissionStore("forge.db")
        try:
            return store.load_resume_bundle("m-cli").mission["status"]
        finally:
            store.close()

    def test_events_without_a_mission_returns_an_empty_feed(self) -> None:
        code, result = self.run_cli("events")
        self.assertEqual(code, 0)
        self.assertEqual(result["events"], [])

    def test_report_before_approval_is_refused_without_a_traceback(self) -> None:
        self.dry_run()
        code, result = self.run_cli("report", "--mission", "m-cli")
        self.assertEqual((code, result["status"]), (1, "report_blocked"))
        self.assertIn("not approved", result["reason"])
        self.assertFalse(Path("workspace/m-cli/output/final-report.md").exists())
        self.assertEqual(self.stored_status(), "awaiting_review")

    def test_unknown_mission_is_refused_without_a_traceback(self) -> None:
        for command in ("resume", "report"):
            with self.subTest(command=command):
                code, result = self.run_cli(command, "--mission", "nope")
                self.assertEqual((code, result["status"]), (1, "mission_not_found"))

    def test_changed_artifact_blocks_every_command_without_a_traceback(self) -> None:
        self.dry_run()
        path = Path("workspace/m-cli") / SAT_ARTIFACTS[0]
        path.write_text(path.read_text(encoding="utf-8") + "changed\n", encoding="utf-8")
        for call in (
            self.dry_run,
            lambda: self.run_cli("resume", "--mission", "m-cli"),
            lambda: self.run_cli("report", "--mission", "m-cli"),
        ):
            code, result = call()
            self.assertEqual((code, result["status"]), (1, "resume_blocked_hash_mismatch"))
            self.assertIn(SAT_ARTIFACTS[0], result["reason"])

    def test_rerunning_a_completed_mission_keeps_it_completed(self) -> None:
        self.complete_mission()
        code, result = self.dry_run()
        self.assertEqual((code, result["status"]), (0, "completed"))
        self.assertEqual(self.stored_status(), "completed")

    def test_live_run_without_flags_is_refused_with_exit_1(self) -> None:
        registry = Path(__file__).resolve().parents[1] / "config" / "source_registry.json"
        code, result = self.run_cli(
            "live-map", "--mission", "m-live", "--query", "port delays", "--source-registry", str(registry)
        )
        self.assertEqual((code, result["status"]), (1, "governance_blocked"))


if __name__ == "__main__":
    unittest.main()
