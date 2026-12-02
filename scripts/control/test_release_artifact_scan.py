"""Exercise the release workflow's artifact scan with disposable tracked files."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest


WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/v11-rc2-release-gate.yml"


class ReleaseArtifactScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        step = workflow.split("      - name: Artifact scan\n", 1)[1].split("\n      - name: ", 1)[0]
        cls.command = dedent(step.split("        run: |\n", 1)[1])

    def scan(self, directory, tracked=(), failing_tool=None):
        root = Path(directory)
        if failing_tool != "git":
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            for name in tracked:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            if tracked:
                subprocess.run(["git", "add", "--", *tracked], cwd=root, check=True)
        env = os.environ.copy()
        if failing_tool:
            tools = root / "tools"
            tools.mkdir()
            command = tools / failing_tool
            command.write_text("#!/bin/sh\nexit 2\n", encoding="utf-8")
            command.chmod(0o700)
            env["PATH"] = os.pathsep.join((str(tools), env["PATH"]))
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", self.command],
            cwd=root, env=env, capture_output=True, text=True, timeout=10,
        )

    def test_clean_tracked_files_pass(self):
        with TemporaryDirectory() as directory:
            result = self.scan(directory, ["README.md", "fixtures/example.config"])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_prohibited_artifacts_block_release(self):
        for name in ("fixtures/test.sqlite", "nested folder/.env", "logs/output.txt",
                     "fixtures/line\nbreak.db"):
            with self.subTest(name=name), TemporaryDirectory() as directory:
                result = self.scan(directory, [name])
                self.assertEqual(result.returncode, 1, result.stderr)

    def test_git_enumeration_failure_blocks_release(self):
        with TemporaryDirectory() as directory:
            result = self.scan(directory, failing_tool="git")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Artifact enumeration failed", result.stderr)

    def test_scanner_execution_failure_blocks_release(self):
        with TemporaryDirectory() as directory:
            result = self.scan(directory, ["README.md"], failing_tool="grep")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("Artifact scan failed", result.stderr)


if __name__ == "__main__":
    unittest.main()
