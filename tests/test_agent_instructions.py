"""AGENTS.md must ask for the same checks CI runs, or agents chase failures that do not exist."""

from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
# CI steps an agent need not repeat: the PostgreSQL job, and installing the package into a clean machine.
CI_ONLY = {
    'python -m pip install "psycopg[binary]>=3.1"',
    "python -m unittest tests.test_ontology tests.test_api tests.test_usgs_ingestion -v",
    "python -m pip install --quiet .",
}


def required_commands(agents_md: str) -> set[str]:
    """The commands in the first code block under "Required Verification"."""
    section = re.search(r"^## Required Verification\s*$(.*?)(?=^## |\Z)", agents_md, re.MULTILINE | re.DOTALL)
    block = re.search(r"^```\w*\s*$(.*?)^```\s*$", section.group(1), re.MULTILINE | re.DOTALL) if section else None
    lines = block.group(1).splitlines() if block else []
    return {" ".join(line.split()) for line in lines if line.strip() and not line.strip().startswith("#")}


def ci_commands(workflow: str) -> set[str]:
    """What each ``run:`` step starts with. ``pipx run --spec ruff==1 ruff check .`` counts as ``ruff check .``."""
    steps = re.findall(r"^\s*(?:- )?run:[ \t]*(?:\|[ \t]*\r?\n\s*)?(\S.*)$", workflow, re.MULTILINE)
    return {" ".join(re.sub(r"^pipx run --spec \S+ ", "", step).split()) for step in steps}


def differences(agents_md: str, workflow: str, ci_only: set[str]) -> list[str]:
    """Blind spots: a CI step that a condition skips, later lines of a step with several, and rules written as prose."""
    required, available = required_commands(agents_md), ci_commands(workflow)
    if not required or not available:
        raise AssertionError("found no commands in AGENTS.md under Required Verification, or none in the workflow")
    return [
        *(f"CI does not run: {command}" for command in sorted(required - available)),
        *(f"AGENTS.md leaves out: {command}" for command in sorted(available - required - ci_only)),
        *(f"CI_ONLY is out of date: {command}" for command in sorted((ci_only - available) | (ci_only & required))),
    ]


class AgentInstructionsTests(unittest.TestCase):
    LINT, TESTS, INSTALL = "ruff check .", "python -m unittest discover -s tests -v", "python -m pip install ."
    WORKFLOW = f"steps:\n  - run: pipx run --spec ruff==0.17.7 {LINT}\n  - name: Tests\n    run: {TESTS}\n  - run: |\n      {INSTALL}\n      tool --help\n"

    @staticmethod
    def agents(*commands: str) -> str:
        return "\n".join(["# Rules", "## Required Verification", "", "```powershell", *commands, "```", "", "- Prose.", ""])

    def test_agents_md_and_ci_name_the_same_checks(self) -> None:
        agents_md = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertEqual(differences(agents_md, workflow, CI_ONLY), [])

    def test_each_kind_of_difference_is_reported(self) -> None:
        both, workflow = (self.LINT, self.TESTS), self.WORKFLOW
        for name, commands, text, ci_only, expected in (
            ("same", both, workflow, {self.INSTALL}, []),
            ("another lint command", ("ruff check --select E tests", self.TESTS), workflow, {self.INSTALL}, ["CI does not run: ruff check --select E tests", "AGENTS.md leaves out: ruff check ."]),
            ("left out of AGENTS.md", (self.LINT,), workflow, {self.INSTALL}, [f"AGENTS.md leaves out: {self.TESTS}"]),
            ("commented out in CI", both, workflow.replace("- run: pipx", "# - run: pipx"), {self.INSTALL}, ["CI does not run: ruff check ."]),
            ("only printed in CI", both, workflow.replace(f"run: {self.TESTS}", f"run: echo {self.TESTS}"), {self.INSTALL}, [f"CI does not run: {self.TESTS}", f"AGENTS.md leaves out: echo {self.TESTS}"]),
            ("new step in CI", both, workflow, set(), [f"AGENTS.md leaves out: {self.INSTALL}"]),
            ("exception nobody needs", both, workflow, {self.INSTALL, "gone"}, ["CI_ONLY is out of date: gone"]),
        ):
            with self.subTest(name):
                self.assertEqual(differences(self.agents(*commands), text, ci_only), expected)

    def test_spacing_and_windows_line_endings_do_not_matter(self) -> None:
        agents_md = self.agents("ruff  check   .", f"{self.TESTS} ").replace("\n", "\r\n")
        self.assertEqual(differences(agents_md, self.WORKFLOW.replace("\n", "\r\n"), {self.INSTALL}), [])

    def test_an_empty_list_of_commands_fails(self) -> None:
        good = self.agents(self.LINT)
        for agents_md, workflow in (("# Rules\n", self.WORKFLOW), (self.agents(), self.WORKFLOW), (self.agents("# nothing yet"), self.WORKFLOW), (good, "steps: []\n")):
            with self.subTest(agents_md=agents_md, workflow=workflow), self.assertRaisesRegex(AssertionError, "found no commands"):
                differences(agents_md, workflow, set())


if __name__ == "__main__":
    unittest.main()
