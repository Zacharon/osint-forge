"""AGENTS.md must ask for the same checks CI runs, or agents chase failures that do not exist."""

from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def required_commands(agents_md: str) -> list[list[str]]:
    """The commands in the first code block under "Required Verification", as words."""
    section = re.search(r"^## Required Verification\s*$(.*?)(?=^## |\Z)", agents_md, re.MULTILINE | re.DOTALL)
    block = re.search(r"^```\w*\s*$(.*?)^```\s*$", section.group(1), re.MULTILINE | re.DOTALL) if section else None
    lines = block.group(1).splitlines() if block else []
    return [line.split() for line in lines if line.strip() and not line.strip().startswith("#")]


def ci_commands(workflow: str) -> list[list[str]]:
    """Every line of the workflow as words, without comments and the YAML key in front."""
    lines = (re.sub(r"^(- )?(run: )?", "", line.strip()) for line in workflow.splitlines())
    return [line.split() for line in lines if line and not line.startswith("#")]


def commands_missing_from_ci(agents_md: str, workflow: str) -> list[str]:
    """Commands CI does not run. CI may put a launcher in front, such as ``pipx run --spec ruff==1 ruff``.

    Blind spots: it does not see a CI check that AGENTS.md leaves out, a CI step that is skipped by a
    condition, or a rule written as prose.
    """
    required = required_commands(agents_md)
    if not required:
        raise AssertionError("AGENTS.md lists no commands under Required Verification")
    available = ci_commands(workflow)
    return [" ".join(words) for words in required if not any(line[-len(words):] == words for line in available)]


class AgentInstructionsTests(unittest.TestCase):
    WORKFLOW = "steps:\n  - run: pipx run --spec ruff==0.17.7 ruff check .\n  - name: Tests\n    run: python -m unittest discover -s tests -v\n"

    @staticmethod
    def agents(*commands: str) -> str:
        return "\n".join(["# Rules", "## Required Verification", "", "```powershell", *commands, "```", "", "- Prose.", ""])

    def test_every_required_command_runs_in_ci(self) -> None:
        agents_md = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertEqual(commands_missing_from_ci(agents_md, workflow), [])

    def test_a_command_ci_does_not_run_is_reported(self) -> None:
        for command in ("ruff check --select E,F,B,S osint_forge tests", "ruff check"):
            with self.subTest(command=command):
                self.assertEqual(commands_missing_from_ci(self.agents(command), self.WORKFLOW), [command])
        commented_out = self.WORKFLOW.replace("- run: pipx", "# - run: pipx")
        self.assertEqual(commands_missing_from_ci(self.agents("ruff check ."), commented_out), ["ruff check ."])

    def test_spacing_and_windows_line_endings_do_not_matter(self) -> None:
        agents_md = self.agents("ruff  check   .", "python -m unittest discover -s tests -v ").replace("\n", "\r\n")
        self.assertEqual(commands_missing_from_ci(agents_md, self.WORKFLOW.replace("\n", "\r\n")), [])

    def test_an_empty_list_of_commands_fails(self) -> None:
        for agents_md in ("# Rules\n", self.agents(), self.agents("# nothing yet")):
            with self.subTest(agents_md=agents_md), self.assertRaisesRegex(AssertionError, "lists no commands"):
                commands_missing_from_ci(agents_md, self.WORKFLOW)


if __name__ == "__main__":
    unittest.main()
