from pathlib import Path

import pytest

from sadoc.recipe_runtime import RecipeRuntime

SESSION = "1234567890ab-w1"
NETWORK = "rm-net-aaa"
DATABASE = "rm-pg-bbb"
BASE = "mcr.microsoft.com/playwright:v1.65.1-noble"
BUILD = [
    "build",
    "-f",
    ".tmp-visual-build/Containerfile",
    "-t",
    "sadoc-visual-base:local",
    ".tmp-visual-build",
]
PG = [
    "run",
    "-d",
    "--rm",
    "--name",
    DATABASE,
    "--network",
    NETWORK,
    "-p",
    "127.0.0.1::5432",
    "-e",
    "POSTGRES_USER=tester",
    "-e",
    "POSTGRES_PASSWORD=fixture",
    "-e",
    "POSTGRES_DB=tests",
    "-e",
    "PGDATA=/var/lib/postgresql/sadoc-data",
    "docker.io/library/postgres:16-alpine",
]


@pytest.fixture
def runner(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    runtime = RecipeRuntime(work, cache, SESSION)
    calls = []

    def podman(args, timeout, *, cleanup=False):
        calls.append(args)
        if args[0] == "build":
            context = Path(args[-1])
            assert context != work / ".tmp-visual-build"
            assert {p.name for p in context.iterdir()} == {"Containerfile"}
            assert (context / "Containerfile").read_text().startswith("FROM " + BASE + "\n")
            Path(args[args.index("--iidfile") + 1]).write_text("sha256:" + "a" * 64)
        return {"code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(runtime, "_podman", podman)
    yield runtime, work, calls
    runtime.close()


def test_database_uses_private_names_for_every_operation(runner):
    rt, root, calls = runner

    def run(args):
        return rt.run(args, root, 1)

    assert run(["network", "create", "--disable-dns", NETWORK])["code"] == 0
    assert run(PG)["code"] == 0
    assert run(["port", DATABASE, "5432/tcp"])["code"] == 0
    assert (
        run(["exec", DATABASE, "pg_isready", "-h", "127.0.0.1", "-U", "tester", "-d", "tests"])[
            "code"
        ]
        == 0
    )
    assert run(["logs", DATABASE])["code"] == 0
    assert run(["rm", "-f", DATABASE])["code"] == 0
    assert run(["network", "rm", NETWORK])["code"] == 0
    assert all(NETWORK not in argv and DATABASE not in argv for argv in calls)
    assert run(["port", DATABASE, "5432/tcp"])["code"] != 0
    with pytest.raises(ValueError):
        rt.postgres_pipe(DATABASE, None)


def test_typed_browser_runs_only_current_workspace_and_own_build(runner):
    rt, root, calls = runner
    build = root / ".tmp-visual-build"
    build.mkdir()
    file = build / "Containerfile"
    file.write_text(
        f"FROM {BASE}\nRUN apt-get update -qq && apt-get install -y -qq python3.12-venv >/dev/null && rm -rf /var/lib/apt/lists/*\n"
    )
    browser = [
        "run",
        "--rm",
        "--userns=keep-id",
        "--user",
        "1000:1000",
        "--shm-size=2g",
        "--volume",
        str(root) + ":/src:ro",
        "--workdir",
        "/tmp",
        "localhost/sadoc-visual-base:local",
        "bash",
        "/src/.tmp-visual-build/run.sh",
    ]
    assert rt.run(browser, root, 1)["code"] != 0
    assert rt.run(BUILD, root, 1)["code"] == 0
    assert rt.run(browser, root, 1)["code"] == 0
    assert "sha256:" + "a" * 64 in calls[-1]
    assert calls[-1][calls[-1].index("--volume") + 1] == f"{root}:/src:ro"
    former = root.parent / "moved-checkout"
    root.rename(former)
    root.mkdir()
    try:
        assert rt.run(browser, root, 1)["code"] != 0
    finally:
        root.rmdir()
        former.rename(root)
    assert "localhost/sadoc-visual-base:local" not in calls[-1]
    assert rt.run([a.replace(":/src:ro", ":/src:rw") for a in browser], root, 1)["code"] != 0
    file.write_text(f"FROM {BASE}\nRUN touch /changed\n")
    assert rt.run(BUILD, root, 1)["code"] != 0
    file.unlink()
    file.symlink_to(root.parent / "outside")
    assert rt.run(BUILD, root, 1)["code"] != 0


@pytest.mark.parametrize(
    "argv",
    [
        ["info"],
        ["logs", DATABASE],
        ["network", "rm", NETWORK],
        ["system", "prune"],
        ["image", "inspect", "test"],
        ["run", "--privileged", "busybox"],
        ["network", "create", "--driver", "host", NETWORK],
        ["exec", DATABASE, "sh"],
        ["network", "create", "--disable-dns", "-f"],
        [*BUILD, "--volume=/etc:/etc"],
        ["run", "--label", "io.sadoc.session=other", *PG[1:]],
    ],
)
def test_unowned_or_unsupported_commands_never_reach_runtime(runner, argv):
    rt, root, calls = runner
    assert rt.run(argv, root, 30)["code"] != 0
    assert calls == []


def test_sessions_cannot_claim_each_others_resources(runner, monkeypatch):
    rt, root, calls = runner
    other = RecipeRuntime(root, root.parent / "cache", SESSION)
    monkeypatch.setattr(other, "_podman", rt._podman)
    request = ["network", "create", "--disable-dns", NETWORK]
    assert rt.run(request, root, 2)["code"] == 0
    assert other.run(request, root, 2)["code"] == 0
    assert calls[0][-1] != calls[1][-1]
    other.close()
    assert rt.run(["network", "rm", NETWORK], root, 2)["code"] == 0
    assert other.run(request, root, 2)["code"] != 0


def test_wrong_cwd_does_not_dispatch(runner):
    rt, root, calls = runner
    assert rt.run(["network", "create", "--disable-dns", NETWORK], root.parent, 1)["code"] != 0
    assert not calls


def test_output_and_duration_are_bounded(tmp_path, monkeypatch):
    import subprocess
    import sys

    rt = RecipeRuntime(tmp_path, tmp_path, SESSION)
    command = "import sys; sys.stdout.write('x' * 300000); sys.stderr.write('end')"

    def spawn(args, stdin, stdout, stderr):
        return subprocess.Popen(
            [sys.executable, "-c", command],
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )

    monkeypatch.setattr(rt, "_spawn", spawn)
    try:
        result = rt._podman(["unused"], 5)
        assert result["code"] == 0
        assert 0 < len(result["stdout"]) <= 128 * 1024
        assert result["stderr"] == "end"
        command = "import time; time.sleep(120)"
        assert rt._podman(["unused"], 0.1)["code"] == 124
    finally:
        rt.close()


def test_database_stream_is_bound_to_session_container(runner, monkeypatch):
    import socket
    import subprocess

    rt, root, calls = runner
    assert rt.run(["network", "create", "--disable-dns", NETWORK], root, 1)["code"] == 0
    assert rt.run(PG, root, 1)["code"] == 0
    host_name = calls[-1][calls[-1].index("--name") + 1]
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]

        lookups = []

        def mapping(args, timeout, **kwargs):
            lookups.append(args)
            assert args == ["port", host_name, "5432/tcp"]
            return {"code": 0, "stdout": f"127.0.0.1:{port}\n"}

        monkeypatch.setattr(rt, "_podman", mapping)
        observed = []

        def spawn(args, **kw):
            observed.append((args, kw))
            return result

        result = subprocess.Popen(["true"], start_new_session=True)
        monkeypatch.setattr(subprocess, "Popen", spawn)
        client, server = socket.socketpair()
        with client, server:
            assert rt.postgres_pipe(DATABASE, server) is result
            args, kw = observed[0]
            assert args == ["/usr/bin/socat", "STDIO", f"FD:{kw['pass_fds'][0]}"]
            assert kw["stdin"] is server and kw["stdout"] is server
            assert rt.postgres_pipe(DATABASE, server) is result
            assert len(lookups) == 3
    monkeypatch.setattr(rt, "_podman", lambda *a, **k: {"code": 0})
    assert result.wait(timeout=3) == 0


@pytest.mark.parametrize("published", ["0.0.0.0:1234", "127.0.0.1:0", "127.0.0.1:65536", ""])
def test_database_relay_refuses_unexpected_port(runner, monkeypatch, published):
    rt, root, _ = runner
    assert rt.run(["network", "create", "--disable-dns", NETWORK], root, 1)["code"] == 0
    assert rt.run(PG, root, 1)["code"] == 0
    with monkeypatch.context() as patch:
        patch.setattr(rt, "_podman", lambda *a: {"code": 0, "stdout": published})
        with pytest.raises(ValueError, match="missing loopback port"):
            rt.postgres_pipe(DATABASE, None)


def test_database_relay_refuses_changed_mapping_before_forwarding(runner, monkeypatch):
    import socket

    rt, root, _ = runner
    assert rt.run(["network", "create", "--disable-dns", NETWORK], root, 1)["code"] == 0
    assert rt.run(PG, root, 1)["code"] == 0
    with socket.socket() as listener, monkeypatch.context() as patch:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        ports = iter([listener.getsockname()[1], 1])
        patch.setattr(rt, "_podman", lambda *a: {"code": 0, "stdout": f"127.0.0.1:{next(ports)}"})
        with pytest.raises(ValueError, match="port changed"):
            rt.postgres_pipe(DATABASE, None)
        assert not rt._pipes and not rt._db_port


def test_runtime_launch_uses_clean_fixed_environment(tmp_path, monkeypatch):
    import subprocess

    rt = RecipeRuntime(tmp_path, tmp_path, SESSION)
    monkeypatch.setenv("CONTAINER_HOST", "test-endpoint")
    monkeypatch.setenv("GH_TOKEN", "test-secret")
    monkeypatch.setattr("os.geteuid", lambda: 65534)
    captured = []

    def popen(args, **kw):
        captured.append((args, kw))

    monkeypatch.setattr(subprocess, "Popen", popen)
    rt._spawn(["port", "owned", "5432/tcp"], None, None, None)
    args, kw = captured[0]
    assert args[0] == "/usr/bin/podman"
    assert kw["cwd"] == "/"
    assert set(kw["env"]) == {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
    }
    rt.close()


def test_registration_remains_bound_to_original_checkout(runner):
    rt, root, _ = runner
    former = root.parent / "moved"
    root.rename(former)
    root.mkdir()
    new_context = root / ".tmp-visual-build"
    new_context.mkdir()
    (new_context / "Containerfile").write_text(
        f"FROM {BASE}\nRUN apt-get update -qq && apt-get install -y -qq python3.12-venv >/dev/null && rm -rf /var/lib/apt/lists/*\n"
    )
    assert rt.run(BUILD, root, 1)["code"] != 0


def test_cleanup_still_removes_network_when_container_removal_errors(runner, monkeypatch):
    rt, root, calls = runner
    assert rt.run(["network", "create", "--disable-dns", NETWORK], root, 1)["code"] == 0
    assert rt.run(PG, root, 1)["code"] == 0

    def cleanup(args, timeout, *, cleanup=False):
        calls.append(args)
        if args[0] == "rm":
            raise OSError("test failure")
        return {"code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(rt, "_podman", cleanup)
    with pytest.raises(OSError):
        rt.close()
    assert calls[-1][:2] == ["network", "rm"]


def test_nested_pg17_and_browser_share_only_the_session_database(runner):
    rt, root, calls = runner
    package = root / "apps" / "web app"
    package.mkdir(parents=True)
    create = ["network", "create", "--disable-dns", NETWORK]
    assert rt.run(create, package, 1)["stdout"].strip() == NETWORK
    pg17 = [
        "run",
        "--userns=keep-id",
        "--user",
        "0:0",
        *PG[1:-1],
        "docker.io/library/postgres:17-alpine",
    ]
    assert rt.run(pg17, package, 1)["stdout"].strip() == DATABASE
    assert calls[-1][-1] == "docker.io/library/postgres:17-alpine"
    private_db = calls[-1][calls[-1].index("--name") + 1]
    command = [
        "sadoc-playwright",
        BASE,
        "container:" + DATABASE,
        "TEST_DATABASE_URL=postgres://tester:fixture@localhost:5432/tests",
        "smoke",
        "npm",
        "test",
    ]
    assert rt.run(command, package, 1)["code"] == 0
    argv = calls[-1]
    assert argv[argv.index("--network") + 1] == "container:" + private_db
    assert argv[argv.index("--volume") + 1] == f"{root}:/src:ro"
    assert argv.count("--volume") == 1
    assert "apps/web app" in argv and argv[-2:] == ["npm", "test"]
    count = len(calls)
    for index, value in [
        (1, "other/image:1"),
        (2, "host"),
        (2, "container:other"),
        (3, "LD_PRELOAD=/tmp/lib"),
    ]:
        invalid = command.copy()
        invalid[index] = value
        assert rt.run(invalid, package, 1)["code"] != 0
    assert rt.run(command, root / ".." / root.name, 1)["code"] != 0
    link = root / "linked"
    link.symlink_to(root.parent, target_is_directory=True)
    assert rt.run(command, link, 1)["code"] != 0
    assert len(calls) == count


def test_disabled_probes_and_missing_flags_give_actionable_errors(runner):
    rt, root, calls = runner
    for probe in (["--version"], ["version"], ["ps", "-a"], ["images"], ["pull", "postgres:16"]):
        res = rt.run(probe, root, 10)
        assert res["code"] == 1
        assert "disabled by policy" in res["stderr"]
        assert "host container runtime is available" in res["stderr"]
    missing_dns = rt.run(["network", "create", NETWORK], root, 10)
    assert missing_dns["code"] == 1
    assert "--disable-dns" in missing_dns["stderr"]
    pw = rt.run(["run", "--rm", BASE, "echo", "ok"], root, 10)
    assert pw["code"] == 1
    assert "SADOC_PLAYWRIGHT_RUNNER" in pw["stderr"]
    bad_cwd = rt.run(["network", "create", "--disable-dns", NETWORK], root.parent, 10)
    assert bad_cwd["code"] == 1
    assert "working directory must be inside the checkout" in bad_cwd["stderr"]
    assert calls == []


def test_postgres_run_accepts_short_image_and_reordered_flags_without_weakening_policy(runner):
    rt, root, calls = runner
    assert rt.run(["network", "create", "--disable-dns", NETWORK], root, 10)["code"] == 0
    reordered = [
        "run",
        "--rm",
        "-d",
        "--network",
        NETWORK,
        "--name",
        DATABASE,
        "-e",
        "PGDATA=/var/lib/postgresql/sadoc-data",
        "-e",
        "POSTGRES_DB=tests",
        "-e",
        "POSTGRES_PASSWORD=fixture",
        "-e",
        "POSTGRES_USER=tester",
        "-p",
        "127.0.0.1::5432",
        "postgres:16-alpine",
    ]
    res = rt.run(reordered, root, 10)
    assert res["code"] == 0, res["stderr"]
    assert calls[-1][-1] == "docker.io/library/postgres:16-alpine"
    # Second DB while first is active reports the existing alias.
    second = rt.run([*reordered[:-1], "postgres:17-alpine"], root, 10)
    assert second["code"] == 1
    assert DATABASE in second["stderr"] and "podman rm -f" in second["stderr"]
    # Second network while first is active reports the existing alias.
    second_net = rt.run(["network", "create", "--disable-dns", "other-net"], root, 10)
    assert second_net["code"] == 1
    assert NETWORK in second_net["stderr"] and "podman network rm" in second_net["stderr"]
    # Disallowed extra flags or custom commands are still rejected.
    assert rt.run(["rm", "-f", DATABASE], root, 10)["code"] == 0
    for bad in (
        [*reordered[:-1], "-e", "EXTRA=1", "postgres:16-alpine"],
        [*reordered[:-1], "--volume", f"{root}:/src:ro", "postgres:16-alpine"],
        [*reordered, "echo", "probe"],
    ):
        assert rt.run(bad, root, 10)["code"] == 1


def test_failed_creation_does_not_wedge_session_and_still_cleans_up(runner, monkeypatch):
    rt, root, calls = runner
    outcomes = iter(
        [{"code": 1, "stdout": "", "stderr": "transient"}, {"code": 0, "stdout": "", "stderr": ""}]
    )

    def podman(args, timeout, *, cleanup=False):
        calls.append(args)
        if cleanup:
            return {"code": 0, "stdout": "", "stderr": ""}
        return next(outcomes)

    monkeypatch.setattr(rt, "_podman", podman)
    assert rt.run(["network", "create", "--disable-dns", NETWORK], root, 10)["code"] == 1
    assert rt.run(["network", "create", "--disable-dns", "retry-net"], root, 10)["code"] == 0
    rt.close()
    assert any(c[:2] == ["network", "rm"] for c in calls)
