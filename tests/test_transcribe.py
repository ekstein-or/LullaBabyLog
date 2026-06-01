"""Tests for the speech-to-text layer.

The real faster-whisper engine is never imported here; routing is exercised
with a fake model factory, and the missing-dependency path is verified against
the real (absent) optional dependency.
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from pathlib import Path

import pytest

from agent.config import TranscriptionConfig
from agent.transcribe import (
    CommandRunner,
    LocalWhisperTranscriber,
    ModelFactory,
    StubTranscriber,
    TranscriptionError,
    WhisperCppTranscriber,
    build_transcriber,
)


@dataclass
class _Seg:
    text: str


@dataclass
class _Info:
    language: str


class _FakeModel:
    """Records the language it was asked for and returns canned text."""

    def __init__(self, text: str, detected: str) -> None:
        self._text = text
        self._detected = detected
        self.calls: list[str | None] = []

    def transcribe(self, path: str, language: str | None = None) -> tuple[list[_Seg], _Info]:
        self.calls.append(language)
        return [_Seg(text=self._text)], _Info(language=self._detected)


def _factory(mapping: dict[str, _FakeModel]) -> ModelFactory:
    def factory(model_id: str, device: str, compute_type: str) -> _FakeModel:
        return mapping[model_id]

    return factory


def _cfg(**over: object) -> TranscriptionConfig:
    base: dict[str, object] = {"enabled": True, "model_en": "en-model", "model_he": "he-model"}
    base.update(over)
    return TranscriptionConfig.model_validate(base)


def _mk(language: str, en: _FakeModel, he: _FakeModel) -> LocalWhisperTranscriber:
    factory = _factory({"en-model": en, "he-model": he})
    return LocalWhisperTranscriber(_cfg(language=language), model_factory=factory)


# ---- build_transcriber ---------------------------------------------------


def test_build_transcriber_disabled_returns_none() -> None:
    assert build_transcriber(TranscriptionConfig(enabled=False)) is None


def test_build_transcriber_enabled_returns_local() -> None:
    built = build_transcriber(TranscriptionConfig(enabled=True))
    assert isinstance(built, LocalWhisperTranscriber)


async def test_stub_transcriber() -> None:
    assert await StubTranscriber("fed 120ml").transcribe(Path("x.ogg")) == "fed 120ml"


# ---- routing -------------------------------------------------------------


async def test_language_he_uses_hebrew_model() -> None:
    en = _FakeModel("english", "en")
    he = _FakeModel("עברית", "he")
    out = await _mk("he", en, he).transcribe(Path("v.ogg"))
    assert out == "עברית"
    assert en.calls == []  # English model never touched
    assert he.calls == ["he"]


async def test_language_en_uses_english_model() -> None:
    en = _FakeModel("english", "en")
    he = _FakeModel("עברית", "he")
    assert await _mk("en", en, he).transcribe(Path("v.ogg")) == "english"
    assert he.calls == []


async def test_auto_detects_english_single_pass() -> None:
    en = _FakeModel("english text", "en")
    he = _FakeModel("עברית", "he")
    assert await _mk("auto", en, he).transcribe(Path("v.ogg")) == "english text"
    assert en.calls == [None]  # detection pass
    assert he.calls == []  # not Hebrew → no second pass


async def test_auto_routes_hebrew_to_ivrit_model() -> None:
    en = _FakeModel("garbled", "he")  # detects Hebrew
    he = _FakeModel("טקסט בעברית", "he")
    assert await _mk("auto", en, he).transcribe(Path("v.ogg")) == "טקסט בעברית"
    assert en.calls == [None]  # detection
    assert he.calls == ["he"]  # re-run with Hebrew model


async def test_language_hint_overrides_config() -> None:
    en = _FakeModel("english", "en")
    he = _FakeModel("עברית", "he")
    assert await _mk("en", en, he).transcribe(Path("v.ogg"), language_hint="he") == "עברית"


async def test_models_are_cached_across_calls() -> None:
    en = _FakeModel("english", "en")
    made: list[str] = []

    def counting_factory(model_id: str, device: str, compute_type: str) -> _FakeModel:
        made.append(model_id)
        return en

    t = LocalWhisperTranscriber(_cfg(language="en"), model_factory=counting_factory)
    await t.transcribe(Path("a.ogg"))
    await t.transcribe(Path("b.ogg"))
    assert made == ["en-model"]  # built once, reused


# ---- error handling ------------------------------------------------------


async def test_model_error_wrapped_as_transcription_error() -> None:
    def boom_factory(model_id: str, device: str, compute_type: str) -> object:
        raise RuntimeError("cuda exploded")

    t = LocalWhisperTranscriber(_cfg(language="en"), model_factory=boom_factory)
    with pytest.raises(TranscriptionError):
        await t.transcribe(Path("v.ogg"))


async def test_missing_faster_whisper_raises_transcription_error() -> None:
    if importlib.util.find_spec("faster_whisper") is not None:
        pytest.skip("faster-whisper is installed; missing-dependency path not exercised")
    # Real default factory + the (absent) optional dependency.
    t = LocalWhisperTranscriber(_cfg(language="en"))
    with pytest.raises(TranscriptionError, match="faster-whisper"):
        await t.transcribe(Path("v.ogg"))


# ---- whisper.cpp backend -------------------------------------------------


def _wcpp_cfg(**over: object) -> TranscriptionConfig:
    base: dict[str, object] = {
        "enabled": True,
        "engine": "whisper_cpp",
        "whispercpp_bin": "whisper-cli",
        "whispercpp_model": "/models/ivrit.bin",
    }
    base.update(over)
    return TranscriptionConfig.model_validate(base)


def _recording_runner(transcript: str) -> tuple[CommandRunner, list[list[str]]]:
    calls: list[list[str]] = []

    def runner(argv: list[str]) -> str:
        calls.append(argv)
        return transcript if argv[0] != "ffmpeg" else ""

    return runner, calls


def test_build_transcriber_whisper_cpp_engine() -> None:
    built = build_transcriber(_wcpp_cfg())
    assert isinstance(built, WhisperCppTranscriber)


def test_whisper_cpp_requires_model_path() -> None:
    with pytest.raises(TranscriptionError, match="whispercpp_model"):
        WhisperCppTranscriber(_wcpp_cfg(whispercpp_model=""))


async def test_whisper_cpp_converts_then_transcribes() -> None:
    runner, calls = _recording_runner("שלום עולם")
    t = WhisperCppTranscriber(_wcpp_cfg(language="he"), runner=runner)
    out = await t.transcribe(Path("/tmp/note.ogg"))
    assert out == "שלום עולם"
    # First a 16kHz mono ffmpeg conversion, then whisper-cli with the model + lang.
    assert calls[0][0] == "ffmpeg" and "16000" in calls[0]
    cli = calls[1]
    assert cli[0] == "whisper-cli"
    assert "/models/ivrit.bin" in cli
    assert cli[cli.index("-l") + 1] == "he"


async def test_whisper_cpp_auto_language_passes_auto() -> None:
    runner, calls = _recording_runner("hello")
    t = WhisperCppTranscriber(_wcpp_cfg(language="auto"), runner=runner)
    await t.transcribe(Path("/tmp/note.ogg"))
    cli = calls[1]
    assert cli[cli.index("-l") + 1] == "auto"


async def test_whisper_cpp_expands_home_and_env_in_model_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", "/home/test")
    monkeypatch.setenv("MODELS", "/srv/models")
    runner, calls = _recording_runner("ok")
    t = WhisperCppTranscriber(_wcpp_cfg(whispercpp_model="~/m/${MODELS}/ivrit.bin"), runner=runner)
    await t.transcribe(Path("/tmp/note.ogg"))
    cli = calls[1]
    assert cli[cli.index("-m") + 1] == "/home/test/m//srv/models/ivrit.bin"


async def test_whisper_cpp_runner_failure_wrapped() -> None:
    def boom(argv: list[str]) -> str:
        raise TranscriptionError("whisper-cli failed (rc=1)")

    t = WhisperCppTranscriber(_wcpp_cfg(), runner=boom)
    with pytest.raises(TranscriptionError):
        await t.transcribe(Path("/tmp/note.ogg"))
