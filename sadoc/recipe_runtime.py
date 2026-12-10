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
_POSTGRES = {
    "docker.io/library/postgres:16-alpine": "docker.io/library/postgres:16-alpine",
    "postgres:16-alpine": "docker.io/library/postgres:16-alpine",
    "docker.io/library/postgres:17-alpine": "docker.io/library/postgres:17-alpine",
    "postgres:17-alpine": "docker.io/library/postgres:17-alpine",
}
_DISABLED_PROBES = frozenset(
    {
        "--version",
        "-v",
        "version",
        "ps",
        "images",
        "image",
        "pull",
        "inspect",
        "info",
        "stats",
        "top",
        "system",
    }
)
# Both the package path and the suite are positional arguments to bash. The
# checkout is mounted read-only and writes stay in the disposable container.
_BROWSER_SUITE = """mkdir -p "$HOME" /tmp/sadoc-work
cp -a --no-preserve=ownership /src/. /tmp/sadoc-work/
cd -- "/tmp/sadoc-work/$1"
timeout --kill-after=5s 180s node -e "$2"
shift 2
exec "$@"
"""
_OUTPUT_LIMIT = 128 * 1024
_DIRECTORY = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW


def _result(code, stdout="", stderr=""):
    return {"code": code, "stdout": stdout, "stderr": stderr}


