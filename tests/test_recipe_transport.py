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
