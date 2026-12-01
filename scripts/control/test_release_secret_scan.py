"""Exercise the release workflow's actual secret scan with synthetic inputs."""

import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from urllib.parse import urlunsplit


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/v11-rc2-release-gate.yml"
RUNTIME_DOC = Path("IAmGodTranslator_Render_Deploy/V11_6_CYCLE2_RUNTIME_DOWNLOADER_DIAGNOSIS.md")


class ReleaseSecretScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        step = workflow.split("      - name: Secret scan\n", 1)[1].split("\n      - name: ", 1)[0]
        cls.command = dedent(step.split("        run: |\n", 1)[1])
        cls.runtime_example = (ROOT / RUNTIME_DOC).read_text(encoding="utf-8")

    def scan_runtime_doc(self, content):
        with TemporaryDirectory() as directory:
            document = Path(directory) / RUNTIME_DOC
            document.parent.mkdir(parents=True)
            document.write_text(content, encoding="utf-8")
            result = subprocess.run(
                ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", self.command],
                cwd=directory,
                capture_output=True,
                text=True,
                timeout=10,
            )
        # Report locations only so a failed check cannot surface credential text.
        locations = [line.split(":", 2)[:2] for line in result.stdout.splitlines()]
        self.assertFalse(result.stderr, "The scanner reported an execution error")
        return result.returncode, locations

    def test_local_sqlite_example_passes(self):
        self.assertEqual(self.scan_runtime_doc(self.runtime_example), (0, []))

    def test_synthetic_credentials_fail_even_in_the_same_document(self):
        key = "synthetic_fixture_1234567890"
        postgres = urlunsplit(
            ("postgresql", "fixture-user:synthetic-password@db.example.invalid:5432", "/fixture", "", "")
        )
        equals = "="
        fixtures = {
            "OpenAI key pattern": "sk-" + key,
            "OpenAI assignment": f"OPENAI_API_KEY{equals}{key}",
            "Supabase assignment": f"SUPABASE_SERVICE_ROLE_KEY{equals}{key}",
            "database credentials": f"DATABASE_URL{equals}{postgres}",
            "PowerShell database credentials": f"$env:DATABASE_URL{equals}'{postgres}'",
            "bearer token": "Authorization: " + "Bearer fixture.header.signature",
            "PKCS8 key header": "-----BEGIN " + "PRIVATE KEY-----",
            "RSA key header": "-----BEGIN " + "RSA PRIVATE KEY-----",
            "OpenSSH key header": "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
            "previous RSA match": "BEGIN " + "RSA KEY",
            "previous OpenSSH match": "BEGIN " + "OPENSSH KEY",
        }
        prefix = self.runtime_example.rstrip() + "\n\n"
        finding = [f"./{RUNTIME_DOC.as_posix()}", str(prefix.count("\n") + 1)]
        for label, fixture in fixtures.items():
            with self.subTest(credential=label):
                status, locations = self.scan_runtime_doc(prefix + fixture + "\n")
                self.assertEqual(status, 1)
                self.assertIn(finding, locations)


if __name__ == "__main__":
    unittest.main()
