"""Run the actual PowerShell bundle and plan checks using safe synthetic files."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile

OPS = Path(__file__).resolve().parents[1]
ARCHIVE = "images/private-owner-linux-amd64.tar.gz"
COMMIT = "a" * 40
TREE = "b" * 40
BUILD = "c" * 64
IMAGE = "sha256:" + "d" * 64


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sums(root):
    manifest = root / "SHA256SUMS"
    listed = sorted(path for path in root.rglob("*") if path.is_file() and path != manifest)
    manifest.write_text("".join(f"{sha(path)}  {path.relative_to(root).as_posix()}\n" for path in listed),
                        encoding="ascii")
    return sha(manifest)


def main():
    shell = os.environ.get("TEST_PWSH") or "pwsh"
    with tempfile.TemporaryDirectory() as temp:
        parent = Path(temp)
        root = parent / "bundle"
        archive = root / ARCHIVE
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b"synthetic archive bytes")
        (root / "Invoke-IagtPrivateOwner.ps1").touch()
        (root / "go-live.py").touch()
        release = {
            "format": "iagt-private-owner-staging-v1", "repository": "luciano20081972-ctrl/IAmGodTranslator",
            "commit": COMMIT, "tree": TREE, "frontend_build": BUILD, "platform": "linux/amd64",
            "image": IMAGE, "image_tag": "iagt-private-owner-staging:" + COMMIT,
            "image_archive": ARCHIVE, "image_archive_sha256": sha(archive),
            "qualification": {"workflow": ".github/workflows/iagt-private-owner.yml",
                              "run_id": "123", "attempt": "1", "head_commit": COMMIT},
        }
        metadata = root / "release.json"
        metadata.write_text(json.dumps(release), encoding="ascii")
        manifest = sums(root)
        command = [shell, "-NoProfile", "-NonInteractive", "-File", str(OPS / "Invoke-IagtPrivateOwner.ps1"),
                   "-BundleDirectory", str(root)]

        def check(*args, error=None, reviewed=COMMIT, attempt="1"):
            pins = ["-ExpectedManifestSha256", manifest, "-ReviewedCommit", reviewed, "-ReviewedTree", TREE,
                    "-ReviewedFrontendBuild", BUILD, "-QualificationRun", "123", "-QualificationAttempt", attempt]
            result = subprocess.run([*command, *pins, *args], capture_output=True, text=True)
            if error is None:
                assert result.returncode == 0, result.stdout + result.stderr
            else:
                assert result.returncode != 0 and error in result.stderr, result.stdout + result.stderr

        check("-Action", "VerifyBundle")
        check("-Action", "VerifyBundle", reviewed="e" * 40, error="Package identity differs")
        check("-Action", "VerifyBundle", attempt="2", error="Package identity differs")
        original = archive.read_bytes()
        archive.write_bytes(original + b"tampered")
        check("-Action", "VerifyBundle", error="Package checksum differs")
        sums(root)
        check("-Action", "VerifyBundle", error="Bundle manifest differs")
        archive.write_bytes(original)
        assert sums(root) == manifest

        plan = parent / "previous.json"
        destination = parent / "rehearsal-plan.json"
        site = json.loads((OPS / "private-owner.plan.example.json").read_text(encoding="ascii"))
        raw = json.dumps(site)
        plan.write_text(raw, encoding="ascii")
        prepare = ("-Action", "PrepareStaging", "-Plan", str(plan), "-OutputPlan", str(destination))
        check(*prepare)
        result = json.loads(destination.read_text(encoding="utf-8"))
        assert plan.read_text(encoding="ascii") == raw
        for key in ("postgres", "previous_ids", "rollback", "origin", "allowlist_file", "database_url_file", "services"):
            assert result[key] == site[key]
        assert (result["release"], result["tree"], result["image_id"]) == (COMMIT, TREE, IMAGE)
        assert result["deploy"]["images"]["warm"] == IMAGE
        assert all(result[key] == "REVIEW_REQUIRED" for key in ("image_receipt", "staged_test_receipt", "restore_receipt"))
        assert result["deploy"]["config_sha256"] == "REVIEW_REQUIRED"
        check(*prepare, error=destination.name)
        assert json.loads(destination.read_text(encoding="utf-8")) == result

        for field in ("services", "deploy", "rollback", "project"):
            site.pop(field)
        site["direct"] = {"incumbent": "a" * 64, "incumbent_image": "sha256:" + "f" * 64,
                          "candidate": "iagt-reliability-fixture", "configuration_sha256": "REVIEW_REQUIRED"}
        plan.write_text(json.dumps(site), encoding="ascii")
        direct = parent / "direct.json"
        check("-Action", "PrepareStaging", "-Plan", str(plan), "-OutputPlan", str(direct),
              "-RemoteArchive", "/synthetic/private/archive.tar.gz")
        draft = json.loads(direct.read_text(encoding="utf-8"))
        assert draft["direct"] == site["direct"] and draft["postgres"] == site["postgres"]
        assert draft["archive_path"] == "/synthetic/private/archive.tar.gz"
        assert draft["archive_sha256"] == release["image_archive_sha256"] and draft["image_id"] == IMAGE
    print("PASS PowerShell bundle integrity, wrong commit, replaced manifest, local-only staging and plan preservation")


if __name__ == "__main__":
    main()
