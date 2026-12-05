"""Bind a rehearsed private-owner archive to its source and qualification workflow."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

REPOSITORY = "luciano20081972-ctrl/IAmGodTranslator"
WORKFLOW = ".github/workflows/iagt-private-owner.yml"
ARCHIVE = "images/private-owner-linux-amd64.tar.gz"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    directory, commit, tree, build, image, tag = sys.argv[1:]
    directory = Path(directory)
    hosted = os.getenv("GITHUB_ACTIONS") == "true"
    if hosted:
        assert os.environ["GITHUB_REPOSITORY"] == REPOSITORY
        assert os.environ["GITHUB_WORKFLOW_REF"].startswith(f"{REPOSITORY}/{WORKFLOW}@")
        run = os.environ["GITHUB_RUN_ID"]
        attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    else:
        run = os.environ["IAGT_QUALIFICATION_RUN"]
        attempt = os.environ["IAGT_QUALIFICATION_ATTEMPT"]
    assert re.fullmatch(r"[1-9][0-9]*", run) and re.fullmatch(r"[1-9][0-9]*", attempt)
    if not hosted:
        evidence = json.loads(subprocess.check_output(
            ["gh", "api", f"repos/{REPOSITORY}/actions/runs/{run}/attempts/{attempt}"], text=True))
        if (evidence["head_sha"] != commit or evidence["path"] != WORKFLOW
                or evidence["head_repository"]["full_name"] != REPOSITORY
                or evidence["event"] != "pull_request" or evidence["run_attempt"] != int(attempt)
                or evidence["status"] != "completed" or evidence["conclusion"] != "success"):
            sys.exit("Private delivery requires a completed successful qualification run for this exact head and attempt.")
    manifest = {
        "format": "iagt-private-owner-staging-v1",
        "repository": REPOSITORY,
        "commit": commit,
        "tree": tree,
        "frontend_build": build,
        "platform": "linux/amd64",
        "image": image,
        "image_tag": tag,
        "image_archive": ARCHIVE,
        "image_archive_sha256": digest(directory / ARCHIVE),
        "image_build": "github-actions" if hosted else "private-workspace",
        "qualification": {
            "workflow": WORKFLOW,
            "run_id": run,
            "attempt": attempt,
            "head_commit": commit,
        },
        "homelab_backup_commit": "05caf716f8e87289a8929094767bcc87ed8454f3",
    }
    (directory / "release.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    files = sorted(path for path in directory.rglob("*") if path.is_file())
    sums = directory / "SHA256SUMS"
    sums.write_text("".join(f"{digest(file)}  {file.relative_to(directory).as_posix()}\n" for file in files),
                    encoding="ascii")
    print(json.dumps(manifest, indent=2))
    print(f"SHA256SUMS {digest(sums)}")


if __name__ == "__main__":
    main()
