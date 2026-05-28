"""Configuration loading and validation.

All env vars enter the application here. Secrets are wrapped in ``SecretStr``;
unknown vars are rejected (``extra="forbid"``) so typos in ``.env`` fail loudly.
Validation runs once at startup and surfaces clear messages instead of silent
fallback to defaults.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator, model_validator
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
    OLLAMA_MODEL: str = "qwen2.5"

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
