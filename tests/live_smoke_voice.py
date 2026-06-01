"""Manual voice-transcription smoke — NOT collected by pytest (no test_ prefix).

Transcribes one audio file through the real engine so you can sanity-check
accuracy on your own hardware/model. Two engines:

  whisper_cpp (default; no onnxruntime — works on Intel macOS / Py3.13):
    brew install whisper-cpp ffmpeg
    # download the ivrit-ai GGML model (ggml-model.bin) from
    # https://huggingface.co/ivrit-ai/whisper-large-v3-turbo-ggml
    LULLABOT_VOICE_MODEL=~/.cache/lullabot-whisper/ivrit-large-v3-turbo.bin \
      uv run python tests/live_smoke_voice.py /path/to/note.ogg

  faster_whisper (needs the `voice` dep group):
    uv sync --group voice
    LULLABOT_VOICE_ENGINE=faster_whisper \
      LULLABOT_VOICE_MODEL=ivrit-ai/whisper-large-v3-turbo-ct2 \
      uv run python tests/live_smoke_voice.py /path/to/note.ogg

Generate a quick Hebrew sample on macOS:
    say -v Carmit "האכלתי אותה 120 מיליליטר בשלוש" -o /tmp/he.aiff
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from agent.config import TranscriptionConfig
from agent.transcribe import build_transcriber


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: live_smoke_voice.py <audio-file>", file=sys.stderr)
        return 2
    audio = Path(sys.argv[1])
    engine = os.environ.get("LULLABOT_VOICE_ENGINE", "whisper_cpp")
    model = os.path.expanduser(os.environ.get("LULLABOT_VOICE_MODEL", ""))
    language = os.environ.get("LULLABOT_VOICE_LANG", "he")
    fields: dict[str, object] = {"enabled": True, "engine": engine, "language": language}
    if engine == "whisper_cpp":
        fields["whispercpp_model"] = model
    else:
        fields["model_he"] = model or "ivrit-ai/whisper-large-v3-turbo-ct2"
    transcriber = build_transcriber(TranscriptionConfig.model_validate(fields))
    assert transcriber is not None
    transcript = asyncio.run(transcriber.transcribe(audio))
    print(transcript)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
