"""Language-model access.

The phone loop is ours, not a hosted agent loop: every caller utterance is one
webhook, and we must answer within a couple of seconds with the next line to
speak. So the platform runs its own short tool loop over the Messages API and
keeps the conversation state on the Call row between webhooks.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar, Protocol

import anthropic
import httpx

from callcraft.config import Settings

REFUSAL_LINE = "I'm sorry, I can't help with that. Is there anything else I can do for you?"

# Receives reply text as it is generated, so speech can start before the reply ends.
TextSink = Callable[[str], Awaitable[None]]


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
        on_text: TextSink | None = None,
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
        on_text: TextSink | None = None,
    ) -> LLMResult:
        kwargs: dict[str, Any] = dict(
            model=model,
            # The persona prompt is identical on every turn of a call: cache it.
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=messages,
            output_config={"effort": effort},
            betas=self._BETAS,
            fallbacks="default",
        )
        if tools:
            kwargs["tools"] = tools
        if on_text is None:
            response = await self._client.beta.messages.create(max_tokens=16000, **kwargs)
        else:
            # Tool inputs here are tiny and only acted on from the final message, so
            # eager input streaming buys nothing; text deltas go straight to speech.
            async with self._client.beta.messages.stream(max_tokens=64000, **kwargs) as stream:
                async for delta in stream.text_stream:
                    await on_text(delta)
                response = await stream.get_final_message()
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
        on_text: TextSink | None = None,
    ) -> LLMResult:
        result = self._decide(messages, tools)
        if on_text and result.text:
            for word in result.text.split(" "):
                await on_text(word + " ")
        return result

    def _decide(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> LLMResult:
        last = messages[-1]
        tool_names = {t["name"] for t in tools}
        content = last["content"]
        if isinstance(content, list) and content and content[0].get("type") == "tool_result":
            result = str(content[0].get("content", ""))[:200]
            text = f"Okay, I've taken care of that. {result}".strip()
            return LLMResult(text=text, assistant_content=[{"type": "text", "text": text}])

        said = content if isinstance(content, str) else ""
        if said.startswith("[") and "\n\n" in said:  # platform note for the model
            said = said.split("\n\n", 1)[1]
        lowered = said.lower()
        n = len(messages)
        if (
            re.search(r"\b(bye|goodbye|that's all)\b|مع السلامة", lowered)
            and "end_call" in tool_names
        ):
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
        if re.search(r"[\u0600-\u06FF]", said):
            text = f"سمعتك تقول: {said}. كيف أقدر أساعدك؟"
        else:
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


def _to_chat_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert our stored (Messages-API-shaped) history to the chat-completions shape."""
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        content = m["content"]
        if isinstance(content, str):
            out.append({"role": m["role"], "content": content})
            continue
        if m["role"] == "assistant":
            text = " ".join(b["text"] for b in content if b.get("type") == "text")
            calls = [
                {
                    "id": b["id"],
                    "type": "function",
                    "function": {"name": b["name"], "arguments": json.dumps(b.get("input", {}))},
                }
                for b in content
                if b.get("type") == "tool_use"
            ]
            msg: dict[str, Any] = {"role": "assistant", "content": text or None}
            if calls:
                msg["tool_calls"] = calls
            out.append(msg)
        else:
            for b in content:
                if b.get("type") == "tool_result":
                    out.append(
                        {
                            "role": "tool",
                            "tool_call_id": b["tool_use_id"],
                            "content": str(b.get("content", "")),
                        }
                    )
                elif b.get("type") == "text":
                    out.append({"role": "user", "content": b["text"]})
    return out


class OpenAICompatibleLLM:
    """A self-hosted model behind an OpenAI-compatible chat API (vLLM, TGI, etc.).

    For sovereign deployments that must keep every token in-country, e.g. an
    Arabic-capable open-weights model served on local GPUs.
    """

    def __init__(self, base_url: str, api_key: str, http: httpx.AsyncClient | None = None):
        self.base = base_url.rstrip("/")
        self.key = api_key
        self.http = http or httpx.AsyncClient(timeout=60)

    async def _chat(self, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        resp = await self.http.post(f"{self.base}/chat/completions", json=body, headers=headers)
        resp.raise_for_status()
        return resp.json()  # type: ignore[no-any-return]

    async def respond(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model: str,
        effort: str,
        on_text: TextSink | None = None,
    ) -> LLMResult:
        body: dict[str, Any] = {
            "model": model,
            "messages": _to_chat_messages(system, messages),
            "max_tokens": 1024,
        }
        if tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t["input_schema"],
                    },
                }
                for t in tools
            ]
        choice = (await self._chat(body))["choices"][0]["message"]
        text = (choice.get("content") or "").strip()
        calls = []
        for tc in choice.get("tool_calls") or []:
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append(
                ToolCall(
                    id=tc["id"],
                    name=tc["function"]["name"],
                    input=args if isinstance(args, dict) else {},
                )
            )
        content: list[dict[str, Any]] = [{"type": "text", "text": text}] if text else []
        content += [
            {"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls
        ]
        if on_text and text:
            await on_text(text)
        return LLMResult(
            text=text,
            tool_calls=calls,
            assistant_content=content,
            stop_reason="tool_use" if calls else "end_turn",
        )

    async def extract(
        self, *, system: str, prompt: str, schema: dict[str, Any], model: str
    ) -> dict[str, Any]:
        body = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": system + " Reply with one JSON object matching "
                    f"this JSON Schema and nothing else: {json.dumps(schema)}",
                },
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": 1024,
        }
        text = (await self._chat(body))["choices"][0]["message"].get("content") or ""
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}


def build_llm(settings: Settings) -> LLM:
    if settings.llm_provider == "fake":
        return FakeLLM()
    if settings.llm_provider == "anthropic":
        return AnthropicLLM()
    if settings.llm_provider == "openai_compatible":
        return OpenAICompatibleLLM(settings.llm_base_url, settings.llm_api_key)
    raise ValueError(f"unknown llm_provider {settings.llm_provider!r}")
