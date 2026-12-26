"""Bad input must end in a short refusal and a non-zero exit code, never a Python traceback.

Every command in ``[project.scripts]`` needs cases here, so a new command cannot skip the rule.
Blind spots: only the inputs listed below are tried, a known traceback may change its cause unseen, nothing touches the network or PostgreSQL, and
commands run inside this process, where an exception leaving ``main`` is what a user sees as a traceback.
"""

from __future__ import annotations

import gc
import importlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import tomllib
import unittest
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REGISTRY = str(ROOT / "config" / "source_registry.json")
USGS_FEED = str(ROOT / "tests" / "fixtures" / "usgs" / "summary_feed.json")

# Commands that run as ``python -m`` and so are not in [project.scripts].
MODULE_COMMANDS = {
    "runner": "runner.cli:main",
    "runner.shared_contract": "runner.shared_contract:main",
    "check_registry": "osint_forge.ingestion.check_registry:main",
}

LIVE_MAP = ["live-map", "--mission", "m-live", "--query", "q", "--source-registry"]
DISCOVER = ["discover-sources", "--hub-url", "https://hub.example/", "--hub-id", "h", "--html-file"]
AGENT_CALL = ["agent-call", "--tool", "investigation.status", "--args"]

# command -> case -> arguments. The files named here are made by ``setUpClass``.
CASES: dict[str, dict[str, list[str]]] = {
    "osint-forge": {
        "dry-run: missing fixture folder": ["dry-run", "--mission", "m-1", "--query", "q", "--gdelt-fixture-dir", "nope"],
        "dry-run: not a database": ["--db", "text.db", "dry-run", "--mission", "m-1", "--query", "q"],
        "resume: unknown mission": ["resume", "--mission", "nope"],
        "report: unknown mission": ["report", "--mission", "nope"],
        "live-map: no live flags": [*LIVE_MAP, REGISTRY],
        "live-map: unknown source": [*LIVE_MAP, REGISTRY, "--source", "nope"],
        "live-map: missing registry": [*LIVE_MAP, "nope.json"],
        "live-map: registry is not JSON": [*LIVE_MAP, "broken.json"],
        "live-map: registry has no sources": [*LIVE_MAP, "object.json"],
        "live-map: registry is a list": [*LIVE_MAP, "list.json"],
        "live-map: registry source is not an object": [*LIVE_MAP, "numbers.json"],
        "live-map: not a database": ["--db", "text.db", *LIVE_MAP, REGISTRY],
        "dry-run: mission made by live-map": ["dry-run", "--mission", "m-live", "--query", "q"],
        "resume: mission made by live-map": ["resume", "--mission", "m-live"],
        "report: mission made by live-map": ["report", "--mission", "m-live"],
        "events: not a database": ["--db", "text.db", "events"],
        "events: time window is not a number": ["events", "--time-window-hours", "nan"],
        "events: time window is too long": ["events", "--time-window-hours", "1e308"],
        "events: missing database folder": ["--db", "nope/forge.db", "events"],
        "discover-sources: hub is not a web address": ["discover-sources", "--hub-url", "ftp://hub.example/", "--hub-id", "h"],
        "discover-sources: hub address is broken": ["discover-sources", "--hub-url", "https://[hub/", "--hub-id", "h"],
        "discover-sources: missing page": [*DISCOVER, "nope.html"],
        "discover-sources: page is not text": [*DISCOVER, "bytes.json"],
        "discover-sources: page has a broken address": [*DISCOVER, "broken_link.html"],
        "discover-sources: missing snapshot": [*DISCOVER, "object.json", "--previous-snapshot", "nope.json"],
        "discover-sources: snapshot is not JSON": [*DISCOVER, "object.json", "--previous-snapshot", "broken.json"],
        "discover-sources: snapshot is a list": [*DISCOVER, "object.json", "--previous-snapshot", "list.json"],
        "discover-sources: snapshot links are numbers": [*DISCOVER, "object.json", "--previous-snapshot", "numbers.json"],
    },
    "osint-forge-review": {
        "approve: nothing pending": ["--db", "forge.db", "--mission", "nope", "approve", "x", "--reviewer", "r"],
        "list: not a database": ["--db", "text.db", "--mission", "m", "list"],
        "approve: missing database folder": ["--db", "nope/forge.db", "--mission", "m", "approve", "x", "--reviewer", "r"],
    },
    "osint-forge-api": {
        "not a database": ["--db", "text.db"],
        "missing folder": ["--db", "nope/forge.db"],
        "address of another computer": ["--db", "forge.db", "--host", "203.0.113.1", "--port", "0"],
        "port is too high": ["--db", "forge.db", "--port", "99999"],
    },
    "osint-forge-usgs": {
        "live: no confirmation": ["--db", "usgs.db", "--live", "--registry", REGISTRY],
        "live: missing registry": ["--db", "usgs.db", "--live", "--confirm-live", "--registry", "nope.json"],
        "live: registry is not JSON": ["--db", "usgs.db", "--live", "--confirm-live", "--registry", "broken.json"],
        "live: registry has no sources": ["--db", "usgs.db", "--live", "--confirm-live", "--registry", "object.json"],
        "live: registry is a list": ["--db", "usgs.db", "--live", "--confirm-live", "--registry", "list.json"],
        "file: missing": ["--db", "usgs.db", "--file", "nope.json"],
        "file: not JSON": ["--db", "usgs.db", "--file", "broken.json"],
        "file: not text": ["--db", "usgs.db", "--file", "bytes.json"],
        "file: not a feed": ["--db", "usgs.db", "--file", "object.json"],
        "not a database": ["--db", "text.db", "--file", USGS_FEED],
        "missing database folder": ["--db", "nope/usgs.db", "--file", USGS_FEED],
    },
    "osint-forge-investigate": {
        "ask: no question": ["ask", "--key", "k"],
        "ask: question is not JSON": ["ask", "--case-id", "c", "--question-json", "{", "--key", "k"],
        "ask: case file has no questions": ["ask", "--case-file", "numbers.json", "--question-id", "q", "--key", "k"],
        "ask: missing case file": ["ask", "--case-file", "nope.json", "--question-id", "q", "--key", "k"],
        "status: unknown job": ["status", "--job", "nope"],
        "ingest: case file is a list": ["ingest", "--case-file", "list.json"],
        "ingest: missing case file": ["ingest", "--case-file", "nope.json"],
        "ingest: case file is not JSON": ["ingest", "--case-file", "broken.json"],
        "ingest: case file is not text": ["ingest", "--case-file", "bytes.json"],
        "retrieve: filter without a value": ["retrieve", "--case-id", "c", "--kind", "x", "--filter", "nope"],
        "agent-call: unknown tool": ["agent-call", "--tool", "nope"],
        "agent-call: arguments are not JSON": [*AGENT_CALL, "{"],
        "agent-call: arguments are a list": [*AGENT_CALL, "[1]"],
        "bench: size is not a number": ["bench", "--sizes", "x"],
        "bench: size is zero": ["bench", "--sizes", "0"],
        "bench: no queries": ["bench", "--sizes", "1", "--queries", "0"],
        "not a database": ["--db", "text.db", "status", "--job", "nope"],
        "another program's database": ["--db", "other.db", "status", "--job", "nope"],
    },
    "runner": {
        "run: missing project": ["--skill", "skill.md", "--project-root", "nope"],
        "run: missing skill": ["--skill", "nope.md"],
        "run: schema is missing": ["--skill", "skill.md", "--project-root", "no_schemas"],
        "approve: missing project": ["approve", "--run-id", "r", "--project-root", "nope"],
        "approve: unknown run": ["approve", "--run-id", "nope"],
        "approve: path instead of a run": ["approve", "--run-id", "../x"],
        "approve: run state is not JSON": ["approve", "--run-id", "broken"],
        "approve: run state is a list": ["approve", "--run-id", "list"],
        "approve: run state breaks its schema": ["approve", "--run-id", "partial"],
    },
    "runner.shared_contract": {
        "missing project": ["--project-root", "nope", "--contract", "nope.py"],
    },
    "check_registry": {
        "missing registry": ["nope.json"],
        "registry is not JSON": ["broken.json"],
        "registry is not text": ["bytes.json"],
    },
}

