"""Configuration loading and validation.

All env vars enter the application here. Secrets are wrapped in ``SecretStr``;
unknown vars are rejected (``extra="forbid"``) so typos in ``.env`` fail loudly.
Validation runs once at startup and surfaces clear messages instead of silent
fallback to defaults.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from datetime import date as date_cls
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Mirrors python-dotenv's inline-comment rule: <space>#<anything>$ on an
# unquoted value is a comment. Applied here so an env var exported into the
# shell by mistake (e.g. ``export $(cat .env.example)``) loads the same way
# a fresh ``.env`` read would. Quoted values (handled by python-dotenv before
# we see them) are unaffected.
_INLINE_COMMENT_RE = re.compile(r"\s+#.*$")


def _strip_inline_comment(value: object) -> object:
    if not isinstance(value, str):
        return value
    return _INLINE_COMMENT_RE.sub("", value).rstrip()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
        case_sensitive=True,
    )

    LLM_PROVIDER: Literal["claude", "ollama"] = "claude"
    ANTHROPIC_API_KEY: SecretStr | None = None
    ANTHROPIC_MODEL: str = "claude-haiku-4-5-20251001"
    OLLAMA_BASE_URL: str = "http://localhost:11434/v1"
    OLLAMA_MODEL: str = "gemma4:e4b"

    TELEGRAM_BOT_TOKEN: SecretStr
    # Optional during bootstrap: if unset, the bot runs in discovery mode and
    # logs the chat id of every incoming message at INFO so the operator can
    # fill ``.env`` (PRD §7 setup step 4). Once set, must be negative.
    TELEGRAM_GROUP_ID: int | None = None
    SENDER_MAP: dict[str, str] = Field(default_factory=dict)

    BABY_NAME: str = "baby"
    TZ: str = "Asia/Jerusalem"
    VAULT_PATH: Path = Path("./vault")
    DB_PATH: Path = Path("./data/baby.db")
    WORKING_MEMORY_TURNS: int = 12
    LOG_LEVEL: str = "INFO"
    # Selects the deployment topology (§15). ``self_host`` (default) writes the
    # Obsidian vault mirror and is the OSS path; ``hosted`` drops Obsidian (the
    # DB is the record). Phase 1 ships ``self_host`` — Obsidian stays ON — but
    # the seam exists so the hosted backend can disable the vault later.
    DEPLOYMENT_MODE: Literal["self_host", "hosted"] = "self_host"

    @field_validator("TELEGRAM_GROUP_ID")
    @classmethod
    def _group_id_is_negative(cls, value: int | None) -> int | None:
        if value is None:
            return None
        if value >= 0:
            raise ValueError(
                "TELEGRAM_GROUP_ID must be a negative integer (group/supergroup chat id) "
                "or left unset for discovery mode."
            )
        return value

    @field_validator("TELEGRAM_GROUP_ID", mode="before")
    @classmethod
    def _empty_string_is_none(cls, value: object) -> object:
        cleaned = _strip_inline_comment(value)
        if isinstance(cleaned, str) and cleaned.strip() == "":
            return None
        return cleaned

    @field_validator(
        "LLM_PROVIDER",
        "ANTHROPIC_MODEL",
        "OLLAMA_BASE_URL",
        "OLLAMA_MODEL",
        "BABY_NAME",
        "TZ",
        "LOG_LEVEL",
        "DEPLOYMENT_MODE",
        mode="before",
    )
    @classmethod
    def _strip_inline_comments_str(cls, value: object) -> object:
        return _strip_inline_comment(value)

    @field_validator("WORKING_MEMORY_TURNS", mode="before")
    @classmethod
    def _strip_inline_comments_int(cls, value: object) -> object:
        return _strip_inline_comment(value)

    @field_validator("SENDER_MAP", mode="before")
    @classmethod
    def _parse_sender_map(cls, value: Any) -> Any:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(f"SENDER_MAP must be valid JSON: {exc.msg}") from None
        if not isinstance(value, dict):
            raise TypeError("SENDER_MAP must be a JSON object of {user_id: display_name}.")
        return value

    @field_validator("SENDER_MAP")
    @classmethod
    def _validate_sender_map(cls, value: dict[str, str]) -> dict[str, str]:
        for key, name in value.items():
            if not key.isdigit():
                raise ValueError(f"SENDER_MAP keys must be numeric user ids; got {key!r}.")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"SENDER_MAP value for {key!r} must be a non-empty string.")
        return value

    @field_validator("TZ")
    @classmethod
    def _validate_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"TZ {value!r} is not a known IANA zone.") from exc
        return value

    @field_validator("WORKING_MEMORY_TURNS")
    @classmethod
    def _validate_turns(cls, value: int) -> int:
        if value < 1:
            raise ValueError("WORKING_MEMORY_TURNS must be at least 1.")
        if value > 200:
            raise ValueError("WORKING_MEMORY_TURNS is unreasonably large (>200).")
        return value

    @model_validator(mode="after")
    def _require_api_key_for_claude(self) -> Settings:
        if self.LLM_PROVIDER == "claude" and (
            self.ANTHROPIC_API_KEY is None or not self.ANTHROPIC_API_KEY.get_secret_value()
        ):
            raise ValueError("LLM_PROVIDER=claude requires ANTHROPIC_API_KEY to be set.")
        return self

    def tz_info(self) -> ZoneInfo:
        return ZoneInfo(self.TZ)


def load_settings() -> Settings:
    return Settings()


# ---- File-based configs (voice, runtime, validation) ---------------------
#
# Three TOML files under ``./config/`` (overridable via ``LULLABOT_CONFIG_DIR``)
# hold the bot's tuning knobs: voice/tonality, runtime behaviour, and
# validation policy. Loaded once at process startup; tests that need to
# inject alternatives point the env var at a fixture directory.

CONFIG_DIR_ENV = "LULLABOT_CONFIG_DIR"
_DEFAULT_CONFIG_DIR = Path("config")
_SUPPORTED_VOICE_VERSIONS: frozenset[str] = frozenset(
    {"2.0", "2.1", "2.2", "2.3", "2.4", "2.5", "2.6"}
)


class ConfirmationTemplates(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    feed_with_amount: str
    feed_food_only: str
    diaper: str
    sleep_start: str
    sleep_end: str
    weight: str
    note: str
    generic: str
    edit: str
    edit_noop: str
    duplicate_prefix: str


class ProfileConfirmationTemplates(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name_consented: str
    name_declined: str
    optional_offered: str
    fields_saved: str
    generic: str


class VoiceExample(BaseModel):
    """A single few-shot exchange shown to the model verbatim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    lang: Literal["en", "he"]
    context: str
    user: str
    assistant: str = ""


