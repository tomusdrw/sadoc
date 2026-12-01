"""Rootless host-side Podman operations for the supported verification recipes."""

from __future__ import annotations

import os
import pwd
import re
import selectors
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from . import policy

_ALIAS = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,80}")
_BUILD = [
    "build",
    "-f",
    ".tmp-visual-build/Containerfile",
    "-t",
    "sadoc-visual-base:local",
    ".tmp-visual-build",
]
_BASE = re.compile(
    rb"FROM (mcr\.microsoft\.com/playwright:v[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}-noble)\n"
)
_INSTALL = b"RUN apt-get update -qq && apt-get install -y -qq python3.12-venv >/dev/null && rm -rf /var/lib/apt/lists/*\n"
_POSTGRES = "docker.io/library/postgres:16-alpine"
_OUTPUT_LIMIT = 128 * 1024
_DIRECTORY = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW


def _result(code, stdout="", stderr=""):
    return {"code": code, "stdout": stdout, "stderr": stderr}


def _stop(process):
    # Do not reap an exited group leader before killing its descendants.
    if process.returncode is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=5)


class RecipeRuntime:
    """One trusted workspace registration, one private set of resource names."""

    def __init__(self, workspace: Path, cache: Path, session: str):
        if not _ALIAS.fullmatch(session):
            raise ValueError("invalid session")
        self.workspace = Path(workspace)
        if not self.workspace.is_absolute():
            raise ValueError("workspace must be absolute")
        # The orchestrator owns the checkout parent. A recipe only sees the
        # checkout itself. Pin its identity for build inputs and browser mounts.
        self._directory = os.open(self.workspace, _DIRECTORY)
        self.session = session
        self._prefix = "sadoc-job-" + uuid.uuid4().hex
        self._network = self._prefix + "-net"
        self._database = self._prefix + "-pg"
        self._browser = self._prefix + "-browser"
        self._tag = "localhost/" + self._prefix + ":visual"
        self._network_alias = self._db_alias = self._image_id = ""
        self._db_port = 0
        self._pg_user = self._pg_db = ""
        self._build_attempted = self._browser_attempted = False
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._pipes = []
        # The cache belongs to the recipe shell. Neither supported container
        # operation needs to mount it or use it as runtime configuration.

    def _spawn(self, args, stdin, stdout, stderr):
        uid = os.geteuid()
        if uid == 0:
            raise ValueError("the recipe runtime requires an unprivileged user")
        account = pwd.getpwuid(uid)
        runtime_dir = f"/run/user/{uid}"
        return subprocess.Popen(
            ["/usr/bin/podman", *args],
            cwd="/",
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": account.pw_dir,
                "USER": account.pw_name,
                "LOGNAME": account.pw_name,
                "XDG_RUNTIME_DIR": runtime_dir,
                "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime_dir}/bus",
            },
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )

    def _podman(self, args, timeout, *, cleanup=False):
        process = self._spawn(args, subprocess.DEVNULL, subprocess.PIPE, subprocess.PIPE)
        out, err = bytearray(), bytearray()
        deadline = time.monotonic() + timeout
        try:
            with selectors.DefaultSelector() as streams:
                streams.register(process.stdout, selectors.EVENT_READ, out)
                streams.register(process.stderr, selectors.EVENT_READ, err)
                while streams.get_map() or process.poll() is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or (self._closing.is_set() and not cleanup):
                        return _result(124, stderr="Podman operation timed out or session closed")
                    for key, _ in streams.select(min(0.25, remaining)):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            streams.unregister(key.fileobj)
                            continue
                        key.data.extend(chunk)
                        del key.data[:-_OUTPUT_LIMIT]
            return _result(
                process.returncode, out.decode(errors="replace"), err.decode(errors="replace")
            )
        finally:
            _stop(process)
            process.stdout.close()
            process.stderr.close()

    def run(self, argv: list[str], cwd: Path, timeout: int) -> dict:
        if (
            not isinstance(argv, list)
            or not 1 <= len(argv) <= 48
            or any(not isinstance(a, str) or len(a) > 4096 or "\0" in a for a in argv)
            or Path(cwd) != self.workspace
            or type(timeout) not in (int, float)
            or not 0 < timeout <= 1800
        ):
            return _result(1, stderr="invalid recipe runtime request")
        # Both runtime calls in the browser wrapper use the workspace root;
        # no caller-selected path is ever passed as the host process cwd.
        if argv[:3] == ["run", "--label", f"io.sadoc.session={self.session}"]:
            argv = ["run", *argv[3:]]
        reason = policy.violation(" ".join(argv))
        if reason:
            return _result(1, stderr=reason)
        if not self._lock.acquire(blocking=False):
            return _result(1, stderr="another recipe operation is in progress")
        try:
            if self._closing.is_set():
                return _result(1, stderr="closed recipe session")
            return self._dispatch(argv, timeout)
        except (OSError, ValueError) as exc:
            return _result(1, stderr=str(exc))
        finally:
            self._lock.release()

    def _dispatch(self, args, timeout):
        match args:
            case ["network", "create", "--disable-dns", name] if (
                _ALIAS.fullmatch(name) and not self._network_alias
            ):
                # Reserve before invoking Podman: an interrupted creation can still
                # leave a resource behind. close() must know which name to remove.
                self._network_alias = name
                return self._podman(["network", "create", "--disable-dns", self._network], timeout)
            case ["network", "rm", name] if name and name == self._network_alias:
                result = self._podman(["network", "rm", self._network], timeout)
                if result["code"] == 0:
                    self._network_alias = ""
                return result
            case ["port", name, "5432/tcp"] | ["logs", name] if name and name == self._db_alias:
                return self._podman([args[0], self._database, *args[2:]], timeout)
            case ["exec", name, "pg_isready", "-h", "127.0.0.1", "-U", user, "-d", database] if (
                name
                and name == self._db_alias
                and user == self._pg_user
                and database == self._pg_db
            ):
                return self._podman(
                    [
                        "exec",
                        self._database,
                        "pg_isready",
                        "-h",
                        "127.0.0.1",
                        "-U",
                        self._pg_user,
                        "-d",
                        self._pg_db,
                    ],
                    timeout,
                )
            case ["rm", "-f", name] if name and name == self._db_alias:
                result = self._podman(["rm", "-fv", self._database], timeout)
                if result["code"] == 0:
                    self._db_alias = ""
                    self._db_port = 0
                return result
            case [
                "run",
                "-d",
                "--rm",
                "--name",
                name,
                "--network",
                network,
                "-p",
                "127.0.0.1::5432",
                "-e",
                user,
                "-e",
                password,
                "-e",
                database,
                "-e",
                "PGDATA=/var/lib/postgresql/sadoc-data",
                "docker.io/library/postgres:16-alpine",
            ] if (
                network
                and network == self._network_alias
                and not self._db_alias
                and _ALIAS.fullmatch(name)
                and re.fullmatch(r"POSTGRES_USER=[a-zA-Z_][a-zA-Z0-9_]{0,62}", user)
                and re.fullmatch(r"POSTGRES_DB=[a-zA-Z_][a-zA-Z0-9_]{0,62}", database)
                and re.fullmatch(r"POSTGRES_PASSWORD=[a-zA-Z0-9._-]{1,128}", password)
            ):
                self._db_alias = name
                self._pg_user = user.split("=", 1)[1]
                self._pg_db = database.split("=", 1)[1]
                return self._podman(
                    [
                        "run",
                        "--label",
                        f"io.sadoc.session={self.session}",
                        "-d",
                        "--rm",
                        "--name",
                        self._database,
                        "--network",
                        self._network,
                        "-p",
                        "127.0.0.1::5432",
                        "-e",
                        user,
                        "-e",
                        password,
                        "-e",
                        database,
                        "-e",
                        "PGDATA=/var/lib/postgresql/sadoc-data",
                        _POSTGRES,
                    ],
                    timeout,
                )
            case [
                "run",
                "--rm",
                "--userns=keep-id",
                "--user",
                user,
                "--shm-size=2g",
                "--volume",
                volume,
                "--workdir",
                "/tmp",
                "localhost/sadoc-visual-base:local",
                "bash",
                "/src/.tmp-visual-build/run.sh",
            ] if (
                self._image_id
                and volume == f"{self.workspace}:/src:ro"
                and re.fullmatch(r"[0-9]{1,10}:[0-9]{1,10}", user)
            ):
                if not os.path.samestat(os.fstat(self._directory), self.workspace.lstat()):
                    raise ValueError("the registered checkout was replaced")
                self._browser_attempted = True
                return self._podman(
                    [
                        "run",
                        "--rm",
                        "--name",
                        self._browser,
                        "--pull=never",
                        "--label",
                        f"io.sadoc.session={self.session}",
                        "--userns=keep-id",
                        "--user",
                        f"{os.geteuid()}:{os.getegid()}",
                        "--shm-size=2g",
                        "--volume",
                        f"{self.workspace}:/src:ro",
                        "--workdir",
                        "/tmp",
                        self._image_id,
                        "bash",
                        "/src/.tmp-visual-build/run.sh",
                    ],
                    timeout,
                )
        if args == _BUILD:
            return self._build(timeout)
        raise ValueError("unsupported operation or unowned resource")

    def _build(self, timeout):
        self._image_id = ""
        directory = os.open(".tmp-visual-build", _DIRECTORY, dir_fd=self._directory)
        try:
            fd = os.open(
                "Containerfile", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory
            )
            with os.fdopen(fd, "rb") as file:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("expected a regular Containerfile")
                contents = file.read(513)
        finally:
            os.close(directory)
        base = _BASE.match(contents)
        if not base or contents[base.end() :] != _INSTALL:
            raise ValueError("unsupported browser Containerfile")
        self._build_attempted = True
        with tempfile.TemporaryDirectory(prefix="sadoc-visual-", dir="/tmp") as tmp:
            context = Path(tmp) / "context"
            context.mkdir()
            (context / "Containerfile").write_bytes(b"FROM " + base[1] + b"\n" + _INSTALL)
            image_id = Path(tmp) / "image-id"
            result = self._podman(
                ["build", "--force-rm", "--iidfile", str(image_id), "-t", self._tag, str(context)],
                timeout,
            )
            if result["code"] == 0:
                digest = image_id.read_text().strip().removeprefix("sha256:")
                if not re.fullmatch(r"[a-f0-9]{64}", digest):
                    raise ValueError("Podman did not return an image digest")
                self._image_id = "sha256:" + digest
            return result

    def postgres_pipe(self, name: str, stream: socket.socket) -> subprocess.Popen:
        """Relay to the private loopback mapping of this session's live database."""
        with self._lock:
            if self._closing.is_set() or not name or name != self._db_alias:
                raise ValueError("unowned database container")
            self._pipes = [p for p in self._pipes if p.poll() is None]
            if len(self._pipes) >= 64:
                raise ValueError("too many database connections")

            def current_port():
                mapping = self._podman(["port", self._database, "5432/tcp"], 5)
                match = re.fullmatch(r"127[.]0[.]0[.]1:([0-9]{1,5})", mapping["stdout"].strip())
                if mapping["code"] or not match or not 1 <= int(match[1]) <= 65535:
                    raise ValueError("missing loopback port for the job database")
                return int(match[1])

            port = self._db_port or current_port()
            self._db_port = 0
            with socket.create_connection(("127.0.0.1", port), timeout=5) as database:
                # The container could exit and release its port during connect.
                # Verify ownership before giving the relay either byte stream.
                if current_port() != port:
                    raise ValueError("job database port changed during connect")
                self._db_port = port
                database.settimeout(None)
                pipe = subprocess.Popen(
                    ["/usr/bin/socat", "STDIO", f"FD:{database.fileno()}"],
                    pass_fds=(database.fileno(),),
                    stdin=stream,
                    stdout=stream,
                    stderr=subprocess.DEVNULL,
                    cwd="/",
                    env={},
                    start_new_session=True,
                )
            self._pipes.append(pipe)
            return pipe

    def close(self):
        self._closing.set()
        with self._lock:
            if self._directory < 0:
                return
            errors = []
            try:
                for pipe in self._pipes:
                    try:
                        _stop(pipe)
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        errors.append(str(exc))
                for needed, args in (
                    (self._browser_attempted, ["rm", "-fv", "--ignore", self._browser]),
                    (self._db_alias, ["rm", "-fv", "--ignore", self._database]),
                    (self._network_alias, ["network", "rm", "--ignore", self._network]),
                    (self._build_attempted, ["image", "rm", "--ignore", "--no-prune", self._tag]),
                ):
                    if needed:
                        try:
                            result = self._podman(args, 20, cleanup=True)
                            if result["code"]:
                                errors.append(result["stderr"][-500:])
                        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                            errors.append(str(exc))
                if errors:
                    raise OSError("recipe resource cleanup failed: " + "; ".join(errors))
            finally:
                os.close(self._directory)
                self._directory = -1