# Cases that still end in a traceback. Remove an entry when its command is fixed. Never add one.
KNOWN_TRACEBACKS: dict[str, set[str]] = {
    "osint-forge": {
        "dry-run: mission made by live-map",
        "report: mission made by live-map",
        "resume: mission made by live-map",
    },
}
KNOWN_TRACEBACK_LIMIT = 3


def load(target: str) -> Callable[[list[str]], object]:
    module, _, name = target.partition(":")
    return getattr(importlib.import_module(module), name)


def outcome(command: Callable[[list[str]], object], arguments: list[str]) -> str:
    """"refused", "accepted", "silent" (refused without a word) or "traceback"."""
    output = io.StringIO()
    try:
        with redirect_stdout(output), redirect_stderr(output):
            code = command(arguments)
    except SystemExit as exc:  # argparse, or a command that exits by itself; text is printed by Python
        code = exc.code
    except Exception:  # any exception that gets here is the traceback this test looks for
        return "traceback"
    if code is None or code == 0:
        return "accepted"
    return "refused" if output.getvalue().strip() or isinstance(code, str) else "silent"


class CommandRefusalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.addClassCleanup(gc.collect)  # a refused database can stay open until then, and Windows keeps its file locked
        cls.addClassCleanup(os.chdir, Path.cwd())
        os.chdir(directory.name)
        Path("broken.json").write_text("{", encoding="utf-8")
        Path("list.json").write_text("[]", encoding="utf-8")
        Path("object.json").write_text("{}", encoding="utf-8")
        Path("broken_link.html").write_text('<a href="https://[bad/">x</a>', encoding="utf-8")
        Path("numbers.json").write_text('{"sources": [1], "links": [1]}', encoding="utf-8")
        Path("bytes.json").write_bytes(b"\xff\xfe\x00\x81")
        Path("text.db").write_text("This is text and not a database. " * 40, encoding="utf-8")
        other = sqlite3.connect("other.db")
        other.execute("CREATE TABLE jobs (name TEXT)")
        other.close()
        Path("no_schemas/schemas").mkdir(parents=True)
        shutil.copytree(ROOT / "schemas", "schemas")
        for skill in ("skill.md", "no_schemas/skill.md"):
            Path(skill).write_text("# Skill\n", encoding="utf-8")
        partial = {"run_id": "partial", "status": "needs_review", "live_ingestion_enabled": False, "live_ingestion_attempted": False}
        for run_id, state in (("broken", "{"), ("list", "[]"), ("partial", json.dumps(partial))):
            Path("runs", run_id).mkdir(parents=True)
            Path("runs", run_id, "run_state.json").write_text(state, encoding="utf-8")

    @classmethod
    def commands(cls) -> dict[str, str]:
        scripts = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
        return {**scripts, **MODULE_COMMANDS}

    def test_every_command_has_cases(self) -> None:
        self.assertGreater(len(self.commands()), len(MODULE_COMMANDS), "found no commands in pyproject.toml")
        self.assertEqual(set(CASES), set(self.commands()))
        self.assertEqual([name for name, cases in CASES.items() if not cases], [])

    def test_bad_input_is_refused_without_a_traceback(self) -> None:
        found: dict[str, set[str]] = {}
        for name, target in self.commands().items():
            command = load(target)
            for case, arguments in CASES[name].items():
                result = outcome(command, arguments)
                if result == "traceback":
                    found.setdefault(name, set()).add(case)
                else:
                    with self.subTest(command=name, case=case):
                        self.assertEqual(result, "refused")
        self.maxDiff = None
        self.assertEqual(found, KNOWN_TRACEBACKS, "fix a new traceback; delete an entry that no longer applies")

    def test_the_list_of_known_tracebacks_only_shrinks(self) -> None:
        self.assertEqual(sum(map(len, KNOWN_TRACEBACKS.values())), KNOWN_TRACEBACK_LIMIT, "lower the limit with the list, never raise it")

    def test_outcomes_are_told_apart(self) -> None:
        def crash(_: list[str]) -> None:
            raise FileNotFoundError("nope.json")

        def refuse(_: list[str]) -> int:
            print("error: FileNotFoundError, Traceback and other alarming words")
            return 2

        def leave(_: list[str]) -> None:
            raise SystemExit("error: refused")

        for command, expected in ((crash, "traceback"), (refuse, "refused"), (leave, "refused"), (lambda _: 1, "silent"), (lambda _: 0, "accepted"), (lambda _: None, "accepted")):
            with self.subTest(expected=expected):
                self.assertEqual(outcome(command, []), expected)


if __name__ == "__main__":
    unittest.main()
