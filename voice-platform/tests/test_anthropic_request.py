"""The real Claude adapter, checked against a mocked HTTP transport (no network)."""

from __future__ import annotations

import json

import anthropic
import httpx2

from callcraft.llm import REFUSAL_LINE, AnthropicLLM


def _client(reply: dict[str, object], seen: list[dict[str, object]]) -> anthropic.AsyncAnthropic:
    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append({"body": json.loads(request.content), "headers": dict(request.headers)})
        return httpx2.Response(200, json=reply)

    return anthropic.AsyncAnthropic(
        api_key="test",
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handler)),
        max_retries=0,
    )


def _message(content: list[dict[str, object]], stop: str = "end_turn") -> dict[str, object]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": content,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }


async def test_respond_builds_request_and_parses_tool_use() -> None:
    seen: list[dict[str, object]] = []
    reply = _message(
        [
            {"type": "text", "text": "One moment."},
            {"type": "tool_use", "id": "toolu_1", "name": "end_call", "input": {"reason": "x"}},
        ],
        stop="tool_use",
    )
    llm = AnthropicLLM(_client(reply, seen))
    tools = [{"name": "end_call", "description": "d", "input_schema": {"type": "object"}}]
    result = await llm.respond(
        system="sys",
        messages=[{"role": "user", "content": "hi"}],
        tools=tools,
        model="claude-opus-5-5",
        effort="low",
    )
    body = seen[0]["body"]
    assert body["model"] == "claude-opus-5-5"  # type: ignore[index]
    assert body["output_config"] == {"effort": "low"}  # type: ignore[index]
    assert body["fallbacks"] == "default"  # type: ignore[index]
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}  # type: ignore[index]
    assert "thinking" not in body  # type: ignore[operator]
    assert "server-side-fallback-2026-07-01" in seen[0]["headers"]["anthropic-beta"]  # type: ignore[index]
    assert result.text == "One moment."
    assert result.tool_calls[0].name == "end_call"
    assert result.assistant_content[1]["type"] == "tool_use"


async def test_refusal_becomes_a_polite_line() -> None:
    seen: list[dict[str, object]] = []
    llm = AnthropicLLM(_client(_message([], stop="refusal"), seen))
    result = await llm.respond(
        system="s", messages=[{"role": "user", "content": "x"}], tools=[], model="m", effort="low"
    )
    assert result.text == REFUSAL_LINE and result.assistant_content == []
    assert "tools" not in seen[0]["body"]  # type: ignore[operator]


async def test_extract_uses_structured_output() -> None:
    seen: list[dict[str, object]] = []
    reply = _message([{"type": "text", "text": '{"summary": "ok", "sentiment": "neutral"}'}])
    llm = AnthropicLLM(_client(reply, seen))
    schema = {"type": "object", "properties": {}}
    data = await llm.extract(system="s", prompt="p", schema=schema, model="claude-opus-5-5")
    assert data["summary"] == "ok"
    fmt = seen[0]["body"]["output_config"]["format"]  # type: ignore[index]
    assert fmt == {"type": "json_schema", "schema": schema}
