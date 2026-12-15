import hashlib
from pathlib import Path
from unittest.mock import Mock

import pytest

from sadoc.config import ConfigError, parse

ARCHIVE = b"private input"
DIGEST = hashlib.sha256(ARCHIVE).hexdigest()


def declaration(key="owner/demo", tag="v1", asset="fixture.tar.gz", digest=DIGEST):
    return (
        f'[[repos."{key}".release_inputs]]\ntag = "{tag}"\nasset = "{asset}"\nsha256 = "{digest}"\n'
    )


@pytest.mark.parametrize(
    "setting",
    [
        declaration(key="demo"),
        declaration(asset="../file"),
        declaration(asset="*.tar.gz"),
        declaration(tag="--help"),
        declaration(digest=""),
        declaration() * 2,
        declaration() + 'repository = "other/repo"\n',
    ],
)
def test_config_rejects_ambiguous_release_inputs(setting):
    with pytest.raises(ConfigError, match="release_inputs"):
        parse(setting)


def test_stage_verifies_once_and_keeps_repositories_separate(tmp_path):
    from sadoc.release_inputs import stage

    cfg = parse(declaration())
    gh = Mock()

    def download(*args, **kwargs):
        assert args[:2] == ("release", "download")
        assert args[args.index("--repo") + 1] == "github.com/owner/demo"
        assert args[args.index("--pattern") + 1] == "fixture.tar.gz"
        Path(args[args.index("--output") + 1]).write_bytes(ARCHIVE)

    gh.run.side_effect = download
    with stage(cfg, gh, "owner/demo") as first:
        assert (first / "fixture.tar.gz").read_bytes() == ARCHIVE
        with stage(cfg, gh, "owner/demo") as again:
            assert again == first
        with stage(cfg, gh, "other/demo") as other:
            assert other is None
        gh.run.assert_called_once()
    assert not first.exists()


def test_stage_digest_mismatch_cleans_partial_download(tmp_path):
    from sadoc.release_inputs import stage

    cfg = parse(declaration())
    gh = Mock()
    paths = []

    def download(*args, **kwargs):
        path = Path(args[args.index("--output") + 1])
        paths.append(path)
        path.write_bytes(b"corrupt")

    gh.run.side_effect = download
    with pytest.raises(ValueError, match="SHA-256"), stage(cfg, gh, "owner/demo"):
        pytest.fail("unverified input became available")
    assert len(paths) == 1 and not paths[0].parent.exists()


def test_session_uses_only_its_declared_mount_and_scrubs_github_token(tmp_path, monkeypatch):
    from sadoc.piworker import PiModel, PiSession

    monkeypatch.setenv("SADOC_CACHE_DIR", str(tmp_path / "shared"))
    monkeypatch.setenv("SADOC_RELEASE_INPUTS", "/unexpected")
    monkeypatch.setenv("GH_TOKEN", "operator-secret")
    model = PiModel("test", "http://localhost:1", "test")
    source = tmp_path / "private"
    env = PiSession(
        tmp_path, model, tmp_path, scrub_env=False, release_inputs_dir=source
    )._build_env()
    assert env["SADOC_RELEASE_INPUTS"] == str(source)
    assert env["SADOC_RESTRICT_CHECKOUT"] == "1"
    assert "GH_TOKEN" not in env
    assert "SADOC_RELEASE_INPUTS" not in PiSession(tmp_path, model, tmp_path)._build_env()


def test_auto_release_inputs_requires_boolean():
    with pytest.raises(ConfigError, match="auto_release_inputs"):
        parse('[repos."owner/demo"]\nauto_release_inputs = "yes"')
