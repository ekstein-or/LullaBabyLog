"""LLM provider abstraction.

The pipeline only sees ``LLMProvider.complete(...)`` and gets back an
``LLMResponse`` with optional text and a list of ``ToolCall``s. The real
Anthropic and Ollama clients live behind this protocol, and the
``StubLLMProvider`` (in :mod:`agent.stub_llm`) implements the same shape so
the pipeline tests stay hermetic.

The Anthropic provider accepts a system prompt as either a single string
or a ``(prefix, tail)`` tuple. When given a tuple it sends a two-block
system array with ``cache_control`` on the prefix so subsequent turns
within a five-minute window are served from cache. The Ollama path
concatenates the two pieces — it has no native prompt-caching primitive.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Literal, Protocol

import httpx
from anthropic import APIError, AsyncAnthropic
from anthropic.types import ToolUseBlock
from pydantic import BaseModel, SecretStr

logger = logging.getLogger(__name__)

ToolName = Literal["log_event", "query_log", "edit_last", "set_baby_profile"]

_RECOGNIZED_TOOLS: frozenset[str] = frozenset(
    {"log_event", "query_log", "edit_last", "set_baby_profile"}
)

# A system prompt can be either a single string or a (prefix, tail)
# tuple — the tuple form opts into prompt caching on the prefix.
SystemPrompt = str | tuple[str, str]


class LLMError(Exception):
    """Wraps any provider failure. Never carries the API key or full prompt."""


class ToolCall(BaseModel):
    id: str
    name: ToolName
    arguments: dict[str, Any]


class LLMResponse(BaseModel):
    text: str = ""
    tool_calls: list[ToolCall] = []
    stop_reason: str = ""


class LLMProvider(Protocol):
    async def complete(
        self,
        *,
        system: SystemPrompt,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 1024,
    ) -> LLMResponse: ...


class AnthropicProvider:
    def __init__(self, api_key: SecretStr, model: str, *, prompt_cache: bool = True) -> None:
        self._client = AsyncAnthropic(api_key=api_key.get_secret_value())
        self._model = model
        self._prompt_cache = prompt_cache

    async def complete(
        self,
        *,
        system: SystemPrompt,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 1024,
    ) -> LLMResponse:
        system_payload = self._render_system(system)
        try:
            response = await self._client.messages.create(
                model=self._model,
                max_tokens=max_tokens,
                system=system_payload,  # type: ignore[arg-type]
                tools=tools,  # type: ignore[arg-type]
                messages=messages,  # type: ignore[arg-type]
            )
        except APIError as exc:
            status = getattr(exc, "status_code", "?")
            logger.error("anthropic API error: status=%s type=%s", status, exc.__class__.__name__)
            raise LLMError("anthropic API error") from None
        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        for block in response.content:
            if isinstance(block, ToolUseBlock):
                name = block.name
                if name not in _RECOGNIZED_TOOLS:
                    continue
                tool_input = block.input if isinstance(block.input, dict) else {}
                tool_calls.append(
                    ToolCall(
                        id=block.id,
                        name=name,
                        arguments=dict(tool_input),
                    )
                )
            else:
                text = getattr(block, "text", None)
                if isinstance(text, str):
                    text_parts.append(text)
        return LLMResponse(
            text="".join(text_parts),
            tool_calls=tool_calls,
            stop_reason=str(response.stop_reason or ""),
        )

    def _render_system(self, system: SystemPrompt) -> str | list[dict[str, Any]]:
        if isinstance(system, str):
            return system
        prefix, tail = system
        if not self._prompt_cache:
            return f"{prefix}\n\n{tail}"
        # Two-block system with ephemeral cache on the prefix. The tail is
        # small and regenerated every turn; no point caching it.
        return [
            {
                "type": "text",
                "text": prefix,
                "cache_control": {"type": "ephemeral"},
            },
            {"type": "text", "text": tail},
        ]


class OllamaProvider:
    def __init__(self, base_url: str, model: str) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model

    async def complete(
        self,
        *,
        system: SystemPrompt,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int = 1024,
    ) -> LLMResponse:
        flat_system = system if isinstance(system, str) else f"{system[0]}\n\n{system[1]}"
        body = {
            "model": self._model,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": flat_system},
                *_flatten_messages(messages),
            ],
            "tools": _to_openai_tools(tools),
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
                resp = await client.post(f"{self._base_url}/chat/completions", json=body)
                resp.raise_for_status()
                data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.error("ollama request failed: %s", exc.__class__.__name__)
            raise LLMError("ollama request failed") from None
        return _parse_openai_response(data)


def build_provider(
    *,
    provider: str,
    api_key: SecretStr | None,
    model: str,
    ollama_url: str,
    ollama_model: str,
    prompt_cache: bool = True,
) -> LLMProvider:
    if provider == "claude":
        if api_key is None:
            raise LLMError("claude provider requires ANTHROPIC_API_KEY")
        return AnthropicProvider(api_key=api_key, model=model, prompt_cache=prompt_cache)
    if provider == "ollama":
        return OllamaProvider(base_url=ollama_url, model=ollama_model)
    raise LLMError(f"unknown provider: {provider!r}")


def _flatten_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Anthropic-shaped content blocks into a flat OpenAI-style payload."""
    flat: list[dict[str, Any]] = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            text = "".join(
                b.get("text", "")
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            )
            flat.append({"role": msg["role"], "content": text})
        else:
            flat.append({"role": msg["role"], "content": content or ""})
    return flat


def _to_openai_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for tool in tools:
        out.append(
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool["input_schema"],
                },
            }
        )
    return out


def _parse_openai_response(data: dict[str, Any]) -> LLMResponse:
    choices = data.get("choices") or []
    if not choices:
        return LLMResponse()
    msg = choices[0].get("message", {})
    text = msg.get("content") or ""
    raw_calls = msg.get("tool_calls") or []
    tool_calls: list[ToolCall] = []
    for raw in raw_calls:
        function = raw.get("function") or {}
        name = function.get("name")
        if name not in _RECOGNIZED_TOOLS:
            continue
        arguments_raw = function.get("arguments") or "{}"
        try:
            arguments = (
                json.loads(arguments_raw) if isinstance(arguments_raw, str) else arguments_raw
            )
        except json.JSONDecodeError:
            continue
        if not isinstance(arguments, dict):
            continue
        tool_calls.append(
            ToolCall(
                id=str(raw.get("id", "")),
                name=name,
                arguments=arguments,
            )
        )
    return LLMResponse(
        text=text,
        tool_calls=tool_calls,
        stop_reason=str(choices[0].get("finish_reason") or ""),
    )


__all__ = [
    "AnthropicProvider",
    "LLMError",
    "LLMProvider",
    "LLMResponse",
    "OllamaProvider",
    "SystemPrompt",
    "ToolCall",
    "ToolName",
    "build_provider",
]