def _parse_postgres_run(args: list[str]) -> dict[str, str] | None:
    """Parse the documented PostgreSQL container run command, allowing flag reordering."""
    if len(args) < 2 or args[0] != "run":
        return None
    image = _POSTGRES.get(args[-1])
    if not image:
        return None
    detached = rm = False
    name = network = publish = userns = user_flag = ""
    envs: dict[str, str] = {}
    i = 1
    end = len(args) - 1
    while i < end:
        token = args[i]
        i += 1
        if token in ("-d", "--detach"):
            if detached:
                return None
            detached = True
        elif token == "--rm":
            if rm:
                return None
            rm = True
        elif token == "--userns=keep-id":
            if userns:
                return None
            userns = "keep-id"
        elif token == "--userns":
            if userns or i >= end or args[i] != "keep-id":
                return None
            userns = args[i]
            i += 1
        elif token == "--user=0:0":
            if user_flag:
                return None
            user_flag = "0:0"
        elif token == "--user":
            if user_flag or i >= end or args[i] != "0:0":
                return None
            user_flag = args[i]
            i += 1
        elif token in ("--name", "--network", "-p", "--publish", "-e", "--env") or token.startswith(
            ("--name=", "--network=", "--publish=", "--env=")
        ):
            if "=" in token:
                flag, value = token.split("=", 1)
            else:
                if i >= end:
                    return None
                flag, value = token, args[i]
                i += 1
            if flag == "--name":
                if name:
                    return None
                name = value
            elif flag == "--network":
                if network:
                    return None
                network = value
            elif flag in ("-p", "--publish"):
                if publish or value != "127.0.0.1::5432":
                    return None
                publish = value
            else:
                if "=" not in value:
                    return None
                key, _ = value.split("=", 1)
                if key in envs:
                    return None
                envs[key] = value
        else:
            return None
    if not (detached and rm and name and network and publish):
        return None
    if bool(userns) != bool(user_flag):
        return None
    if set(envs) != {"POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB", "PGDATA"}:
        return None
    if envs["PGDATA"] != "PGDATA=/var/lib/postgresql/sadoc-data":
        return None
    if not (
        _ALIAS.fullmatch(name)
        and re.fullmatch(r"POSTGRES_USER=[a-zA-Z_][a-zA-Z0-9_]{0,62}", envs["POSTGRES_USER"])
        and re.fullmatch(r"POSTGRES_DB=[a-zA-Z_][a-zA-Z0-9_]{0,62}", envs["POSTGRES_DB"])
        and re.fullmatch(r"POSTGRES_PASSWORD=[a-zA-Z0-9._-]{1,128}", envs["POSTGRES_PASSWORD"])
    ):
        return None
    return {
        "name": name,
        "network": network,
        "user": envs["POSTGRES_USER"],
        "password": envs["POSTGRES_PASSWORD"],
        "database": envs["POSTGRES_DB"],
        "image": image,
    }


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
        self._network_attempted = self._db_attempted = False
        self._build_attempted = self._browser_attempted = False
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._pipes = []
        # Cache contents are available to the recipe shell, never mounted by the host.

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
        cwd = Path(cwd)
        if not isinstance(argv, list) or not 1 <= len(argv) <= 48:
            return _result(
                1, stderr="invalid recipe runtime request: expected 1..48 command arguments"
            )
        if any(not isinstance(a, str) or len(a) > 4096 or "\0" in a for a in argv):
            return _result(
                1,
                stderr="invalid recipe runtime request: argument exceeds 4096 bytes or contains NUL",
            )
        if not cwd.is_relative_to(self.workspace) or ".." in cwd.parts:
            return _result(
                1,
                stderr="invalid recipe runtime request: working directory must be inside the checkout",
            )
        if type(timeout) not in (int, float) or not 0 < timeout <= 1800:
            return _result(
                1, stderr="invalid recipe runtime request: timeout must be between 1 and 1800s"
            )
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
            if cwd.resolve(strict=True) != cwd or not cwd.is_dir():
                raise ValueError("expected a package directory within the registered checkout")
            if not os.path.samestat(os.fstat(self._directory), self.workspace.lstat()):
                raise ValueError("the registered checkout was replaced")
            return self._dispatch(argv, cwd, timeout)
        except (OSError, ValueError) as exc:
            return _result(1, stderr=str(exc))
        finally:
            self._lock.release()

    def _dispatch(self, args, cwd, timeout):
        # The host supplies these exact PostgreSQL user mappings itself. The
        # explicit form also works against a local rootless Podman backend.
        pg = _parse_postgres_run(args)
        if pg is not None:
            if self._db_alias:
                raise ValueError(
                    f"a session database ({self._db_alias}) is already running; "
                    f"remove it with 'podman rm -f {self._db_alias}' first"
                )
            if not self._network_alias or pg["network"] != self._network_alias:
                raise ValueError(
                    "database requires the session network created with "
                    "'podman network create --disable-dns <name>'"
                )
            self._db_attempted = True
            result = self._podman(
                [
                    "run",
                    "--label",
                    f"io.sadoc.session={self.session}",
                    "--userns=keep-id",
                    "--user",
                    "0:0",
                    "-d",
                    "--rm",
                    "--name",
                    self._database,
                    "--network",
                    self._network,
                    "-p",
                    "127.0.0.1::5432",
                    "-e",
                    pg["user"],
                    "-e",
                    pg["password"],
                    "-e",
                    pg["database"],
                    "-e",
                    "PGDATA=/var/lib/postgresql/sadoc-data",
                    pg["image"],
                ],
                timeout,
            )
            if result["code"] == 0:
                self._db_alias = pg["name"]
                self._pg_user = pg["user"].split("=", 1)[1]
                self._pg_db = pg["database"].split("=", 1)[1]
                result["stdout"] = pg["name"] + "\n"
            return result
        match args:
            case ["network", "create", "--disable-dns", name] if _ALIAS.fullmatch(name):
                if self._network_alias:
                    raise ValueError(
                        f"a session network ({self._network_alias}) is already active; "
                        f"remove it with 'podman network rm {self._network_alias}' first"
                    )
                # Mark before invoking Podman: an interrupted creation can still
                # leave a resource behind. close() must know which name to remove.
                self._network_attempted = True
                result = self._podman(
                    ["network", "create", "--disable-dns", self._network], timeout
                )
                if result["code"] == 0:
                    self._network_alias = name
                    result["stdout"] = name + "\n"
                return result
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
            case ["sadoc-playwright", image, network, pg_env, smoke, *command] if (
                command and _BASE.fullmatch(f"FROM {image}\n".encode())
            ):
                if network == "none":
                    podman_network = "none"
                elif self._db_alias and network == "container:" + self._db_alias:
                    podman_network = "container:" + self._database
                elif self._network_alias and network == self._network_alias:
                    podman_network = self._network
                else:
                    raise ValueError("expected the session's database or private network")
                env = []
                if pg_env:
                    if not self._db_alias or not re.fullmatch(
                        r"[A-Za-z_][A-Za-z_0-9]*=postgres(?:ql)?://[^\s]+", pg_env
                    ):
                        raise ValueError("expected a test PostgreSQL URL and session database")
                    env = ["--env", pg_env]
                if ":" in str(self.workspace):
                    raise ValueError("unsupported checkout mount path")
                self._browser_attempted = True
                return self._podman(
                    [
                        "run",
                        "--rm",
                        "--init",
                        "--name",
                        self._browser,
                        "--label",
                        f"io.sadoc.session={self.session}",
                        "--userns="
                        + (podman_network if network.startswith("container:") else "keep-id"),
                        "--user",
                        f"{os.geteuid()}:{os.getegid()}",
                        "--shm-size=1g",
                        "--network",
                        podman_network,
                        "--volume",
                        f"{self.workspace}:/src:ro",
                        "--workdir",
                        "/tmp",
                        "--env",
                        "HOME=/tmp/sadoc-playwright",
                        "--env",
                        "PLAYWRIGHT_BROWSERS_PATH=/ms-playwright",
                        *env,
                        image,
                        "bash",
                        "-e",
                        "-o",
                        "pipefail",
                        "-c",
                        _BROWSER_SUITE,
                        "sadoc-playwright",
                        str(cwd.relative_to(self.workspace)),
                        smoke,
                        *command,
                    ],
                    timeout,
                )
        if args == _BUILD:
            return self._build(timeout)
        if args[0] in _DISABLED_PROBES:
            raise ValueError(
                f"podman subcommand '{args[0]}' is disabled by policy "
                "(the host container runtime is available; use only the documented "
                'PostgreSQL lifecycle or node "$SADOC_PLAYWRIGHT_RUNNER")'
            )
        if args[:2] == ["network", "create"] and "--disable-dns" not in args:
            raise ValueError(
                "network create requires '--disable-dns <name>' "
                "(use the documented PostgreSQL recipe)"
            )
        if args[0] == "run" and any("playwright" in a.lower() for a in args[1:]):
            raise ValueError(
                "direct 'podman run' on Playwright images is not supported; "
                'invoke node "$SADOC_PLAYWRIGHT_RUNNER" -- <command> from the package directory'
            )
        raise ValueError(
            "unsupported operation or unowned resource; use the documented PostgreSQL or Playwright recipe"
        )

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
                    (
                        self._db_alias or self._db_attempted,
                        ["rm", "-fv", "--ignore", self._database],
                    ),
                    (
                        self._network_alias or self._network_attempted,
                        ["network", "rm", "--ignore", self._network],
                    ),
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
