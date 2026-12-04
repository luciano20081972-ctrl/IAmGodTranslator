"""Build the exact tracked Desktop release with the approved Windows wheel set."""

import argparse
import ast
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from tarfile import open as open_tar
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[2]
OPS = "ops/iagt-desktop-update"
APP = "GodTranslator_Desktop_Companion"


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def tracked_files(commit):
    # Git archive normally honors the host's worktree line-ending settings.
    code = git("-c", "core.autocrlf=false", "-c", "core.eol=lf", "archive", commit,
               f"{APP}/app.py", f"{APP}/desktop_companion",
               f"{OPS}/Start-IagtDesktop.ps1", f"{OPS}/START-HERE.md", f"{OPS}/windows-cp312-amd64.lock")
    with open_tar(fileobj=BytesIO(code)) as source:
        for member in source:
            if member.isfile():
                name = ("app/" + member.name.removeprefix(f"{APP}/") if member.name.startswith(f"{APP}/")
                        else PurePosixPath(member.name).name)
                yield name, source.extractfile(member).read()


def desktop_version(source):
    assignments = [statement for statement in ast.parse(source).body if isinstance(statement, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == "APP_VERSION" for target in statement.targets)]
    if len(assignments) == 1:
        value = assignments[0].value
        if isinstance(value, ast.Constant) and isinstance(value.value, str) and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value.value):
            return value.value
    raise ValueError("Desktop __init__.py must define one literal APP_VERSION in major.minor.patch format.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--wheelhouse", type=Path, help="Use a local copy of the locked PyPI wheels.")
    args = parser.parse_args()
    commit = git("rev-parse", "HEAD").decode().strip()
    tree = git("rev-parse", "HEAD^{tree}").decode().strip()
    files = dict(tracked_files(commit))
    version = desktop_version(files["app/desktop_companion/__init__.py"])
    release = f"IAGT-Desktop-{version}-owner-sync.1-{commit[:7]}-win-x64"
    files["release.json"] = (json.dumps({"version": release, "commit": commit, "tree": tree,
                                        "platform": "Windows x64 / CPython 3.12"}, indent=2) + "\n").encode()
    lock = files["windows-cp312-amd64.lock"]
    locked_hashes = {match.decode() for match in re.findall(rb"--hash=sha256:([a-f0-9]{64})", lock)}
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        lock_file = folder / "requirements.lock"
        lock_file.write_bytes(lock)
        source = (["--no-index", "--find-links", str(args.wheelhouse.resolve())] if args.wheelhouse else
                  ["--index-url", "https://pypi.org/simple"])
        subprocess.run([sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check", "download",
                        *source, "--no-deps", "--require-hashes", "--platform", "win_amd64", "--implementation", "cp",
                        "--python-version", "3.12", "--abi", "cp312", "--only-binary", ":all:", "-r", str(lock_file),
                        "-d", str(folder)], check=True)
        wheels = {f"wheels/{wheel.name}": wheel.read_bytes() for wheel in folder.glob("*.whl")}
        if len(wheels) != len(locked_hashes) or {sha256(data).hexdigest() for data in wheels.values()} != locked_hashes:
            raise RuntimeError("Unexpected wheel inventory")
        files.update(wheels)
    manifest = {name: sha256(data).hexdigest() for name, data in sorted(files.items())}
    files["SHA256SUMS"] = "".join(f"{digest}  {name}\n" for name, digest in manifest.items()).encode()
    args.output.mkdir(parents=True, exist_ok=True)
    archive = args.output / f"{release}.zip"
    with ZipFile(archive, "w") as out:
        for name, data in sorted(files.items()):
            out.writestr(ZipInfo(f"{release}/{name}"), data)
    with ZipFile(archive) as out:
        assert out.testzip() is None and len(out.namelist()) == len(files)
        assert all(sha256(out.read(f"{release}/{name}")).hexdigest() == digest for name, digest in manifest.items())
    print(f"{sha256(archive.read_bytes()).hexdigest()}  {archive}")


if __name__ == "__main__":
    main()
