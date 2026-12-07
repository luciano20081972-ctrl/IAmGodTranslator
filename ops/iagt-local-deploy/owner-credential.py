"""Protected owner-provider credential status or creation via SSH, with input only on stdin."""

import base64
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


def require(condition):
    if not condition:
        raise ValueError("Credential preconditions failed.")


def valid(data):
    return 1 <= len(data) <= 4096 and all(33 <= byte <= 126 for byte in data)


def credential_state(path, *, pending=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return "missing"
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) in {0o600, 0o640})
        data = stream.read(4098)
        value = data.rstrip(b"\r\n")
        return "ready" if (info.st_gid == 10000 and stat.S_IMODE(info.st_mode) == 0o640
                           and (not pending or data.endswith(b"\n")) and valid(value)) else "incomplete"


def status(path, pending):
    current = credential_state(path)
    require(current != "incomplete")
    if current == "ready":
        return current
    staged = credential_state(pending, pending=True)
    return "pending" if staged == "ready" else staged


def create(path, pending, stdin):
    lock = path.with_name("." + path.name + ".iagt-lock")
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+b") as mutex:
        info = os.fstat(mutex.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o600)
        fcntl.flock(mutex, fcntl.LOCK_EX)
        state = status(path, pending)
        if state == "ready":
            return state
        if state != "pending":
            data = bytearray(stdin.read(4097))
            try:
                require(valid(data) and len(data) <= 4095)
                if state == "incomplete":
                    pending.unlink()
                fd = os.open(pending, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.write(b"\n")
                    stream.flush()
                    os.fchown(stream.fileno(), 0, 10000)
                    os.fchmod(stream.fileno(), 0o640)
                    os.fsync(stream.fileno())
            finally:
                for index in range(len(data)):
                    data[index] = 0
        rename_noreplace = ctypes.CDLL(None, use_errno=True).renameat2
        result = rename_noreplace(-100, os.fsencode(pending), -100, os.fsencode(path), 1)
        if result and ctypes.get_errno() != errno.EEXIST:
            raise OSError(ctypes.get_errno(), "Protected credential rename failed.")
        require(credential_state(path) == "ready")
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return "ready"


def main():
    _, _, operation, mapping, approved = sys.argv
    raw = base64.b64decode(mapping, validate=True)
    plan = json.loads(raw.decode("utf-8-sig"))
    require(plan["app"] == "iagt" and plan["mode"] == "owner"
            and hashlib.sha256(Path("/etc/machine-id").read_bytes()).hexdigest() == plan["machine_sha256"])
    path = Path(plan.get("direct", {}).get("credential_file") or plan["provider_credential_file"])
    require(re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(path)) and path.parent.resolve(strict=True) == path.parent
            and os.geteuid() == 0)
    metadata = path.parent.lstat()
    require(stat.S_ISDIR(metadata.st_mode) and metadata.st_uid == 0 and not metadata.st_mode & 0o022)
    pending = path.with_name("." + path.name + ".iagt-pending")
    if operation == "status":
        print(status(path, pending))
    else:
        require(operation == "create" and hashlib.sha256(raw).hexdigest() == approved)
        print(create(path, pending, sys.stdin.buffer))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        print("Credential setup stopped. Check protected path, host identity and approval.", file=sys.stderr)
        sys.exit(2)
