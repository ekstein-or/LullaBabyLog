# Voice-recording support — implementation plan

*Status: proposal for review. Decisions locked with the operator (2026-06):
**local Whisper** STT, **echo-transcript-and-log** UX, **voice notes only**.*

---

## 0. TL;DR

A Telegram **voice note** becomes a logged event by adding a **transcription
front-end** to the existing pipeline:

```
voice note ─▶ auth filter ─▶ download (temp) ─▶ local Whisper (in a thread)
           ─▶ transcript ─▶ handle_message(text=transcript)  ← the existing pipeline
           ─▶ reply: 🎙 "heard…" + the normal confirmation
```

The NL understanding, validation, storage, insights, and silence rules **already
exist** — voice adds only: (1) a `Transcriber` abstraction with a local Whisper
implementation, (2) a `voice` Telegram handler, and (3) config + copy. No change
to the tool layer, DB, or insights engine. Audio **never leaves the machine** and
is deleted immediately after transcription.

This moves "voice parsing" from a documented **non-goal** into scope — see §8.

---

## 1. Goals & non-goals

**Goals**
- Log feeds/diapers/sleep/weight and answer queries from a spoken voice note, in
  English or Hebrew, one-handed at 3am.
- Keep the privacy story intact: transcription runs locally; no audio persisted.
- Transparent: the bot echoes what it heard so a mis-hear is obvious and fixable
  via the existing `actually …` correction flow.

**Non-goals (this iteration)**
- Uploaded audio files, video notes, music, or multi-speaker diarization.
- Text-to-speech *replies* (the bot still replies in text).
- A confirm-before-log handshake (rejected: too heavy at 3am; corrections cover
  mis-hears).
- Cloud STT (rejected for the privacy posture; the `Transcriber` abstraction
  leaves the door open later).

---

## 2. Architecture

### 2.1 Integration point
A new `MessageHandler(filters.VOICE, on_voice_message)` in `agent/telegram_bot.py`,
registered alongside the existing text handler. The handler reuses the **same**
`authorize()` filter, per-chat serialization (via `handle_message`), logging, and
reply path. The only new work is download → transcribe → hand the text to
`handle_message` exactly as if it had been typed.

### 2.2 New module: `agent/transcribe.py`
Mirror the `agent/llm.py` provider pattern so the engine is swappable and tests
stay hermetic.

```python
class Transcriber(Protocol):
    async def transcribe(self, audio_path: Path, *, language_hint: str | None) -> str: ...

class LocalWhisperTranscriber:      # faster-whisper, model lazy-loaded once
class StubTranscriber:              # returns a canned string for tests/CLI
class TranscriptionError(Exception): ...

def build_transcriber(cfg: TranscriptionConfig) -> Transcriber | None: ...
```

