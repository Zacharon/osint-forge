"""The pre-push hook must refuse when a check fails, cannot run, or has nothing to check."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / ".githooks" / "pre-push"
PUSH = f"refs/heads/topic {'a' * 40} refs/heads/topic {'0' * 40}"
DELETE = f"(delete) {'0' * 40} refs/heads/topic {'a' * 40}"
WORKFLOW = "steps:\r\n  - run: pipx run --spec ruff==9.8.7 ruff check .\r\n"
FILES = r"C:/repo/pyproject.toml\r\nC:/repo/osint_forge/main.py"
RUFF = 'ruff() {{ case "$*" in --version) echo "ruff {version}" ;; *--show-files*) printf "%b" "$files" ;; *) {check} ;; esac; }}'
GOOD_RUFF = RUFF.format(version="9.8.7", check='echo "All checks passed!"')
GOOD_NODE = 'node() { echo "ℹ tests 2"; echo "ℹ pass 2"; echo "ℹ fail 0"; }'
BAD_NODE = "node() { return 1; }"

# name: (stand-ins for the tools, workflow file, pushed refs, words the refusal must contain; None means the push passes)
SCENARIOS = {
    "both checks pass": (f"{GOOD_RUFF}\n{GOOD_NODE}", WORKFLOW, [PUSH], None),
    "a longer version line still matches": (RUFF.format(version="9.8.7 (abc 2026-01-01)", check="echo ok") + f"\n{GOOD_NODE}", WORKFLOW, [PUSH], None),
    "ruff fails": (RUFF.format(version="9.8.7", check='echo "B006 bad default"; return 1') + f"\n{GOOD_NODE}", WORKFLOW, [PUSH], "B006 bad default"),
    "node fails": (f"{GOOD_RUFF}\n{BAD_NODE}", WORKFLOW, [PUSH], "the dashboard test failed"),
    "ruff finds only pyproject.toml": (f"{GOOD_RUFF}\n{GOOD_NODE}\nfiles='C:/my.python/pyproject.toml'", WORKFLOW, [PUSH], "no Python files"),
    "ruff finds nothing": (f"{GOOD_RUFF}\n{GOOD_NODE}\nfiles=''", WORKFLOW, [PUSH], "no Python files"),
    "ruff finds only a folder named like a Python file": (f"{GOOD_RUFF}\n{GOOD_NODE}\nfiles='C:/repo.py/pyproject.toml\\nC:/repo.py\\tbackup/pyproject.toml'", WORKFLOW, [PUSH], "no Python files"),
    "node runs an empty file": (f"{GOOD_RUFF}\nnode() {{ return 0; }}", WORKFLOW, [PUSH], "no dashboard test ran"),
    "node skips every test": (f"{GOOD_RUFF}\nnode() {{ echo 'ℹ tests 2'; echo 'ℹ pass 0'; echo 'ℹ skipped 2'; }}", WORKFLOW, [PUSH], "no dashboard test ran"),
    "node skips a test named pass 1": (f"{GOOD_RUFF}\nnode() {{ echo '﹣ pass 1 (0.2ms) # SKIP'; echo '﹣ # pass 1 (0.2ms) # SKIP'; echo '﹣ ℹ pass 1 (0.2ms) # SKIP'; echo 'ℹ pass 0'; }}", WORKFLOW, [PUSH], "no dashboard test ran"),
    "node reports in the older format": (f"{GOOD_RUFF}\nnode() {{ echo '# tests 2'; echo '# pass 2'; }}", WORKFLOW, [PUSH], None),
    "another ruff version": (RUFF.format(version="9.8.70", check="echo ok") + f"\n{GOOD_NODE}", WORKFLOW, [PUSH], "ruff 9.8.7 is missing"),
    "no node": (GOOD_RUFF, WORKFLOW, [PUSH], "node is missing"),
    "no version in CI": (f"{GOOD_RUFF}\n{GOOD_NODE}", "steps: []\r\n", [PUSH], "found no ruff version"),
    "only a deletion": (BAD_NODE, WORKFLOW, [DELETE], None),
    "a deletion and a push": (f"{GOOD_RUFF}\n{BAD_NODE}", WORKFLOW, [DELETE, PUSH], "the dashboard test failed"),
}
# Starting programs is slow on Windows and this test runs before every push there. CI runs on Linux and tries them all.
if os.name == "nt":
    SCENARIOS = {name: SCENARIOS[name] for name in ("both checks pass", "ruff fails", "node runs an empty file", "only a deletion")}


def find_sh() -> str | None:
    """Git runs hooks with its own sh, which on Windows is often not on PATH."""
    git = shutil.which("git")
    beside_git = Path(git).resolve().parents[1] / "bin" / "sh.exe" if git else None
    return str(beside_git) if beside_git and beside_git.is_file() else shutil.which("sh")


class PrePushHookTests(unittest.TestCase):
    """Stand-ins replace ruff and node, so this covers the hook's decisions and not the tools themselves."""

    def test_the_hook_has_unix_line_endings(self) -> None:
        self.assertNotIn(b"\r", HOOK.read_bytes())

    def test_every_decision(self) -> None:
        shell = find_sh()
        self.assertIsNotNone(shell, "sh is needed to run git hooks")
        # One shell runs every scenario. PATH is empty, so no real tool answers.
        script = ["PATH=/nowhere"]
        with tempfile.TemporaryDirectory() as directory:
            for number, (tools, workflow, refs, _) in enumerate(SCENARIOS.values()):
                folder = Path(directory) / str(number)
                (folder / ".github" / "workflows").mkdir(parents=True)
                (folder / ".github" / "workflows" / "ci.yml").write_bytes(workflow.encode("utf-8"))
                (folder / "refs").write_bytes("".join(f"{line}\n" for line in refs).encode("utf-8"))
                script.append(f"(cd {number}\nfiles='{FILES}'\n{tools}\n. '{HOOK.as_posix()}') <{number}/refs >{number}/out 2>&1; echo $? >{number}/code")
            subprocess.run([str(shell), "-c", "\n".join(script)], cwd=directory, check=True, capture_output=True, timeout=60)
            for number, (name, (_, _, _, refusal)) in enumerate(SCENARIOS.items()):
                with self.subTest(name):
                    output = (Path(directory) / str(number) / "out").read_text(encoding="utf-8")
                    code = (Path(directory) / str(number) / "code").read_text(encoding="utf-8").strip()
                    self.assertEqual(code, "0" if refusal is None else "1", output)
                    self.assertIn(refusal or "", output)


if __name__ == "__main__":
    unittest.main()
