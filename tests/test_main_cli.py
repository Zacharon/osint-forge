from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from osint_forge.api.app import main as api_main
from osint_forge.investigation import InvestigationService
from osint_forge.main import main
from osint_forge.ontology import SQLiteOntologyStore
from osint_forge.orchestrator.mission_store import MissionStore
from osint_forge.review.review_cli import main as review_main
from osint_forge.sqlite_setup import close_on_error


FIXTURES = Path(__file__).parent / "fixtures" / "gdelt"
LIVE_SAMPLE = Path(__file__).parent / "fixtures" / "live" / "gdelt_live_map_events.json"
REGISTRY = Path(__file__).resolve().parents[1] / "config" / "source_registry.json"
SAT_ARTIFACTS = (
    "output/sat/ach-evidence-matrix.md",
    "output/sat/devil-advocate-counterarguments.md",
)

SAMPLE_RUN = ("--live", "--confirm-live", "--checklist-approved", "--gdelt-live-fixture", str(LIVE_SAMPLE))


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

    def live_map(self, mission: str, *flags: str) -> tuple[int, dict]:
        """Never reaches the network: without the sample file the run is refused, and with it nothing is fetched."""
        with mock.patch("osint_forge.ingestion.live_pipeline.GDELTDocFetcher", side_effect=AssertionError("network fetch")):
            return self.run_cli("live-map", "--mission", mission, "--query", "port delays", "--source-registry", str(REGISTRY), *flags)

    def saved_rows(self) -> dict[str, list[dict]]:
        store = MissionStore("forge.db")
        try:
            tables = [row["name"] for row in store.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            return {name: [dict(row) for row in store.conn.execute(f"SELECT * FROM {name}")] for name in tables}  # noqa: S608 - names from the database itself
        finally:
            store.close()

    @staticmethod
    def saved_files() -> dict[str, bytes]:
        return {path.as_posix(): path.read_bytes() for path in Path("workspace").rglob("*") if path.is_file()}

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

    def test_discover_sources_compares_with_a_saved_snapshot(self) -> None:
        Path("hub.html").write_text(
            '<h2>News</h2><a href="https://a.example/">A</a><a href="https://b.example/">B</a><h2>Maps</h2><a href="https://c.example/">C</a>',
            encoding="utf-8",
        )
        call = ("discover-sources", "--hub-url", "https://hub.example/", "--hub-id", "hub", "--html-file", "hub.html")
        _, first = self.run_cli(*call)
        self.assertNotIn("diff", first)
        Path("saved.json").write_text(json.dumps(first), encoding="utf-8")
        _, unchanged = self.run_cli(*call, "--previous-snapshot", "saved.json")
        self.assertEqual(unchanged["diff"], {"added_urls": [], "removed_urls": [], "changed_categories": []})

        # Only the address is needed. A link saved without a category counts as having an empty one.
        links = [{"url": "https://b.example/"}, {"url": "https://c.example/", "category": "Geo"}, {"url": "https://old.example/"}]
        Path("saved.json").write_text(json.dumps({"links": links}), encoding="utf-8")
        code, result = self.run_cli(*call, "--previous-snapshot", "saved.json")
        self.assertEqual(code, 0)
        self.assertEqual(
            result["diff"],
            {
                "added_urls": ["https://a.example/"],
                "removed_urls": ["https://old.example/"],
                "changed_categories": [
                    {"url": "https://b.example/", "previous_category": "", "current_category": "News"},
                    {"url": "https://c.example/", "previous_category": "Geo", "current_category": "Maps"},
                ],
            },
        )

    def test_live_run_without_flags_is_refused_with_exit_1(self) -> None:
        code, result = self.live_map("m-live")
        self.assertEqual((code, result["status"]), (1, "governance_blocked"))

    def test_mission_commands_refuse_a_mission_that_live_map_started(self) -> None:
        self.live_map("m-refused")
        self.assertEqual(self.live_map("m-loaded", *SAMPLE_RUN)[1]["accepted_events"], 1)
        before = self.saved_rows(), self.saved_files()
        for mission in ("m-refused", "m-loaded"):
            for command in (("resume",), ("report",), ("dry-run", "--query", "q", "--gdelt-fixture-dir", str(FIXTURES))):
                with self.subTest(mission=mission, command=command[0]):
                    code, result = self.run_cli(*command, "--mission", mission)
                    self.assertEqual((code, result["status"]), (1, "wrong_mission_type"))
                    self.assertIn(mission, result["reason"])
        self.assertEqual((self.saved_rows(), self.saved_files()), before)

    def test_live_map_refuses_a_mission_that_a_dry_run_started(self) -> None:
        self.complete_mission()
        files, before = self.saved_files(), self.saved_rows()
        code, result = self.live_map("m-cli", *SAMPLE_RUN)
        self.assertEqual((code, result["status"], result["accepted_events"]), (1, "wrong_mission_type", 0))
        self.assertIn("m-cli", result["reason"])
        after = self.saved_rows()
        added = after["governance_events"][len(before["governance_events"]) :]
        self.assertEqual([row["event_type"] for row in added], ["LIVE_INGESTION_DENIED"])
        for rows in (before, after):
            del rows["governance_events"], rows["sqlite_sequence"]
        self.assertEqual((after, self.saved_files()), (before, files))
        self.assertEqual(self.run_cli("report", "--mission", "m-cli")[1]["status"], "completed")

    def test_live_map_checks_the_source_and_the_flags_before_the_mission(self) -> None:
        self.dry_run()
        for flags, event in (
            ((*SAMPLE_RUN, "--source", "reddit"), "LIVE_DISABLED_SOURCE_ATTEMPT"),
            (("--live", "--confirm-live"), "LIVE_CHECKLIST_NOT_APPROVED"),
        ):
            with self.subTest(event=event):
                code, result = self.live_map("m-cli", *flags)
                self.assertEqual((code, result["status"]), (1, "governance_blocked"))
                self.assertEqual(self.saved_rows()["governance_events"][-1]["event_type"], event)

    def test_mission_commands_refuse_a_status_they_do_not_know(self) -> None:
        store = MissionStore("forge.db")
        store.create_mission("m-newer", "q", status="from_a_newer_version")
        store.close()
        for command in (("resume",), ("report",), ("dry-run", "--query", "q", "--gdelt-fixture-dir", str(FIXTURES))):
            with self.subTest(command=command[0]):
                code, result = self.run_cli(*command, "--mission", "m-newer")
                self.assertEqual((code, result["status"]), (1, "wrong_mission_type"))
                self.assertIn("from_a_newer_version", result["reason"])

    def test_live_map_can_run_again_on_its_own_mission(self) -> None:
        for accepted in (1, 0):
            code, result = self.live_map("m-live", *SAMPLE_RUN)
            self.assertEqual((code, result["status"], result["accepted_events"]), (0, "completed", accepted))
        self.assertEqual(len(self.saved_rows()["normalized_events"]), 1)

    def test_live_run_with_a_broken_registry_starts_no_mission(self) -> None:
        Path("broken.json").write_text("{", encoding="utf-8")
        for name, reason in (("broken.json", "broken.json is not valid JSON"), ("nope.json", "cannot read nope.json")):
            with self.subTest(registry=name):
                code, result = self.run_cli("live-map", "--mission", "m-live", "--query", "port delays", "--source-registry", name)
                self.assertEqual((code, result["status"]), (1, "governance_blocked"))
                self.assertIn(reason, result["reason"])
                self.assertFalse(Path("forge.db").exists())

    def test_a_database_that_cannot_be_opened_is_named_and_left_alone(self) -> None:
        Path("forge.db").write_text("This is text and not a database. " * 40, encoding="utf-8")
        before = Path("forge.db").read_bytes()
        code, result = self.run_cli("events")
        self.assertEqual((code, result["status"]), (1, "database_error"))
        self.assertIn("forge.db", result["reason"])
        self.assertEqual(Path("forge.db").read_bytes(), before)
        Path("forge.db").unlink()  # Windows refuses this while the file is still open

    def test_a_database_that_ends_up_unused_is_closed_again(self) -> None:
        Path("notes.txt").write_text("not a database, only some text", encoding="utf-8")
        opened = []
        connect = sqlite3.connect

        def remember(*args: object, **options: object) -> sqlite3.Connection:
            opened.append(connect(*args, **options))
            return opened[-1]

        for store in (MissionStore, SQLiteOntologyStore, InvestigationService):
            with self.subTest(store=store.__name__):
                with mock.patch.object(sqlite3, "connect", remember), self.assertRaises(sqlite3.DatabaseError):
                    store("notes.txt")
                with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
                    opened[-1].execute("SELECT 1")
        with mock.patch.object(sqlite3, "connect", remember), redirect_stderr(io.StringIO()) as error:
            self.assertEqual(api_main(["--db", "objects.db", "--port", "70000"]), 1)
        self.assertIn("api error: ", error.getvalue())
        with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
            opened[-1].execute("SELECT 1")
        self.assertEqual(len(opened), 4)

    def test_a_failed_close_does_not_hide_the_first_error(self) -> None:
        database = mock.Mock()
        database.close.side_effect = ValueError("close failed")
        with self.assertRaisesRegex(OSError, "port in use"), close_on_error(database):
            raise OSError("port in use")
        database.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