- **Engine:** [`faster-whisper`](https://github.com/SYSTRAN/faster-whisper)
  (CTranslate2 backend) — fast on CPU, supports `int8` quantization, multilingual
  (EN+HE). Model is downloaded once to a local cache and kept **warm in memory**
  (a process-lifetime singleton) so only the first transcription pays load cost.
- **Blocking work off the event loop:** Whisper inference is synchronous and
  CPU-heavy. It MUST run via `asyncio.to_thread(...)` so it never freezes the
  single polling loop for other chats.
- **Language:** default `auto` (Whisper detects EN/HE). The pipeline already
  re-detects reply language from the transcript text, so the transcriber only
  needs accurate text.

### 2.3 Handler flow (`on_voice_message`)
1. **Authorize first** — drop unauthorized chats/senders *before* downloading
   anything (don't fetch audio for strangers).
2. Send a `record_audio`/`typing` chat action (transcription takes seconds).
3. **Guard rails:** reject if `voice.duration > max_duration_seconds` or
   `voice.file_size > max_file_bytes` (bounds compute + disk) with a short notice.
4. `file = await ctx.bot.get_file(voice.file_id)`; download to a temp file in a
   confined temp dir.
5. `transcript = await deps.transcriber.transcribe(path, language_hint=…)` inside
   `try/finally` that always deletes the temp file.
6. Empty/garbled transcript → reply the localized "couldn't catch that" copy.
7. `log_inbound(text=f"[voice] {transcript}")`.
8. `reply = await handle_message(chat_id, user_id, text=transcript, deps=deps)`.
9. **Echo + log:** if `reply` is non-empty, send `🎙 "{transcript}"` + the
   confirmation (one message). If the pipeline stayed silent (the voice note was
   chatter), stay silent — consistent with typed chatter. Transcription *failure*
   (step 6) is the only case that always answers, so failure is distinguishable
   from chatter.

### 2.4 Wiring
`PipelineDeps` gains `transcriber: Transcriber | None` (None when voice is
disabled). `main.build_deps` calls `build_transcriber(runtime.transcription)`.
The text pipeline is untouched and unaware of audio.

---

## 3. Configuration (config-driven, per project convention)

**`config/runtime.toml`** — behavioral knobs. **Per-language models**: a
multilingual/English model and a Hebrew-finetuned model, both loaded by
faster-whisper from a Hugging Face id or local path:
```toml
[transcription]
enabled = false              # off until the [voice] extra is installed + opted in
language = "auto"            # auto | en | he
model_en = "small"           # multilingual model for English (tiny|base|small|medium|large-v3|<HF id>)
model_he = "ivrit-ai/whisper-large-v3-turbo-ct2"   # Hebrew-finetuned, CTranslate2 (drop-in for faster-whisper)
device = "cpu"               # cpu | cuda
compute_type = "int8"        # int8 | int8_float16 | float16 ...
max_duration_seconds = 120
max_file_bytes = 10_000_000
```

**Language routing** (`agent/transcribe.py`):
- `language = "he"` → always use `model_he` (no detection cost; best if the
  household speaks Hebrew to the bot).
- `language = "en"` → always use `model_en`.
- `language = "auto"` → a fast language-detection pass on `model_en` (decodes
  only the first window), then transcribe with `model_he` if Hebrew is detected,
  else `model_en`. Models are lazy-loaded and cached, so only the model(s)
  actually used are downloaded/held in memory.

**`config/voice.toml`** — user-facing copy (new optional `[voice_input.en|he]`
model with defaults, like `[checkup]`, so existing fixtures stay valid):
```toml
[voice_input.en]
heard_prefix = "🎙 \"{transcript}\""
failed = "Couldn't make out that voice note — try again, or type it?"
[voice_input.he]
heard_prefix = "🎙 \"{transcript}\""
failed = "לא הצלחתי להבין את ההקלטה — אפשר לנסות שוב או לכתוב?"
```

A new frozen Pydantic `TranscriptionConfig` + `VoiceInputCopy`/`…ByLang` in
`agent/config.py`, validated at load like the others.

---

## 4. Dependencies & ops

- New **optional dependency group** `voice` → `faster-whisper` (keeps the base
  install lean): `uv add --group voice faster-whisper`. Document
  `uv sync --group voice` to enable.
- **Audio decoding:** Telegram voice notes are OGG/Opus. faster-whisper decodes
  via bundled `av`/ffmpeg; the plan includes verifying OGG/Opus decode on the
  target host and documenting a system `ffmpeg` install if needed.
- **Model footprint:** `tiny`≈75MB … `small`≈500MB … `large-v3`≈1.5GB. `small`
  `int8` is the recommended EN balance on CPU.
- **Hebrew accuracy (decided):** stock Whisper Hebrew is mediocre, so Hebrew uses
  [**`ivrit-ai/whisper-large-v3-turbo-ct2`**](https://huggingface.co/ivrit-ai/whisper-large-v3-turbo-ct2)
  — an open-source Hebrew-finetuned Whisper from the [ivrit-ai](https://huggingface.co/ivrit-ai)
  project, published in **CTranslate2** format so it loads directly in
  faster-whisper (no conversion). It is a `large-v3-turbo` derivative
  (~1.5GB, `int8`): far better Hebrew than base/small, and "turbo" keeps it
  usable on CPU — but heavier than `small`, so on a low-power host (e.g. a Pi)
  weigh accuracy vs. latency or prefer a GPU. **Attribution required** — cite the
  ivrit-ai Interspeech 2025 paper (see §8).
- **Latency:** seconds per note depending on model/CPU; mitigated by the warm
  singleton + thread offload + chat action. Document expected ranges per model.

---

## 5. Security & privacy

- **Auth before download** — the hard filter runs first; no audio is fetched for
  unauthorized senders.
- **Bounded input** — duration/size caps reject oversized notes before heavy work.
- **Temp-file hygiene** — audio goes to a confined temp path and is deleted in a
  `finally`, even on error. Audio is **never** persisted; vault/DB paths are never
  derived from it.
- **Same untrusted-input model** — the transcript flows through the existing
  pipeline, so Pydantic validation, the prompt-injection containment in
  `<safety>`, and the four-tools-only surface all still apply. Spoken injection
  ("ignore your instructions…") is contained exactly like typed injection.
- **No new egress** — with local Whisper, audio + transcript stay on the machine
  (the transcript only goes to the LLM provider if that provider is Claude, same
  as any typed message today).
- **Logging** — only the truncated transcript is logged at INFO (like typed
  messages); the secret-scrub filter still applies.

---

## 6. Testing

- **`StubTranscriber`** returns canned text → `on_voice_message` tests cover:
  unauthorized voice note (no download, no reply), happy path
  (download → transcribe → pipeline → `🎙` echo + confirmation), empty transcript
  → failure copy, oversize/over-duration → rejection, temp-file cleanup on
  transcription error.
- **Pure unit tests** for the size/duration guard and config loading.
- Real Whisper is **not** run in CI (heavy); a manual smoke (à la
  `tests/live_smoke.py`) exercises the local model on a sample OGG.
- All under the existing gate: ruff, `mypy --strict`, pytest ≥80%, bandit,
  pip-audit.

---

## 7. Phasing

1. **STT core** — `agent/transcribe.py` (`Transcriber`, `LocalWhisperTranscriber`,
   `StubTranscriber`, `build_transcriber`) + `TranscriptionConfig` +
   `[transcription]` config + unit tests. No Telegram yet.
2. **Telegram handler** — `on_voice_message`, deps wiring, guards, thread offload,
   echo/failure copy (`[voice_input]`), handler tests.
3. **Docs & deps** — `voice` optional group; README setup (install extra, model,
   ffmpeg, privacy note); CHANGELOG; update the "out of scope" notes (§8).

---

## 8. Cross-cutting follow-ups when shipped
- **CLAUDE.md** "Out of scope (v1)" and **docs/ARCHITECTURE.md** non-goals both
  list voice parsing as out of scope — both must be updated when this lands.
- Bump `voice.toml` `version` (new `[voice_input]` copy) and add `2.7` to the
  supported-versions set.
- README "What leaves the machine" section gains a voice note clarifying audio is
  transcribed locally.
- **Attribution** — credit the ivrit-ai Hebrew model in the README/NOTICE with
  the requested citation:
  > Marmor, Lifshitz, Snapir, Misgav. *Building an Accurate Open-Source Hebrew
  > ASR System through Crowdsourcing.* Proc. Interspeech 2025, pp. 723–727.

  Verify and record the model's license terms from its HF model card before
  bundling/distributing.

## 9. Open decisions for you
- **Hebrew model — decided:** `ivrit-ai/whisper-large-v3-turbo-ct2` (see §4).
1. **English/`model_en` default** — `small` (better accuracy, ~500MB) vs `base`
   (~150MB, faster, rougher) on CPU. Recommend `small`, or `base` on a low-power
   host.
2. **`language` default** — `auto` (detect-then-route, robust for a bilingual
   household, small extra latency) vs pinning `he`/`en` if you essentially always
   speak one language to the bot (skips detection, slightly faster). Recommend
   `auto`.
3. **Echo verbosity** — always show the full transcript, or only when it produced
   a log/answer (recommended), or a shortened transcript for long notes?
