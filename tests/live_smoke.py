"""Live-model regression harness — runs on demand against the real Claude API.

Not invoked by pytest. Operator runs:

    ANTHROPIC_API_KEY=... uv run python tests/live_smoke.py

Loads the few-shot exchanges from config/voice.toml, sends each user
turn to the configured Claude model at temperature=0, and prints a
unified diff against the canonical assistant reply. Exit code 0 means
all transcripts matched; non-zero means at least one diverged.
"""

from __future__ import annotations

import asyncio
import difflib
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import SecretStr

from agent.config import VoiceExample, load_runtime, load_voice
from agent.llm import AnthropicProvider
from agent.prompts import PromptContext, build_system_prompt
from agent.tools import TOOL_SCHEMAS

TZ = ZoneInfo("Asia/Jerusalem")
NOW = datetime(2026, 5, 28, 14, 0, tzinfo=TZ)
MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001")


async def _run_one(provider: AnthropicProvider, prompt: tuple[str, str], ex: VoiceExample) -> str:
    runtime = load_runtime()
    response = await provider.complete(
        system=prompt,
        messages=[{"role": "user", "content": ex.user}],
        tools=TOOL_SCHEMAS,
        max_tokens=runtime.reply_max_tokens,
    )
    return response.text.strip()


async def _main() -> int:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        print("ANTHROPIC_API_KEY is required", file=sys.stderr)
        return 2
    provider = AnthropicProvider(api_key=SecretStr(key), model=MODEL, prompt_cache=True)
    voice = load_voice()
    ctx = PromptContext(now_local=NOW, tz="Asia/Jerusalem", sender_name="Dad", baby="baby")
    prompt = build_system_prompt(ctx, voice)
    bad = 0
    for ex in voice.examples:
        if not ex.assistant:
            continue
        actual = await _run_one(provider, prompt, ex)
        if actual == ex.assistant:
            print(f"OK  [{ex.lang}] {ex.context}")
            continue
        bad += 1
        print(f"DIFF [{ex.lang}] {ex.context}")
        for line in difflib.unified_diff(
            ex.assistant.splitlines(),
            actual.splitlines(),
            lineterm="",
            fromfile="expected",
            tofile="actual",
        ):
            print(line)
    return 0 if bad == 0 else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(asyncio.run(_main()))