class EmojiPolicy(BaseModel):
    """The curated emoji whitelist. Anything outside these lists is banned."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: list[str]
    category: list[str]
    context: list[str]
    banned: list[str]
    event: dict[str, str]


class SetupCopy(BaseModel):
    """Per-language copy for the multi-turn /setup flow."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    intro: str
    gender: str
    dob: str
    weight: str
    height: str
    twins: str
    twin_intro: str
    done: str
    done_with_name: str
    cancelled: str
    already_complete: str
    unrecognized: str


class ProfileViewCopy(BaseModel):
    """Per-language copy for /profile output."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    empty: str
    header: str
    unknown: str
    edit_hint: str
    label_name: str
    label_gender: str
    label_dob: str
    label_weight: str
    label_height: str


class CheckupCopy(BaseModel):
    """Per-language labels for the /checkup pediatrician summary."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str = "Checkup summary"
    period: str = "Period"
    daily_averages: str = "Daily averages"
    weight: str = "Weight"
    feeds: str = "feeds"
    ml: str = "ml"
    wet: str = "wet"
    dirty: str = "dirty"
    naps: str = "naps"
    sleep: str = "sleep"
    none_logged: str = "Nothing logged in this period."
    disclaimer: str = (
        "A logging summary, not a medical assessment — your pediatrician interprets it."
    )


