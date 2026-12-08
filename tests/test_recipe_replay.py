import runpy
import sqlite3
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/replay-recipes"


@pytest.fixture
def replay():
    return runpy.run_path(str(SCRIPT))


def make_db(db, status="ok", verify='test "$HELLO" = world', ci_only=None):
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE repo_setup(repo, status, setup_command, verify_command)")
        conn.execute(
            "INSERT INTO repo_setup VALUES ('owner/demo', ?, 'export HELLO=world', ?)",
            (status, verify),
        )
        if ci_only is not None:
            conn.execute("ALTER TABLE repo_setup ADD COLUMN ci_only")
            conn.execute("UPDATE repo_setup SET ci_only=?", (ci_only,))


def test_staging_replay_reads_an_isolated_minimal_snapshot(tmp_path, replay):
    db = tmp_path / "snapshot #1.db"
    make_db(db)
    setup, verify, ci_only = replay["read_recipe"](db, "owner/demo")
    assert setup == "export HELLO=world"
    assert verify == 'test "$HELLO" = world'
    assert not ci_only


@pytest.mark.parametrize(("status", "command"), [("blocked", "pytest"), ("ok", "NONE"), ("ok", "")])
def test_unusable_or_ci_only_recipe_fails(tmp_path, replay, status, command):
    db = tmp_path / "snapshot.db"
    make_db(db, status, command, "deployment requires production")
    with pytest.raises(ValueError):
        replay["read_recipe"](db, "owner/demo")


def test_replay_preserves_the_shell_exit_and_ci_only_notes(tmp_path, replay, capsys):
    db = tmp_path / "snapshot.db"
    make_db(db, verify="exit 34", ci_only="deployment")
    checkout = tmp_path / "owner__demo"
    checkout.mkdir()
    session = Mock()
    session.bash.side_effect = [
        {"success": True, "data": {"exitCode": 0}},  # isolation check
        {"success": True, "data": {"exitCode": 34, "output": "verify failed"}},
    ]
    ctx = Mock()
    ctx.__enter__ = Mock(return_value=session)
    ctx.__exit__ = Mock(return_value=None)
    func = replay["replay"]
    with patch.dict(func.__globals__, {"PiSession": Mock(return_value=ctx)}):
        assert func(db, "owner/demo", checkout) == 34
    assert "export HELLO=world" in session.bash.call_args.args[0]
    assert "exit 34" in session.bash.call_args.args[0]
    out = capsys.readouterr().out
    assert "deployment" in out and "verify failed" in out


def test_staging_replay_discards_obsolete_pnpm_override(tmp_path, replay):
    db = tmp_path / "snapshot.db"
    make_db(db, verify="PNPM_CONFIG_STRICT_DEP_BUILDS=false pnpm install --frozen-lockfile")
    with pytest.raises(ValueError, match="strict"):
        replay["read_recipe"](db, "owner/demo")


def test_staging_replay_provides_its_verified_release_asset(tmp_path, replay):
    import hashlib

    from sadoc.config import parse

    data = b"private fixture"
    cfg = parse(
        '[[repos."owner/demo".release_inputs]]\n'
        'tag = "inputs-v1"\nasset = "input.bin"\n'
        f'sha256 = "{hashlib.sha256(data).hexdigest()}"\n'
    )
    db = tmp_path / "snapshot.db"
    make_db(db, verify='test -r "$SADOC_RELEASE_INPUTS/input.bin"')
    func = replay["replay"]
    gh = Mock()
    mounted = []

    def download(*args, **kwargs):
        Path(args[args.index("--output") + 1]).write_bytes(data)

    def shell(*args, release_inputs_dir, **kwargs):
        assert (release_inputs_dir / "input.bin").read_bytes() == data
        mounted.append(release_inputs_dir)
        ctx = Mock()
        ctx.__enter__ = Mock(return_value=Mock())
        ctx.__exit__ = Mock(return_value=None)
        return ctx

    gh.run.side_effect = download
    with patch.dict(
        func.__globals__,
        {
            "Gh": Mock(return_value=gh),
            "PiSession": shell,
            "_execute_recipe": Mock(return_value=(True, "")),
        },
    ):
        assert func(db, "owner/demo", tmp_path, cfg) == 0
    assert len(mounted) == 1 and not mounted[0].exists()
