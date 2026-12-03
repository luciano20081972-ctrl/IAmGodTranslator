"""Linux Unix-socket launcher that verifies the kernel identity of the Serve peer."""
import os
from pathlib import Path
import fcntl
import socket
import stat
import struct

import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol

from app import native_auth, owner_auth


def process_start(pid):
    identity = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    name, _, fields = identity.rpartition(")")
    if name.split("(", 1)[1] != "tailscaled":
        raise RuntimeError("The approved Serve peer must be tailscaled")
    return int(fields.split()[19])


def main():
    if native_auth.mode() != "owner":
        raise RuntimeError("This listener requires explicit owner mode")
    pid = int(os.environ["IAGT_SERVE_PID"])
    start = int(os.environ["IAGT_SERVE_START_TICKS"])
    if pid < 2 or start < 1 or process_start(pid) != start:
        raise RuntimeError("The approved tailscaled process identity changed")
    expected_uid = int(os.environ["IAGT_SERVE_UID"])
    if Path(f"/proc/{pid}/status").stat().st_uid != expected_uid:
        raise RuntimeError("The approved tailscaled process owner changed")
    path = Path(os.environ["IAGT_OWNER_SOCKET"])
    folder = path.parent.lstat()
    if (not path.is_absolute() or path.name != "app.sock" or path.parent.resolve() != path.parent
            or not stat.S_ISDIR(folder.st_mode) or stat.S_IMODE(folder.st_mode) != 0o700
            or folder.st_uid != os.geteuid()):
        raise RuntimeError("Socket directory must be private and owned by the app process")

    class ServeProtocol(H11Protocol):
        def connection_made(self, transport):
            super().connection_made(transport)
            verified = False
            try:
                peer = transport.get_extra_info("socket")
                peer_pid, peer_uid, _ = struct.unpack("3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                verified = peer_pid == pid and peer_uid == expected_uid and process_start(peer_pid) == start
            except (OSError, RuntimeError, ValueError):
                pass
            if not verified:
                transport.close()
                return
            application = self.app

            async def trusted(scope, receive, send):
                scope[owner_auth.PEER_EXTENSION] = True
                await application(scope, receive, send)

            self.app = trusted

    owner_auth.LISTENER_ACTIVE = True
    lock_path = path.parent / ".listener.lock"
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), "r+b") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise RuntimeError("Listener lock is not a regular file")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            previous = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(previous.st_mode) or previous.st_uid != os.geteuid():
                raise RuntimeError("Refusing to replace an unexpected socket path")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()  # Only our stale socket, under the exclusive listener lock.
                else:
                    raise RuntimeError("Another listener still owns the socket")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            try:
                path.chmod(0o600)
                listener.listen(128)
                uvicorn.Server(uvicorn.Config("app.main:app", http=ServeProtocol, ws="none",
                                              proxy_headers=False, access_log=False)).run(sockets=[listener])
            finally:
                path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
