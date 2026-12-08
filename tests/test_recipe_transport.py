import json
import socket
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest

from sadoc import recipe_host, recipe_transport


@contextmanager
def broker(tmp_path, monkeypatch):
    checkout = tmp_path / ".sadoc-checkouts/demo__app"
    checkout.mkdir(parents=True)
    path = str(tmp_path / "host.sock")
    monkeypatch.setattr(recipe_transport, "SOCKET", path)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(path)
        server.listen(1)

        def accept():
            with server.accept()[0] as connection:
                recipe_host.serve(connection, tmp_path, tmp_path)

        thread = threading.Thread(target=accept, daemon=True)
        thread.start()
        try:
            yield checkout
        finally:
            thread.join(3)
            assert not thread.is_alive()


def shell(client, workspace, args):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(3)
        sock.connect(client.path)
        sock.sendall(json.dumps({"argv": args, "cwd": str(workspace)}).encode() + b"\n")
        with sock.makefile("rb") as reader:
            return json.load(reader)


def test_scoped_proxy_passes_only_registered_commands_and_database_stream(tmp_path, monkeypatch):
    class Session:
        def __init__(self, path, cache, session):
            self.path = path

        def run(self, args, path, timeout):
            assert path == self.path
            return {"code": 0, "stdout": "", "stderr": ""}

        def postgres_pipe(self, name, stream):
            assert name == "job-db"
            stream.sendall(b"hello from job-db")
            return self

        def poll(self):
            return 0

        def close(self):
            pass

    monkeypatch.setattr(recipe_host, "RecipeRuntime", Session)
    with broker(tmp_path, monkeypatch) as workspace:
        client = recipe_transport.HostRecipes(workspace, "abcdef123456")
        try:
            result = shell(client, workspace, ["port", "job-db", "5432/tcp"])
            host, port = result["stdout"].strip().rsplit(":", 1)
            assert host == "127.0.0.1"
            with socket.create_connection((host, int(port)), timeout=3) as connection:
                assert connection.recv(100) == b"hello from job-db"
        finally:
            client.close()
        assert not Path(client.path).exists()


def test_registration_rejects_another_checkout_root(tmp_path, monkeypatch):
    with broker(tmp_path, monkeypatch), pytest.raises(OSError, match="disposable checkout"):
        recipe_transport.HostRecipes(tmp_path, "abcdef123456")


def test_protocol_mismatch_reports_rollout_step_before_registration(tmp_path, monkeypatch):
    monkeypatch.setattr(recipe_host, "PROTOCOL", recipe_transport.PROTOCOL - 1)
    monkeypatch.setattr(recipe_host, "register", lambda *args: pytest.fail("registered worker"))
    with (
        broker(tmp_path, monkeypatch) as workspace,
        pytest.raises(
            OSError, match=rf"protocol {recipe_transport.PROTOCOL}.*install-host-recipes"
        ),
    ):
        recipe_transport.HostRecipes(workspace, "abcdef123456")


def test_host_cleanup_on_worker_disconnect(tmp_path, monkeypatch):
    closed = threading.Event()

    class Session:
        def __init__(self, *args):
            pass

        def close(self):
            closed.set()

    monkeypatch.setattr(recipe_host, "RecipeRuntime", Session)
    with broker(tmp_path, monkeypatch) as workspace:
        client = recipe_transport.HostRecipes(workspace, "abcdef123456")
        client._shutdown()
        assert closed.wait(2)


def test_nested_browser_runner_request_reaches_the_registered_database(tmp_path, monkeypatch):
    import os
    import shutil
    import subprocess

    from sadoc.recipe_runtime import RecipeRuntime

    if not shutil.which("node"):
        pytest.skip("Node is needed for the Playwright helper")
    calls = []

    def podman(self, args, timeout, *, cleanup=False):
        calls.append(args)
        return {"code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(RecipeRuntime, "_podman", podman)
    with broker(tmp_path, monkeypatch) as workspace:
        package = workspace / "app"
        pw = package / "node_modules/playwright"
        pw.mkdir(parents=True)
        (pw / "package.json").write_text('{"version":"1.60.0"}')
        shim = tmp_path / "podman"
        shim.write_text(
            "#!/usr/bin/env python3\nimport json, sys\n"
            "open('browser-request.json', 'w').write(json.dumps(sys.argv[1:]))\n"
        )
        shim.chmod(0o755)
        client = recipe_transport.HostRecipes(workspace, "abcdef123456")
        try:
            assert (
                shell(client, package, ["network", "create", "--disable-dns", "net"])["code"] == 0
            )
            database = [
                "run",
                "--label",
                "io.sadoc.session=abcdef123456",
                "-d",
                "--rm",
                "--name",
                "db",
                "--network",
                "net",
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
            assert shell(client, package, database)["code"] == 0
            host_name = calls[-1][calls[-1].index("--name") + 1]
            url = "postgres://tester:fixture@localhost:5432/tests"
            proc = subprocess.run(
                [
                    "node",
                    str(Path(__file__).resolve().parents[1] / "extensions/playwright-runner.mjs"),
                    "--database",
                    "db",
                    "--postgres-env",
                    "DATABASE_URL",
                    "--browser",
                    "chromium",
                    "--",
                    "npm",
                    "test",
                ],
                cwd=package,
                capture_output=True,
                text=True,
                env={
                    **os.environ,
                    "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
                    "SADOC_WORKSPACE": str(workspace),
                    "SADOC_TOOL_CACHE": str(tmp_path),
                    "SADOC_SANDBOX": "1",
                    "SADOC_HOST_TRANSPORT": "1",
                    "SADOC_CONTAINER_RUNTIME": "podman",
                    "DATABASE_URL": url,
                },
            )
            assert proc.returncode == 0, proc.stderr
            request = json.loads((package / "browser-request.json").read_text())
            result = shell(client, package, request)
            assert result["code"] == 0, result
            browser = calls[-1]
            assert browser[browser.index("--network") + 1] == "container:" + host_name
            assert "--userns=container:" + host_name in browser
            assert f"{workspace}:/src:ro" in browser and "DATABASE_URL=" + url in browser
            assert browser.count("--volume") == 1
            assert "app" in browser and browser[-2:] == ["npm", "test"]
        finally:
            client.close()
