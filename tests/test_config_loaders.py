"""Loader-level tests for ``agent.config`` file-based configs.

Production tests use the real ``config/*.toml`` (the defaults); this file
verifies the loaders themselves -- point ``LULLABOT_CONFIG_DIR`` at a
fixture directory and confirm the right errors are raised on
missing/malformed/invalid input.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from agent.config import (
    CONFIG_DIR_ENV,
    InsightsConfig,
    RuntimeConfig,
    ValidationConfig,
    VoiceConfig,
    load_insights,
    load_runtime,
    load_validation,
    load_voice,
)


def _seed(dir_: Path, name: str, content: str) -> None:
    (dir_ / name).write_text(textwrap.dedent(content), encoding="utf-8")


def _voice_examples_block() -> str:
    """Emit the minimum 10 EN + 10 HE examples to satisfy the validator."""
    parts: list[str] = []
    for i in range(10):
        parts.append(
            "[[examples]]\n"
            'lang = "en"\n'
            f'context = "en{i}"\n'
            f'user = "u{i}"\n'
            f'assistant = "a{i}"\n'
        )
    for i in range(10):
        parts.append(
            "[[examples]]\n"
            'lang = "he"\n'
            f'context = "he{i}"\n'
            f'user = "ש{i}"\n'
            f'assistant = "ב{i}"\n'
        )
    return "\n".join(parts)


_SYSTEM_TMPL_LINE = (
    'system_template = "'
    "{now_local}|{tz}|{sender_name}|{baby}|{reply_language}|"
    "{first_event_today}|{consented_name_str}|{gender_str}|"
    "{dob_str}|{weight_str}|{height_str}"
    '"'
)

_GOOD_VOICE = """\
version = "2.4"
error_reply = "x"
turn_reminder = "x"
prompt_cache = true
persona = "p"
never_do = ["a", "b", "c"]
time_calibration = "t"
""" + _SYSTEM_TMPL_LINE + """

[emoji]
status = ["✓"]
category = ["🍼"]
context = ["☕"]
banned = ["❤️"]

[emoji.event]
feed = "🍼"
sleep_start = "💤"
sleep_end = "💤"
diaper = "🧷"
weight = "⚖️"
note = "📝"

""" + _voice_examples_block() + """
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

[setup.en]
intro = "x"
gender = "x"
dob = "x"
weight = "x"
height = "x"
twins = "x"
twin_intro = "x"
done = "x"
done_with_name = "x"
cancelled = "x"
already_complete = "x"
unrecognized = "x"

[setup.he]
intro = "x"
gender = "x"
dob = "x"
weight = "x"
height = "x"
twins = "x"
twin_intro = "x"
done = "x"
done_with_name = "x"
cancelled = "x"
already_complete = "x"
unrecognized = "x"

[profile_view.en]
empty = "x"
header = "x"
unknown = "x"
edit_hint = "x"
label_name = "x"
label_gender = "x"
label_dob = "x"
label_weight = "x"
label_height = "x"

[profile_view.he]
empty = "x"
header = "x"
unknown = "x"
edit_hint = "x"
label_name = "x"
label_gender = "x"
label_dob = "x"
label_weight = "x"
label_height = "x"
"""

_GOOD_RUNTIME = """\
reply_max_tokens = 80
max_tool_iterations = 3
working_memory_char_budget = 16000
dedupe_window_seconds = 300
future_ts_slack_seconds = 300
baby_log_subdir = "Baby Log"

[proactive]
enabled = true
silence_hours = 12
dedup_hours = 18

[[proactive.slots]]
name = "morning"
hour = 8
minute = 0
copy_en = "Morning"
copy_he = "בוקר"

[[proactive.slots]]
name = "evening"
hour = 20
minute = 0
copy_en = "Evening"
copy_he = "ערב"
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


_GOOD_INSIGHTS = """\
version = "1.0"

[wake_windows]
enabled = true
buckets = [
  { max_weeks = 4, low_min = 30, high_min = 60 },
  { max_weeks = 9999, low_min = 150, high_min = 270 },
]

[predictions]
enabled = true
feed_interval_lookback = 6

[hydration]
enabled = true
target_wet_per_day = 6
low_wet_floor = 3

[disclaimer]
verify_en = "v"
verify_he = "בדיקה"
low_hydration_en = "l"
low_hydration_he = "נמוך"

[nudges]
enabled = false
quiet_start = "22:00"
quiet_end = "07:00"
max_per_day = 4
min_gap_minutes = 90

[[nudges.rules]]
name = "hydration"
enabled = false
metric = "hours_since_wet_diaper"
threshold_hours = 6.0
copy_en = "c"
copy_he = "תזכורת"
"""


@pytest.fixture
def cfg_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv(CONFIG_DIR_ENV, str(tmp_path))
    _seed(tmp_path, "voice.toml", _GOOD_VOICE)
    _seed(tmp_path, "runtime.toml", _GOOD_RUNTIME)
    _seed(tmp_path, "validation.toml", _GOOD_VALIDATION)
    _seed(tmp_path, "insights.toml", _GOOD_INSIGHTS)
    return tmp_path


def test_loaders_return_typed_models(cfg_dir: Path) -> None:
    assert isinstance(load_voice(), VoiceConfig)
    assert isinstance(load_runtime(), RuntimeConfig)
    assert isinstance(load_validation(), ValidationConfig)
    assert isinstance(load_insights(), InsightsConfig)


def test_insights_active_rules_respects_master_switch(cfg_dir: Path) -> None:
    # Master switch off → no active rules even if a rule is enabled.
    enabled_rule = _GOOD_INSIGHTS.replace(
        'name = "hydration"\nenabled = false', 'name = "hydration"\nenabled = true'
    )
    _seed(cfg_dir, "insights.toml", enabled_rule)
    assert load_insights().nudges.active_rules == []
    # Master switch on + rule on → one active rule.
    both_on = enabled_rule.replace("[nudges]\nenabled = false", "[nudges]\nenabled = true")
    _seed(cfg_dir, "insights.toml", both_on)
    active = load_insights().nudges.active_rules
    assert len(active) == 1
    assert active[0].name == "hydration"


def test_insights_rejects_unordered_wake_windows(cfg_dir: Path) -> None:
    bad = _GOOD_INSIGHTS.replace("max_weeks = 9999,", "max_weeks = 2,")
    _seed(cfg_dir, "insights.toml", bad)
    with pytest.raises(ValueError, match="ascending max_weeks"):
        load_insights()


def test_insights_rejects_bad_quiet_time(cfg_dir: Path) -> None:
    bad = _GOOD_INSIGHTS.replace('quiet_start = "22:00"', 'quiet_start = "25:00"')
    _seed(cfg_dir, "insights.toml", bad)
    with pytest.raises(ValueError, match="HH:MM"):
        load_insights()


def test_load_voice_rejects_unsupported_version(cfg_dir: Path) -> None:
    _seed(cfg_dir, "voice.toml", _GOOD_VOICE.replace('version = "2.4"', 'version = "9.9"'))
    with pytest.raises(ValueError, match=r"version '9\.9' unsupported"):
        load_voice()


def test_load_voice_rejects_extra_top_level_keys(cfg_dir: Path) -> None:
    _seed(cfg_dir, "voice.toml", _GOOD_VOICE + '\nunknown_key = "boom"\n')
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        load_voice()


def test_missing_file_raises_file_not_found(cfg_dir: Path) -> None:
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
