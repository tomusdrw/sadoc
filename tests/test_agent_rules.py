import logging
from unittest.mock import Mock

import pytest

from sadoc import config
from sadoc.pipeline import Worker, load_prompt
from sadoc.piworker import TurnResult
from sadoc.ui_config import _validation_error


@pytest.fixture
def default_rules(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    rules = tmp_path / ".config/agents/AGENTS.md"
    rules.parent.mkdir(parents=True)
    rules.write_text("Zostaw {{ERROR}}.\n", encoding="utf-8")
    return rules


def test_default_rules_are_literal_and_precede_rendered_task(default_rules):
    prompt = load_prompt("fixci", UPDATES="widget", ERROR="test failed")
    header, _, task = prompt.partition("\n\n---\n\n")
    assert header == "# Reguły agentów (globalne)\n\nZostaw {{ERROR}}."
    assert "test failed" in task and "widget" in task and "{{ERROR}}" not in task


@pytest.mark.parametrize("disabled", [True, False], ids=["disabled", "blank-file"])
def test_no_rules_preserve_template_without_warning(default_rules, caplog, disabled):
    if not disabled:
        default_rules.write_text(" \n\t", encoding="utf-8")
    cfg = config.parse('[agent]\nrules_file = ""' if disabled else "")
    expected = (config.REPO_ROOT / "prompts/prepare.md").read_text()
    assert load_prompt("prepare", rules_file=cfg.rules_file) == expected
    assert not caplog.records


@pytest.mark.parametrize(
    "content",
    [None, "ą".encode() * 8192 + b"x", b"\xff"],
    ids=["missing", "over-16-kib", "invalid-utf8"],
)
def test_unusable_rules_warn_and_preserve_task(tmp_path, caplog, content):
    path = tmp_path / "rules.md"
    if content is not None:
        path.write_bytes(content)
    expected = (config.REPO_ROOT / "prompts/prepare.md").read_text()
    assert load_prompt("prepare", rules_file=path) == expected
    assert any(r.levelno == logging.WARNING and "rules.md" in r.message for r in caplog.records)


def test_worker_reads_custom_rules_for_each_task_including_exact_limit(tmp_path, default_rules):
    settings = '[agent]\nrules_file = "~/custom.md"'
    assert _validation_error(settings, "") is None
    worker = Worker(config.parse(settings), Mock(), Mock())
    worker.failed_ci_logs = Mock(return_value="CI failed")
    git = Mock()
    git.changed_files.return_value = []
    session = Mock()
    session.prompt.return_value = TurnResult(text="no changes")

    for rules in ("ą" * 8192, "Nowe reguły"):
        (tmp_path / "custom.md").write_text(rules, encoding="utf-8")
        worker.fix_ci("o", "r", 1, "deps", "main", [], git, session)
        prompt = session.prompt.call_args.args[0]
        assert prompt.startswith(f"# Reguły agentów (globalne)\n\n{rules}\n\n---\n\n")
        assert prompt.count("# Reguły agentów (globalne)") == 1
        assert "CI failed" in prompt


def test_rules_file_must_be_a_string():
    with pytest.raises(config.ConfigError, match=r"agent\.rules_file"):
        config.parse("[agent]\nrules_file = false")
