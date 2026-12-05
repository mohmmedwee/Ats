"""Language-model access.

The phone loop is ours, not a hosted agent loop: every caller utterance is one
webhook, and we must answer within a couple of seconds with the next line to
speak. So the platform runs its own short tool loop over the Messages API and
keeps the conversation state on the Call row between webhooks.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, ClassVar, Protocol

import anthropic

from callcraft.config import Settings

REFUSAL_LINE = "I'm sorry, I can't help with that. Is there anything else I can do for you?"


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class LLMResult:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    # The assistant message content exactly as returned, to replay unchanged.
    assistant_content: list[dict[str, Any]] = field(default_factory=list)
    stop_reason: str = "end_turn"


class LLM(Protocol):
    async def respond(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model: str,
        effort: str,
    ) -> LLMResult: ...

    async def extract(
        self, *, system: str, prompt: str, schema: dict[str, Any], model: str
    ) -> dict[str, Any]: ...


class AnthropicLLM:
    """Claude via the official SDK, with server-side refusal fallbacks enabled."""

    _BETAS: ClassVar[list[str]] = ["server-side-fallback-2026-07-01"]

    def __init__(self, client: anthropic.AsyncAnthropic | None = None) -> None:
        self._client = client or anthropic.AsyncAnthropic()

    async def respond(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model: str,
        effort: str,
    ) -> LLMResult:
        kwargs: dict[str, Any] = {}
        if tools:
            kwargs["tools"] = tools
        response = await self._client.beta.messages.create(
            model=model,
            max_tokens=16000,
            # The persona prompt is identical on every turn of a call: cache it.
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=messages,  # type: ignore[arg-type]
            output_config={"effort": effort},  # type: ignore[typeddict-item]
            betas=self._BETAS,
            fallbacks="default",  # type: ignore[arg-type]
            **kwargs,
        )
        content = [block.model_dump(mode="json", exclude_none=True) for block in response.content]
        if response.stop_reason == "refusal":
            return LLMResult(text=REFUSAL_LINE, assistant_content=[], stop_reason="refusal")
        text = " ".join(b.text for b in response.content if b.type == "text").strip()
        calls = [
            ToolCall(id=b.id, name=b.name, input=dict(b.input or {}))
            for b in response.content
            if b.type == "tool_use"
        ]
        return LLMResult(
            text=text,
            tool_calls=calls,
            assistant_content=content,
            stop_reason=response.stop_reason or "end_turn",
        )

    async def extract(
        self, *, system: str, prompt: str, schema: dict[str, Any], model: str
    ) -> dict[str, Any]:
        response = await self._client.beta.messages.create(
            model=model,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_config={  # type: ignore[typeddict-item]
                "effort": "low",
                "format": {"type": "json_schema", "schema": schema},
            },
            betas=self._BETAS,
            fallbacks="default",  # type: ignore[arg-type]
        )
        if response.stop_reason == "refusal":
            return {}
        text = "".join(b.text for b in response.content if b.type == "text")
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}


class FakeLLM:
    """Deterministic stand-in for tests and offline demos. Never calls a network."""

    async def respond(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model: str,
        effort: str,
    ) -> LLMResult:
        last = messages[-1]
        tool_names = {t["name"] for t in tools}
        content = last["content"]
        if isinstance(content, list) and content and content[0].get("type") == "tool_result":
            result = str(content[0].get("content", ""))[:200]
            text = f"Okay, I've taken care of that. {result}".strip()
            return LLMResult(text=text, assistant_content=[{"type": "text", "text": text}])

        said = content if isinstance(content, str) else ""
        lowered = said.lower()
        n = len(messages)
        if re.search(r"\b(bye|goodbye|that's all)\b", lowered) and "end_call" in tool_names:
            return self._tool(n, "Thanks for calling. Goodbye!", "end_call", {"reason": "done"})
        if (
            re.search(r"\b(human|person|representative)\b", lowered)
            and "transfer_call" in tool_names
        ):
            return self._tool(
                n, "Let me connect you now.", "transfer_call", {"reason": "caller asked"}
            )
        custom = sorted(tool_names - {"end_call", "transfer_call"})
        if custom and re.search(r"\b(book|check|look up|schedule)\b", lowered):
            return self._tool(n, "One moment.", custom[0], {"request": said})
        text = f"I heard: {said}. How else can I help?"
        return LLMResult(text=text, assistant_content=[{"type": "text", "text": text}])

    @staticmethod
    def _tool(n: int, text: str, name: str, args: dict[str, Any]) -> LLMResult:
        call = ToolCall(id=f"toolu_fake_{n}", name=name, input=args)
        return LLMResult(
            text=text,
            tool_calls=[call],
            assistant_content=[
                {"type": "text", "text": text},
                {"type": "tool_use", "id": call.id, "name": name, "input": args},
            ],
            stop_reason="tool_use",
        )

    async def extract(
        self, *, system: str, prompt: str, schema: dict[str, Any], model: str
    ) -> dict[str, Any]:
        lines = [ln for ln in prompt.splitlines() if ln.startswith("Caller:")]
        data_props = schema.get("properties", {}).get("data", {}).get("properties", {})
        return {
            "summary": f"Call with {len(lines)} caller turn(s).",
            "sentiment": "neutral",
            "outcome": "completed",
            "data": {key: None for key in data_props},
        }


def build_llm(settings: Settings) -> LLM:
    if settings.llm_provider == "fake":
        return FakeLLM()
    if settings.llm_provider == "anthropic":
        return AnthropicLLM()
    raise ValueError(f"unknown llm_provider {settings.llm_provider!r}")
