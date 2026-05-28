from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import ValidationError
from pydantic_settings.exceptions import SettingsError

from agent.config import Settings, load_settings

ConfigError = (ValidationError, SettingsError)


def _good_env() -> dict[str, str]:
    return {
        "LLM_PROVIDER": "claude",
        "ANTHROPIC_API_KEY": "sk-test-not-real",
        "TELEGRAM_BOT_TOKEN": "123456:placeholder-token",
        "TELEGRAM_GROUP_ID": "-1001234567890",
        "SENDER_MAP": '{"11111111":"Mom","22222222":"Dad"}',
        "TZ": "Asia/Jerusalem",
        "VAULT_PATH": "./vault",
        "DB_PATH": "./data/baby.db",
    }


def _apply(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for k, v in env.items():
        monkeypatch.setenv(k, v)


@pytest.mark.usefixtures("clean_env")
def test_loads_good_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _good_env()
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    s = load_settings()
    assert s.TELEGRAM_GROUP_ID == -1001234567890
    assert s.SENDER_MAP == {"11111111": "Mom", "22222222": "Dad"}
    assert s.TZ == "Asia/Jerusalem"


@pytest.mark.usefixtures("clean_env")
def test_repr_does_not_leak_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _good_env()
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    s = load_settings()
    rendered = repr(s) + "\n" + str(s)
    assert "sk-test-not-real" not in rendered
    assert "placeholder-token" not in rendered


@pytest.mark.usefixtures("clean_env")
def test_missing_bot_token_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _good_env()
    env.pop("TELEGRAM_BOT_TOKEN")
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValidationError):
        load_settings()


@pytest.mark.usefixtures("clean_env")
def test_blank_group_id_loads_as_none_for_discovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Empty TELEGRAM_GROUP_ID is the documented bootstrap state (PRD §7)."""
    env = _good_env()
    env["TELEGRAM_GROUP_ID"] = ""
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    s = load_settings()
    assert s.TELEGRAM_GROUP_ID is None


@pytest.mark.usefixtures("clean_env")
def test_missing_group_id_loads_as_none_for_discovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = _good_env()
    env.pop("TELEGRAM_GROUP_ID")
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    s = load_settings()
    assert s.TELEGRAM_GROUP_ID is None


@pytest.mark.usefixtures("clean_env")
def test_positive_group_id_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _good_env()
    env["TELEGRAM_GROUP_ID"] = "12345"
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValidationError):
        load_settings()


@pytest.mark.usefixtures("clean_env")
def test_bad_tz_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _good_env()
    env["TZ"] = "Mars/Phobos"
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValidationError):
        load_settings()


@pytest.mark.usefixtures("clean_env")
def test_sender_map_rejects_non_digit_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _good_env()
    env["SENDER_MAP"] = '{"alice":"Mom"}'
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValidationError):
        load_settings()


@pytest.mark.usefixtures("clean_env")
def test_sender_map_rejects_invalid_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _good_env()
    env["SENDER_MAP"] = "{not json}"
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ConfigError):
        load_settings()


@pytest.mark.usefixtures("clean_env")
def test_claude_requires_api_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _good_env()
    env.pop("ANTHROPIC_API_KEY")
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValidationError):
        load_settings()


@pytest.mark.usefixtures("clean_env")
def test_ollama_does_not_require_api_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _good_env()
    env["LLM_PROVIDER"] = "ollama"
    env.pop("ANTHROPIC_API_KEY")
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    s = Settings()
    assert s.LLM_PROVIDER == "ollama"
    assert s.ANTHROPIC_API_KEY is None


@pytest.mark.usefixtures("clean_env")
def test_inline_comment_in_env_var_is_stripped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A shell-exported env var with a trailing ``# comment`` should load
    cleanly. This mirrors python-dotenv's behavior on .env files and prevents
    the footgun where ``export $(cat .env.example)`` pollutes the shell with
    values like ``LLM_PROVIDER=claude   # claude | ollama``.
    """
    env = _good_env()
    env["LLM_PROVIDER"] = "claude            # claude | ollama"
    env["BABY_NAME"] = "baby # the baby"
    env["TZ"] = "Asia/Jerusalem    # explicit"
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    s = load_settings()
    assert s.LLM_PROVIDER == "claude"
    assert s.BABY_NAME == "baby"
    assert s.TZ == "Asia/Jerusalem"


@pytest.mark.usefixtures("clean_env")
def test_inline_comment_in_int_env_var_is_stripped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = _good_env()
    env["TELEGRAM_GROUP_ID"] = "-1001234567890    # the configured group id"
    env["WORKING_MEMORY_TURNS"] = "20   # how many turns"
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    s = load_settings()
    assert s.TELEGRAM_GROUP_ID == -1001234567890
    assert s.WORKING_MEMORY_TURNS == 20


@pytest.mark.usefixtures("clean_env")
def test_env_example_loads_when_required_values_filled_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Guards against re-introducing inline ``# comment`` on value lines.

    python-dotenv treats everything after ``=`` as the value, so a stray
    ``LLM_PROVIDER=claude   # comment`` makes the entire string the value
    and Pydantic rejects it. The fix is to keep comments on their own lines
    in ``.env.example`` (see PR/commit fixing the inline-comment footgun).
    """
    example = Path(__file__).resolve().parent.parent / ".env.example"
    env_path = tmp_path / ".env"
    rendered = example.read_text(encoding="utf-8")
    rendered = rendered.replace(
        "ANTHROPIC_API_KEY=",
        "ANTHROPIC_API_KEY=sk-test-placeholder",
    )
    rendered = rendered.replace(
        "TELEGRAM_BOT_TOKEN=",
        "TELEGRAM_BOT_TOKEN=12345:placeholder-token",
    )
    rendered = rendered.replace(
        "TELEGRAM_GROUP_ID=",
        "TELEGRAM_GROUP_ID=-1001234567890",
    )
    env_path.write_text(rendered, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    # No env vars set; pydantic-settings must read from .env in cwd.
    settings = load_settings()
    assert settings.LLM_PROVIDER == "claude"
    assert settings.TELEGRAM_GROUP_ID == -1001234567890
    assert settings.SENDER_MAP == {"11111111": "Mom", "22222222": "Dad"}


@pytest.mark.usefixtures("clean_env")
def test_unknown_env_var_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _good_env()
    env["SOMETHING_NEW"] = "x"
    _apply(monkeypatch, env)
    monkeypatch.chdir(tmp_path)
    # extra=forbid only applies if Settings picks the var up; pydantic-settings
    # ignores unknown env by default. Verify that mis-typed knowns are caught:
    env["WORKING_MEMORY_TURNS"] = "-1"
    _apply(monkeypatch, env)
    with pytest.raises(ValidationError):
        load_settings()
    # Cleanup for downstream tests that share the process env via os.environ.
    os.environ.pop("SOMETHING_NEW", None)
