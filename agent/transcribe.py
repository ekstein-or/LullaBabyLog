"""Speech-to-text for voice notes.

Mirrors the ``agent.llm`` provider pattern: the Telegram layer depends only on
``Transcriber.transcribe(...)``. The real engine is local Whisper via
``faster-whisper`` (CTranslate2); a ``StubTranscriber`` keeps tests hermetic.

``faster-whisper`` is an OPTIONAL dependency (the ``voice`` group). It is loaded
lazily through an injectable model factory so (a) importing this module never
requires the package, (b) static analysis never tries to resolve it, and (c)
tests can inject a fake model without the heavy install.

Per-language models: a multilingual model for English and a Hebrew-finetuned
``ivrit-ai`` model. Inference is synchronous and CPU-heavy, so it runs in a
worker thread and never blocks the polling loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import logging
import os
import subprocess  # nosec B404  # shelling to whisper-cli/ffmpeg with operator-config argv
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from agent.config import TranscriptionConfig

logger = logging.getLogger(__name__)

# (model_id, device, compute_type) -> a model exposing
# ``transcribe(path, language=...) -> (segments, info)`` like faster-whisper.
ModelFactory = Callable[[str, str, str], Any]


class TranscriptionError(Exception):
    """Raised when transcription cannot be performed (missing dep, decode error)."""


class Transcriber(Protocol):
    async def transcribe(self, audio_path: Path, *, language_hint: str | None = None) -> str: ...


class StubTranscriber:
    """Deterministic transcriber for tests and the CLI harness."""

    def __init__(self, text: str = "") -> None:
        self._text = text

    async def transcribe(self, audio_path: Path, *, language_hint: str | None = None) -> str:
        return self._text


def _default_model_factory(model_id: str, device: str, compute_type: str) -> Any:
    try:
        faster_whisper = importlib.import_module("faster_whisper")
    except ImportError as exc:  # optional dependency not installed
        raise TranscriptionError(
            "faster-whisper is not installed; run `uv sync --group voice` to enable "
            "voice transcription."
        ) from exc
    return faster_whisper.WhisperModel(model_id, device=device, compute_type=compute_type)


class LocalWhisperTranscriber:
    """Local Whisper transcription with per-language model routing."""

    def __init__(
        self, cfg: TranscriptionConfig, *, model_factory: ModelFactory = _default_model_factory
    ) -> None:
        self._cfg = cfg
        self._factory = model_factory
        self._models: dict[str, Any] = {}

    def _model(self, model_id: str) -> Any:
        if model_id not in self._models:
            self._models[model_id] = self._factory(
                model_id, self._cfg.device, self._cfg.compute_type
            )
        return self._models[model_id]

    def _run(self, model_id: str, audio_path: Path, language: str | None) -> tuple[str, str | None]:
        segments, info = self._model(model_id).transcribe(str(audio_path), language=language)
        text = "".join(getattr(seg, "text", "") for seg in segments).strip()
        detected = getattr(info, "language", None)
        return text, detected

    def _transcribe_sync(self, audio_path: Path, mode: str) -> str:
        if mode == "he":
            return self._run(self._cfg.model_he, audio_path, "he")[0]
        if mode == "en":
            return self._run(self._cfg.model_en, audio_path, "en")[0]
        # auto: detect with the English/multilingual model, re-run for Hebrew.
        text_en, detected = self._run(self._cfg.model_en, audio_path, None)
        if detected == "he":
            return self._run(self._cfg.model_he, audio_path, "he")[0]
        return text_en

    async def transcribe(self, audio_path: Path, *, language_hint: str | None = None) -> str:
        mode = language_hint or self._cfg.language
        try:
            return await asyncio.to_thread(self._transcribe_sync, audio_path, mode)
        except TranscriptionError:
            raise
        except Exception as exc:  # decode/model failure — wrap, never leak internals
            logger.exception("transcription failed")
            raise TranscriptionError(f"transcription failed: {exc.__class__.__name__}") from exc


# --- whisper.cpp backend (no onnxruntime) ---------------------------------

# Runs an argv and returns stdout; raises TranscriptionError on failure.
CommandRunner = Callable[[list[str]], str]


def _default_command_runner(argv: list[str]) -> str:
    try:
        # argv is built from operator config (binary + model path) + fixed flags
        # + a server-generated temp path — never from message/LLM input.
        proc = subprocess.run(  # noqa: S603  # nosec B603  # argv is config+temp path, not user input
            argv, capture_output=True, text=True, check=True
        )
    except FileNotFoundError as exc:
        raise TranscriptionError(f"command not found: {argv[0]!r}") from exc
    except subprocess.CalledProcessError as exc:
        raise TranscriptionError(f"{argv[0]} failed (rc={exc.returncode})") from exc
    return proc.stdout


class WhisperCppTranscriber:
    """Transcribe by shelling out to ``whisper-cli`` (whisper.cpp).

    No onnxruntime dependency, so it runs where faster-whisper can't (e.g. Intel
    macOS on Python 3.13). Uses a single GGML model (the ivrit-ai GGML model is
    multilingual + Hebrew-tuned). Audio is converted to 16 kHz mono WAV with
    ffmpeg first. The subprocess runner is injectable for testing.
    """

    def __init__(
        self, cfg: TranscriptionConfig, *, runner: CommandRunner = _default_command_runner
    ) -> None:
        if not cfg.whispercpp_model:
            raise TranscriptionError(
                "whispercpp_model path is required for the whisper_cpp engine."
            )
        self._cfg = cfg
        self._run = runner
        # Expand ~ and ${ENV} so the config path stays portable across machines
        # (e.g. "~/.cache/lullabot-whisper/ivrit.bin" or "${MODELS}/ivrit.bin").
        self._model_path = os.path.expanduser(os.path.expandvars(cfg.whispercpp_model))

    def _transcribe_sync(self, audio_path: Path, mode: str) -> str:
        language = "auto" if mode == "auto" else mode
        wav = audio_path.with_name(audio_path.stem + ".16k.wav")
        try:
            self._run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", str(audio_path),
                 "-ar", "16000", "-ac", "1", str(wav)]
            )
            out = self._run(
                [self._cfg.whispercpp_bin, "-m", self._model_path,
                 "-f", str(wav), "-l", language, "-nt", "-np"]
            )
            return out.strip()
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.remove(wav)

    async def transcribe(self, audio_path: Path, *, language_hint: str | None = None) -> str:
        mode = language_hint or self._cfg.language
        try:
            return await asyncio.to_thread(self._transcribe_sync, audio_path, mode)
        except TranscriptionError:
            raise
        except Exception as exc:  # any unexpected failure — wrap, never leak internals
            logger.exception("whisper.cpp transcription failed")
            raise TranscriptionError(f"transcription failed: {exc.__class__.__name__}") from exc


def build_transcriber(cfg: TranscriptionConfig) -> Transcriber | None:
    """A transcriber when voice is enabled, else ``None`` (feature off)."""
    if not cfg.enabled:
        return None
    if cfg.engine == "whisper_cpp":
        return WhisperCppTranscriber(cfg)
    return LocalWhisperTranscriber(cfg)


__all__ = [
    "CommandRunner",
    "LocalWhisperTranscriber",
    "ModelFactory",
    "StubTranscriber",
    "Transcriber",
    "TranscriptionError",
    "WhisperCppTranscriber",
    "build_transcriber",
]
