"""One systemd-activated host recipe session. The control socket is orchestrator-only."""

from __future__ import annotations

import json
import os
import re
import select
import socket
import sys
import threading
from contextlib import ExitStack, closing
from pathlib import Path

from .recipe_protocol import MAX_REQUEST, PROTOCOL
from .recipe_runtime import RecipeRuntime


def read_message(stream, limit):
    line = stream.readline(limit + 1)
    if len(line) > limit or not line.endswith(b"\n"):
        raise ValueError("incomplete or oversized recipe message")
    data = json.loads(line)
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    return data


def write_message(sock, value):
    sock.sendall(json.dumps(value).encode() + b"\n")


def register(workroot, cache, request):
    root = workroot.resolve(strict=True) / ".sadoc-checkouts"
    cwd = Path(request["workspace"])
    if (
        root.is_symlink()
        or cwd.parent != root
        or cwd.resolve(strict=True) != cwd
        or not cwd.is_dir()
        or not re.fullmatch(r"[a-zA-Z0-9-]+__[a-zA-Z0-9_.-]+", cwd.name)
    ):
        raise ValueError("expected a disposable checkout under the configured work directory")
    session = request["session"]
    if not re.fullmatch(r"[0-9a-f]{12}(?:-w[1-3])?", session):
        raise ValueError("invalid session ID")
    return RecipeRuntime(cwd, cache.resolve(strict=True), session)


def _cancel_on_disconnect(control, runtime, stopped):
    poll = select.poll()
    poll.register(control, select.POLLHUP | select.POLLRDHUP | select.POLLERR)
    while not stopped.is_set():
        if poll.poll(250):
            runtime.close()
            return


def serve(control, workroot, cache):
    runtime = None
    children = []
    # Each request gets a separate reply channel. TCP connections stay in the
    # worker network namespace, even when their descriptors cross into this one.
    with ExitStack() as session:
        while True:
            marker, fds, flags, _ = socket.recv_fds(control, 1, 2, socket.MSG_CMSG_CLOEXEC)
            with ExitStack() as call:
                channels = []
                for fd in fds:
                    try:
                        channels.append(call.enter_context(closing(socket.socket(fileno=fd))))
                    except OSError:
                        os.close(fd)
                        raise
                if not marker:
                    return
                if flags & socket.MSG_CTRUNC or not channels or marker != b"Q":
                    raise ValueError("invalid recipe transport")
                reply = channels[0]
                try:
                    reply.settimeout(15)
                    with reply.makefile("rb") as reader:
                        req = read_message(reader, MAX_REQUEST)
                    op = req["op"]
                    if runtime is None:
                        if op != "open" or len(channels) != 1:
                            raise ValueError("open the recipe session first")
                        if req.get("protocol") != PROTOCOL:
                            raise ValueError("incompatible host recipe protocol")
                        runtime = register(workroot, cache, req)
                        session.callback(runtime.close)
                        stopped = threading.Event()
                        watcher = threading.Thread(
                            target=_cancel_on_disconnect,
                            args=(control, runtime, stopped),
                            daemon=True,
                        )
                        watcher.start()
                        session.callback(stopped.set)
                        result = {"protocol": PROTOCOL}
                    elif op == "run" and len(channels) == 1:
                        argv = req["argv"]
                        if not isinstance(argv, list) or not all(isinstance(v, str) for v in argv):
                            raise ValueError("invalid command arguments")
                        result = runtime.run(
                            argv, Path(req["cwd"]), min(1800, max(1, int(req["timeout"])))
                        )
                    elif op == "postgres" and len(channels) == 2:
                        stream = channels[1]
                        children[:] = [child for child in children if child.poll() is None]
                        if (
                            stream.family != socket.AF_INET
                            or stream.type != socket.SOCK_STREAM
                            or stream.getpeername()[0] != "127.0.0.1"
                            or len(children) >= 64
                        ):
                            raise ValueError("expected a worker-local database connection")
                        child = runtime.postgres_pipe(req["name"], stream)
                        children.append(child)
                        result = {}
                    elif op == "close" and len(channels) == 1:
                        session.close()
                        write_message(reply, {"ok": True})
                        return
                    else:
                        raise ValueError("unknown recipe operation")
                    write_message(reply, {"ok": True, **result})
                except (KeyError, ValueError, TypeError, OSError, RuntimeError) as exc:
                    write_message(reply, {"ok": False, "error": str(exc)[:500]})


def main():
    if len(sys.argv) != 3 or os.geteuid() == 0:
        raise SystemExit("recipe host requires a dedicated unprivileged user, work root and cache")
    with socket.socket(fileno=os.dup(0)) as control:
        serve(control, Path(sys.argv[1]), Path(sys.argv[2]))


if __name__ == "__main__":
    main()
