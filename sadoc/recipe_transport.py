"""Image-side transport for a single dedicated host Podman session."""

from __future__ import annotations

import json
import socket
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from .recipe_protocol import MAX_REQUEST, PROTOCOL

SOCKET = "/run/sadoc-host/recipes.sock"
MAX_REPLY = 16 * 1024 * 1024
_PROTOCOL_ERROR = (
    f"Worker requires host recipe protocol {PROTOCOL}. "
    "Run deploy/install-host-recipes from the matching worker revision."
)


class HostRecipes:
    def __init__(self, workspace, session):
        self.control = socket.socket(socket.AF_UNIX)
        self.directory = tempfile.TemporaryDirectory(prefix="sadoc-recipe-")
        self.proxy = socket.socket(socket.AF_UNIX)
        self.path = str(Path(self.directory.name) / "proxy.sock")
        self.ports = {}
        self.lock = threading.Lock()
        try:
            self.control.connect(SOCKET)
            peer = self.call(
                {
                    "op": "open",
                    "workspace": str(workspace),
                    "session": session,
                    "protocol": PROTOCOL,
                }
            )
            if peer.get("protocol") != PROTOCOL:
                raise OSError(_PROTOCOL_ERROR)
            self.proxy.bind(self.path)
            self.proxy.listen(8)
            threading.Thread(target=self._serve, daemon=True).start()
        except BaseException:
            self._shutdown()
            raise

    def call(self, request, tcp=None):
        with _channels() as (local, remote):
            local.settimeout(request.get("timeout", 30) + 15)
            fds = [remote.fileno()] if tcp is None else [remote.fileno(), tcp.fileno()]
            with self.lock:
                socket.send_fds(self.control, [b"Q"], fds)
            remote.close()
            local.sendall(json.dumps(request).encode() + b"\n")
            with local.makefile("rb") as stream:
                line = stream.readline(MAX_REPLY + 1)
            if len(line) > MAX_REPLY or not line.endswith(b"\n"):
                raise OSError("incomplete host reply")
            result = json.loads(line)
            if not result.pop("ok", False):
                error = result.get("error", "host recipe request failed")
                if request["op"] == "open" and error == "incompatible host recipe protocol":
                    raise OSError(_PROTOCOL_ERROR)
                raise OSError(error)
            return result

    def _serve(self):
        while True:
            try:
                client, _ = self.proxy.accept()
            except OSError:
                return
            with client:
                try:
                    client.settimeout(1815)
                    with client.makefile("rb") as stream:
                        data = stream.readline(MAX_REQUEST + 1)
                    if len(data) > MAX_REQUEST or not data.endswith(b"\n"):
                        raise ValueError("invalid recipe command")
                    req = json.loads(data)
                    argv = req["argv"]
                    result = self.call(
                        {"op": "run", "argv": argv, "cwd": req["cwd"], "timeout": 1800}
                    )
                    if (
                        result["code"] == 0
                        and len(argv) == 3
                        and argv[0] == "port"
                        and argv[2] == "5432/tcp"
                    ):
                        port = self._database_port(argv[1])
                        result["stdout"] = f"127.0.0.1:{port}\n"
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    result = {"code": 1, "stdout": "", "stderr": str(exc)}
                try:
                    client.sendall(json.dumps(result).encode() + b"\n")
                except OSError:
                    pass

    def _database_port(self, name):
        if name not in self.ports:
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            listener.listen(32)
            self.ports[name] = listener

            def forward():
                while True:
                    try:
                        conn, _ = listener.accept()
                    except OSError:
                        return
                    with conn:
                        try:
                            self.call({"op": "postgres", "name": name}, tcp=conn)
                        except OSError:
                            continue

            threading.Thread(target=forward, daemon=True).start()
        return self.ports[name].getsockname()[1]

    def _shutdown(self):
        for sock in [self.proxy, *self.ports.values(), self.control]:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            sock.close()
        self.directory.cleanup()

    def close(self):
        try:
            self.call({"op": "close"})
        finally:
            self._shutdown()


@contextmanager
def _channels():
    local, remote = socket.socketpair()
    with local, remote:
        yield local, remote
