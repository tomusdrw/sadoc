import base64
import json
import socket
import subprocess
import sys
from threading import Thread

import pytest

from sadoc import github_app
from sadoc.github_app import GitHubApp, GitHubAppError


def decode(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


@pytest.fixture
def key(tmp_path):
    path = tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "RSA", "-out", path], capture_output=True, check=True
    )
    path.chmod(0o600)
    return path


def run_signer(conn, key):
    return subprocess.run(
        [sys.executable, "-m", "sadoc.recipe_signer", "345", str(key)],
        stdin=conn,
        capture_output=True,
        timeout=10,
    )


def test_host_signer_serves_only_fixed_claims_and_preserves_orchestrator_mode(key, monkeypatch):
    address = str(key.parent / "sign.sock")
    monkeypatch.setattr(github_app, "SIGNER_SOCKET", address)
    monkeypatch.setenv("SADOC_HOST_RECIPES", "1")
    monkeypatch.delenv(github_app.KEY_FD_ENV, raising=False)
    results = []
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(address)
        listener.listen()

        def server():
            for _ in range(2):
                conn, _ = listener.accept()
                with conn:
                    results.append(run_signer(conn, key))

        thread = Thread(target=server, daemon=True)
        thread.start()
        app = GitHubApp(345, "owner", require_protected_key=True)
        signed = app._jwt()
        with pytest.raises(GitHubAppError, match="signer"):
            GitHubApp(999, "owner", require_protected_key=True)._jwt()
        thread.join(10)
    assert len(results) == 2
    assert all(r.returncode == 0 and not r.stdout and not r.stderr for r in results)
    header, claims, signature = signed.split(".")
    assert json.loads(decode(header)) == {"alg": "RS256", "typ": "JWT"}
    payload = json.loads(decode(claims))
    assert set(payload) == {"iss", "exp", "iat"} and payload["iss"] == "345"
    assert 0 < payload["exp"] - payload["iat"] <= 600
    public_key = key.with_name("public.pem")
    subprocess.run(["openssl", "pkey", "-in", key, "-pubout", "-out", public_key], check=True)
    signature_file = key.with_name("signature")
    signature_file.write_bytes(decode(signature))
    subprocess.run(
        ["openssl", "dgst", "-sha256", "-verify", public_key, "-signature", signature_file],
        input=f"{header}.{claims}".encode(),
        capture_output=True,
        check=True,
    )


@pytest.mark.parametrize("invalid", ["file_mode", "link", "ancestor_link"])
def test_signer_refuses_unprotected_keys(key, invalid):
    if invalid == "file_mode":
        key.chmod(0o644)
    elif invalid == "link":
        link = key.with_suffix(".symlink")
        link.symlink_to(key)
        key = link
    else:
        directory = key.parent / "storage"
        directory.mkdir()
        link = key.parent / "alias"
        link.symlink_to(directory, target_is_directory=True)
        subdir = directory / "keys"
        subdir.mkdir()
        key.rename(subdir / key.name)
        key = link / "keys" / key.name
    server, client = socket.socketpair()
    with client:
        with server:
            result = run_signer(server, key)
        assert not client.recv(1024)
    assert result.returncode != 0 and not result.stdout
    assert b"PRIVATE KEY" not in result.stderr


def test_signer_refuses_stdio_and_unavailable_host_socket(key, monkeypatch):
    p = run_signer(subprocess.DEVNULL, key)
    assert p.returncode != 0 and not p.stdout
    monkeypatch.setattr(github_app, "SIGNER_SOCKET", str(key.parent / "missing.sock"))
    monkeypatch.setenv("SADOC_HOST_RECIPES", "1")
    monkeypatch.delenv(github_app.KEY_FD_ENV, raising=False)
    with pytest.raises(GitHubAppError, match="signer"):
        GitHubApp(345, "owner", require_protected_key=True)._jwt()


def test_request_bytes_cannot_select_an_app_claim_or_payload(key):
    server, client = socket.socketpair()
    with client:
        client.sendall(b'{"iss":"other-app","exp":9999999999,"message":"caller input"}\n')
        with server:
            result = run_signer(server, key)
            assert result.returncode == 0
            token = client.recv(8192).decode("ascii").strip()
    payload = json.loads(decode(token.split(".")[1]))
    assert set(payload) == {"iss", "iat", "exp"}
    assert payload["iss"] == "345"
    assert payload["exp"] != 9999999999
