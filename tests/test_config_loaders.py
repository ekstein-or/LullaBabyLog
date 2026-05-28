"""Loader-level tests for ``agent.config`` file-based configs.

Production tests use the real ``config/*.toml`` (the defaults); this file
verifies the loaders themselves — point ``LULLABOT_CONFIG_DIR`` at a
fixture directory and confirm the right errors are raised on
missing/malformed/invalid input.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from agent.config import (
    CONFIG_DIR_ENV,
    RuntimeConfig,
    ValidationConfig,
    VoiceConfig,
    load_runtime,
    load_validation,
    load_voice,
)


def _seed(dir_: Path, name: str, content: str) -> None:
    (dir_ / name).write_text(textwrap.dedent(content), encoding="utf-8")


_GOOD_VOICE = """\
version = "1.0"
turn_reminder = "x"
error_reply = "x"
system_template = "x"

[emoji]
feed = "🍼"

[confirmation_templates]
feed_with_amount = "x"
feed_food_only = "x"
diaper = "x"
sleep_start = "x"
sleep_end = "x"
weight = "x"
note = "x"
generic = "x"
edit = "x"
edit_noop = "x"
duplicate_prefix = "x"

[profile_confirmation_templates]
name_consented = "x"
name_declined = "x"
optional_offered = "x"
fields_saved = "x"
generic = "x"
"""

_GOOD_RUNTIME = """\
reply_max_tokens = 80
max_tool_iterations = 3
working_memory_char_budget = 16000
dedupe_window_seconds = 300
future_ts_slack_seconds = 300
baby_log_subdir = "Baby Log"
"""

_GOOD_VALIDATION = """\
amount_ml_max = 2000.0
weight_g_event_max = 30000.0
weight_g_profile_min = 200.0
weight_g_profile_max = 30000.0
height_cm_min = 20.0
height_cm_max = 130.0
name_max_length = 60
min_baby_dob = "2018-01-01"
"""


@pytest.fixture
def cfg_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    _seed(tmp_path, "voice.toml", _GOOD_VOICE)
    _seed(tmp_path, "runtime.toml", _GOOD_RUNTIME)
    _seed(tmp_path, "validation.toml", _GOOD_VALIDATION)
    return tmp_path


def test_loaders_return_typed_models(cfg_dir: Path) -> None:
    assert isinstance(load_voice(), VoiceConfig)
    assert isinstance(load_runtime(), RuntimeConfig)
    assert isinstance(load_validation(), ValidationConfig)


def test_load_voice_rejects_unsupported_version(cfg_dir: Path) -> None:
    _seed(cfg_dir, "voice.toml", _GOOD_VOICE.replace('version = "1.0"', 'version = "9.9"'))
    with pytest.raises(ValueError, match=r"version '9\.9' unsupported"):
        load_voice()


def test_load_voice_rejects_extra_top_level_keys(cfg_dir: Path) -> None:
    _seed(cfg_dir, "voice.toml", _GOOD_VOICE + '\nunknown_key = "boom"\n')
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        load_voice()


def test_missing_file_raises_file_not_found(cfg_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (cfg_dir / "voice.toml").unlink()
    with pytest.raises(FileNotFoundError, match="config file missing"):
        load_voice()


def test_malformed_toml_raises_value_error(cfg_dir: Path) -> None:
    _seed(cfg_dir, "runtime.toml", "not = valid = toml")
    with pytest.raises(ValueError, match="malformed TOML"):
        load_runtime()


def test_validation_rejects_inverted_weight_range(cfg_dir: Path) -> None:
    _seed(
        cfg_dir,
        "validation.toml",
        _GOOD_VALIDATION.replace("weight_g_profile_max = 30000.0", "weight_g_profile_max = 100.0"),
    )
    with pytest.raises(ValueError, match="weight_g_profile_min must be"):
        load_validation()


def test_runtime_rejects_zero_max_tokens(cfg_dir: Path) -> None:
    _seed(
        cfg_dir,
        "runtime.toml",
        _GOOD_RUNTIME.replace("reply_max_tokens = 80", "reply_max_tokens = 0"),
    )
    with pytest.raises(ValueError, match="reply_max_tokens"):
        load_runtime()


def test_env_var_override_takes_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = tmp_path / "alt"
    other.mkdir()
    _seed(other, "voice.toml", _GOOD_VOICE.replace('error_reply = "x"', 'error_reply = "custom"'))
    _seed(other, "runtime.toml", _GOOD_RUNTIME)
    _seed(other, "validation.toml", _GOOD_VALIDATION)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(other))
    assert load_voice().error_reply == "custom"