class CheckupByLang(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    en: CheckupCopy = Field(default_factory=CheckupCopy)
    he: CheckupCopy = Field(
        default_factory=lambda: CheckupCopy(
            title="סיכום לביקורת",
            period="תקופה",
            daily_averages="ממוצע יומי",
            weight="משקל",
            feeds="האכלות",
            ml='מ"ל',
            wet="רטובים",
            dirty="יציאות",
            naps="שינות",
            sleep="שינה",
            none_logged="לא תועד דבר בתקופה הזו.",
            disclaimer="סיכום מהיומן, לא הערכה רפואית — רופא/ת הילדים מפרש/ת אותו.",
        )
    )


class SetupCopyByLang(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    en: SetupCopy
    he: SetupCopy


class ProfileViewByLang(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    en: ProfileViewCopy
    he: ProfileViewCopy


class VoiceInputCopy(BaseModel):
    """Copy for voice-note handling. ``heard_prefix`` is language-neutral (it
    just quotes the transcript); the failure lines are per-language."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    heard_prefix: str = '🎙 "{transcript}"'
    failed_en: str = "Couldn't make out that voice note — try again, or type it?"
    failed_he: str = "לא הצלחתי להבין את ההקלטה — אפשר לנסות שוב או לכתוב?"
    too_long_en: str = "That voice note's a bit long for me — a shorter one, or type it?"
    too_long_he: str = "ההקלטה קצת ארוכה לי — אפשר קצרה יותר, או לכתוב?"


class EnrollmentCopy(BaseModel):
    """Per-language copy for conversational self-enrollment (agent/enrollment.py).

    ``{name}`` is filled with the caregiver's self-declared name and ``{max}``
    with the configured ``max_members``. Defaulted so a voice.toml without an
    ``[enrollment]`` block still loads.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    ask_name: str = "Hi! I don't know you yet 👋 — what should I call you? (Mom, Dad, or a name)"
    joined: str = "👋 {name} joined the log — welcome!"
    updated: str = "Got it — I'll call you {name} from now on."
    family_full: str = (
        "This log already has {max} caregivers — that's the limit. Ask one of them to free a spot."
    )
    closed: str = "Sign-ups are closed here right now. Ask an existing caregiver to add you."
    cancelled: str = "No problem — say hi again whenever you're ready."
    iam_usage: str = "Tell me what to call you, e.g. /iam Dad"
    locked: str = "🔒 Sign-ups are now closed — only current caregivers can log."
    unlocked: str = "🔓 Sign-ups are open again — new caregivers can say hi to join."
    members_header: str = "Caregivers on this log:"
    members_empty: str = "No caregivers enrolled yet — say hi to join."


class EnrollmentByLang(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    en: EnrollmentCopy = Field(default_factory=EnrollmentCopy)
    he: EnrollmentCopy = Field(
        default_factory=lambda: EnrollmentCopy(
            ask_name="היי! אני עוד לא מכירה אותך 👋 — איך לקרוא לך? (אמא, אבא, או שם)",
            joined="👋 {name} הצטרף/ה ליומן — ברוכים הבאים!",
            updated="קיבלתי — אקרא לך {name} מעכשיו.",
            family_full=("ביומן הזה כבר יש {max} מטפלים — זו המכסה. בקשו מאחד מהם לפנות מקום."),
            closed="ההרשמה כאן סגורה כרגע. בקשו ממטפל/ת קיים/ת להוסיף אתכם.",
            cancelled="אין בעיה — תגידו שלום מתי שתרצו.",
            iam_usage="כתבו לי איך לקרוא לכם, למשל /iam אבא",
            locked="🔒 ההרשמה נסגרה — רק המטפלים הנוכחיים יכולים לתעד.",
            unlocked="🔓 ההרשמה נפתחה מחדש — מטפלים חדשים יכולים לומר שלום ולהצטרף.",
            members_header="המטפלים ביומן הזה:",
            members_empty="אין עדיין מטפלים רשומים — תגידו שלום כדי להצטרף.",
        )
    )


class VoiceConfig(BaseModel):
    """Persona, never-do rules, few-shot exchanges, and confirmation seeds."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    turn_reminder: str
    error_reply: str
    prompt_cache: bool = True
    persona: str
    never_do: list[str]
    time_calibration: str
    emoji: EmojiPolicy
    examples: list[VoiceExample]
    system_template: str
    confirmation_templates: ConfirmationTemplates
    profile_confirmation_templates: ProfileConfirmationTemplates
    setup: SetupCopyByLang
    profile_view: ProfileViewByLang
    checkup: CheckupByLang = Field(default_factory=CheckupByLang)
    voice_input: VoiceInputCopy = Field(default_factory=VoiceInputCopy)
    enrollment: EnrollmentByLang = Field(default_factory=EnrollmentByLang)

    @field_validator("version")
    @classmethod
    def _supported_version(cls, value: str) -> str:
        if value not in _SUPPORTED_VOICE_VERSIONS:
            raise ValueError(
                f"voice.toml version {value!r} unsupported; "
                f"expected one of {sorted(_SUPPORTED_VOICE_VERSIONS)}."
            )
        return value

    @field_validator("never_do")
    @classmethod
    def _never_do_size(cls, value: list[str]) -> list[str]:
        if not 1 <= len(value) <= 7:
            raise ValueError("never_do must list between 1 and 7 items.")
        return value

    @field_validator("examples")
    @classmethod
    def _examples_per_language(cls, value: list[VoiceExample]) -> list[VoiceExample]:
        en = sum(1 for ex in value if ex.lang == "en")
        he = sum(1 for ex in value if ex.lang == "he")
        if en < 10 or he < 10:
            raise ValueError(f"examples must include ≥10 EN and ≥10 HE; got en={en} he={he}.")
        return value


class ProactiveSlot(BaseModel):
    """One daily proactive slot — schedule + bilingual copy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=32)
    hour: int = Field(ge=0, le=23)
    minute: int = Field(ge=0, le=59)
    copy_en: str = Field(min_length=1)
    copy_he: str = Field(min_length=1)


class ProactiveConfig(BaseModel):
    """Proactive check-in scheduler settings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    silence_hours: float = Field(ge=0, le=72)
    dedup_hours: float = Field(ge=0, le=48)
    slots: list[ProactiveSlot] = Field(default_factory=list)

    @field_validator("slots")
    @classmethod
    def _unique_slot_names(cls, value: list[ProactiveSlot]) -> list[ProactiveSlot]:
        names = [s.name for s in value]
        if len(names) != len(set(names)):
            raise ValueError("proactive.slots names must be unique.")
        return value


class TranscriptionConfig(BaseModel):
    """Voice-note speech-to-text settings (local Whisper via faster-whisper).

    Per-language models: a multilingual model for English and a Hebrew-finetuned
    model (ivrit-ai, CTranslate2). Off until the operator installs the optional
    ``voice`` dependency group and flips ``enabled``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    # "faster_whisper" (CTranslate2; needs onnxruntime) or "whisper_cpp" (shells
    # out to whisper-cli; no onnxruntime — works where faster-whisper can't, e.g.
    # Intel macOS on Python 3.13).
    engine: Literal["faster_whisper", "whisper_cpp"] = "faster_whisper"
    language: Literal["auto", "en", "he"] = "auto"
    # faster_whisper models (HF id or local path):
    model_en: str = "small"
    model_he: str = "ivrit-ai/whisper-large-v3-turbo-ct2"
    device: str = "cpu"
    compute_type: str = "int8"
    # whisper_cpp settings: the whisper-cli binary and a single GGML model path
    # (e.g. the ivrit-ai GGML model, which is multilingual + Hebrew-tuned).
    whispercpp_bin: str = "whisper-cli"
    whispercpp_model: str = ""
    max_duration_seconds: int = Field(default=120, gt=0, le=3600)
    max_file_bytes: int = Field(default=10_000_000, gt=0)


class FamilyConfig(BaseModel):
    """Self-enrollment policy for the caregivers DB (see agent/identity.py).

    Mechanism in code, policy here: ``auto_enroll`` is the master switch for
    conversational self-enrollment, ``max_members`` bounds the roster, and the
    stash holding an unknown sender's first message expires after
    ``stash_ttl_minutes``. With ``auto_enroll = false`` the bot reverts to a
    strict allowlist (only seeded/enrolled caregivers accepted) — the
    pre-enrollment behaviour.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    auto_enroll: bool = True
    max_members: int = Field(default=8, gt=0, le=64)
    family_name: str | None = None
    stash_ttl_minutes: int = Field(default=60, gt=0, le=1440)
    # Multi-family (Phase 1) provisioning bounds. ``max_families`` is the hard
    # GLOBAL cap — the budget lever (§0/§13): once this many families exist, an
    # unknown group is refused. ``enroll_rate_per_hour`` is the per-group rate
    # limit on enrol/provision attempts (denial-of-wallet backstop). Both are
    # config-driven, never hard-coded constants.
    max_families: int = Field(default=25, gt=0, le=100_000)
    enroll_rate_per_hour: int = Field(default=20, gt=0, le=100_000)


class RuntimeConfig(BaseModel):
    """Pipeline/orchestration knobs that do not affect the bot's voice."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reply_max_tokens: int = Field(gt=0, le=4096)
    max_tool_iterations: int = Field(gt=0, le=10)
    working_memory_char_budget: int = Field(gt=0)
    dedupe_window_seconds: int = Field(ge=0, le=86_400)
    future_ts_slack_seconds: int = Field(ge=0, le=86_400)
    baby_log_subdir: str = Field(min_length=1)
    proactive: ProactiveConfig = Field(
        default_factory=lambda: ProactiveConfig(silence_hours=12, dedup_hours=18)
    )
    transcription: TranscriptionConfig = Field(default_factory=TranscriptionConfig)
    family: FamilyConfig = Field(default_factory=FamilyConfig)


class ValidationConfig(BaseModel):
    """Policy bounds enforced on LLM tool-call arguments."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    amount_ml_max: float = Field(gt=0)
    weight_g_event_max: float = Field(gt=0)
    weight_g_profile_min: float = Field(gt=0)
    weight_g_profile_max: float = Field(gt=0)
    height_cm_min: float = Field(gt=0)
    height_cm_max: float = Field(gt=0)
    name_max_length: int = Field(gt=0, le=512)
    min_baby_dob: date_cls

    @model_validator(mode="after")
    def _ranges_well_formed(self) -> ValidationConfig:
        if self.weight_g_profile_min >= self.weight_g_profile_max:
            raise ValueError("weight_g_profile_min must be < weight_g_profile_max.")
        if self.height_cm_min >= self.height_cm_max:
            raise ValueError("height_cm_min must be < height_cm_max.")
        return self


# ---- Insights config (wake windows, hydration, predictions, nudges) ------
#
# Policy surface for the deterministic insights engine (agent/insights.py).
# Mechanism lives in code; thresholds/tables/copy live here and in
# config/insights.toml so they are product-tunable without a code change.

_HHMM_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

NudgeMetric = Literal[
    "hours_since_wet_diaper",
    "hours_since_feed",
]


def _check_hhmm(value: str) -> str:
    if not _HHMM_TIME_RE.match(value):
        raise ValueError(f"time {value!r} must be HH:MM (00:00-23:59).")
    return value


class WakeWindowBucket(BaseModel):
    """One age bucket: babies with age_weeks <= max_weeks fall in here."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_weeks: int = Field(gt=0)
    low_min: int = Field(gt=0)
    high_min: int = Field(gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> WakeWindowBucket:
        if self.low_min > self.high_min:
            raise ValueError("wake-window low_min must be <= high_min.")
        return self


class WakeWindowConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    buckets: list[WakeWindowBucket] = Field(min_length=1)

    @field_validator("buckets")
    @classmethod
    def _ascending(cls, value: list[WakeWindowBucket]) -> list[WakeWindowBucket]:
        weeks = [b.max_weeks for b in value]
        if weeks != sorted(weeks):
            raise ValueError("wake_windows.buckets must be ordered by ascending max_weeks.")
        return value


class PredictionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    feed_interval_lookback: int = Field(gt=0, le=50)
    # Feed gaps shorter than this (cluster feeding, double-logged corrections)
    # are excluded from the interval average so a burst doesn't drag the
    # estimate to "now" or earlier.
    min_interval_minutes: int = Field(default=20, ge=0)


class HydrationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    target_wet_per_day: int = Field(gt=0)
    low_wet_floor: int = Field(ge=0)
    # The low-hydration flag only fires once at least this many diapers (of
    # any kind) have been logged in the 24h window. Below it we report
    # "insufficient data" instead of a false "low" alarm caused by a logging
    # gap — never alarm a parent because nobody opened the app.
    low_signal_min_diapers: int = Field(default=1, ge=0)


class InsightsDisclaimer(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    verify_en: str = Field(min_length=1)
    verify_he: str = Field(min_length=1)
    low_hydration_en: str = Field(min_length=1)
    low_hydration_he: str = Field(min_length=1)


class NudgeRule(BaseModel):
    """One factual, threshold-based reminder. Off until opted in."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=32)
    enabled: bool = False
    metric: NudgeMetric
    threshold_hours: float = Field(ge=0, le=72)
    copy_en: str = Field(min_length=1)
    copy_he: str = Field(min_length=1)


class NudgeConfig(BaseModel):
    """Master switch + global guardrails for data-driven nudges."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    quiet_start: str = "22:00"
    quiet_end: str = "07:00"
    max_per_day: int = Field(default=4, ge=0, le=48)
    min_gap_minutes: int = Field(default=90, ge=0, le=1440)
    # How often the background job wakes to evaluate the rules.
    check_interval_minutes: int = Field(default=30, ge=5, le=180)
    rules: list[NudgeRule] = Field(default_factory=list)

    @field_validator("quiet_start", "quiet_end")
    @classmethod
    def _valid_hhmm(cls, value: str) -> str:
        return _check_hhmm(value)

    @field_validator("rules")
    @classmethod
    def _unique_rule_names(cls, value: list[NudgeRule]) -> list[NudgeRule]:
        names = [r.name for r in value]
        if len(names) != len(set(names)):
            raise ValueError("nudges.rules names must be unique.")
        return value

    @property
    def active_rules(self) -> list[NudgeRule]:
        """Rules that would actually fire (master switch + per-rule flag)."""
        if not self.enabled:
            return []
        return [r for r in self.rules if r.enabled]


class InsightsConfig(BaseModel):
    """Deterministic-insights policy: wake windows, hydration, nudges, copy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = Field(min_length=1)
    wake_windows: WakeWindowConfig
    predictions: PredictionConfig
    hydration: HydrationConfig
    disclaimer: InsightsDisclaimer
    nudges: NudgeConfig = Field(default_factory=NudgeConfig)


def _config_dir() -> Path:
    override = os.environ.get(CONFIG_DIR_ENV)
    return Path(override) if override else _DEFAULT_CONFIG_DIR


def _read_toml(name: str) -> dict[str, Any]:
    path = _config_dir() / name
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"config file missing: {path}. Set {CONFIG_DIR_ENV} to point at a "
            f"directory containing voice.toml, runtime.toml, and validation.toml."
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"malformed TOML in {path}: {exc}") from exc


def load_voice() -> VoiceConfig:
    return VoiceConfig.model_validate(_read_toml("voice.toml"))


def load_runtime() -> RuntimeConfig:
    return RuntimeConfig.model_validate(_read_toml("runtime.toml"))


def load_validation() -> ValidationConfig:
    return ValidationConfig.model_validate(_read_toml("validation.toml"))


def load_insights() -> InsightsConfig:
    return InsightsConfig.model_validate(_read_toml("insights.toml"))
