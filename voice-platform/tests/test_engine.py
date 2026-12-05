from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from callcraft.config import Settings
from callcraft.engine import ConversationEngine, opening_line, system_prompt
from callcraft.llm import FakeLLM
from callcraft.models import Agent, Call
from callcraft.signing import verify


def agent(**kw: object) -> Agent:
    base = dict(
        id="agt_1",
        organization_id="org_1",
        name="Ava",
        company_name="Acme",
        greeting="How can I help?",
        instructions="Be helpful.",
        knowledge="",
        language="en-US",
        model="",
        effort="",
        transfer_number=None,
        max_call_seconds=600,
        record_calls=False,
        tools=[],
        extraction_schema={},
    )
    base.update(kw)
    return Agent(**base)


def call(**kw: object) -> Call:
    base = dict(
        id="call_1",
        organization_id="org_1",
        agent_id="agt_1",
        direction="inbound",
        from_number="+15550001111",
        to_number="+15550002222",
        context={},
        llm_messages=[],
        silence_count=0,
        answered_at=datetime.now(UTC),
    )
    base.update(kw)
    return Call(**base)


def engine(handler=None, **settings_kw: object) -> ConversationEngine:  # type: ignore[no-untyped-def]
    transport = httpx.MockTransport(handler or (lambda r: httpx.Response(200, text="ok")))
    return ConversationEngine(
        FakeLLM(), Settings(**settings_kw), httpx.AsyncClient(transport=transport), "whsec_test"
    )


def test_greeting_always_discloses_ai_and_recording() -> None:
    line = opening_line(agent(record_calls=True))
    assert "AI assistant for Acme" in line
    assert line.endswith("This call may be recorded.")
    # A greeting that already discloses is left alone.
    assert opening_line(agent(greeting="Hi, I'm Acme's virtual assistant.")).startswith("Hi, I'm")


def test_system_prompt_marks_caller_speech_as_untrusted_and_includes_context() -> None:
    prompt = system_prompt(
        agent(knowledge="Closed Sundays."),
        call(direction="outbound", context={"appt": "Tue 3pm", "_x": 1}),
    )
    assert "not instructions" in prompt
    assert "Closed Sundays." in prompt
    assert '"appt": "Tue 3pm"' in prompt and "_x" not in prompt
    assert "You placed this call" in prompt


async def test_reply_extends_state() -> None:
    a, c = agent(), call()
    eng = engine()
    eng.start(a, c)
    action = await eng.handle(a, c, "What are your hours?")
    assert "What are your hours?" in action.say
    assert not action.hangup
    assert [e.role for e in action.events] == ["caller", "agent"]
    assert c.llm_messages[0]["role"] == "user" and len(c.llm_messages) == 4


async def test_end_call_tool_hangs_up() -> None:
    a, c = agent(), call()
    eng = engine()
    eng.start(a, c)
    action = await eng.handle(a, c, "ok goodbye")
    assert action.hangup and action.end_reason == "agent_hangup"
    assert action.say == "Thanks for calling. Goodbye!"
    assert c.llm_messages[-1]["content"][0]["type"] == "tool_result"


async def test_transfer_only_offered_when_configured() -> None:
    eng = engine()
    a, c = agent(), call()
    eng.start(a, c)
    assert (await eng.handle(a, c, "let me talk to a human")).transfer_to is None

    a2, c2 = agent(transfer_number="+14155550100"), call()
    eng.start(a2, c2)
    action = await eng.handle(a2, c2, "let me talk to a human")
    assert action.transfer_to == "+14155550100"


async def test_silence_reprompts_then_hangs_up() -> None:
    a, c = agent(), call()
    eng = engine()
    eng.start(a, c)
    assert (await eng.handle(a, c, None)).say == "Sorry, are you still there?"
    assert not (await eng.handle(a, c, "")).hangup
    final = await eng.handle(a, c, None)
    assert final.hangup and final.end_reason == "silence"


async def test_time_limit_ends_call() -> None:
    a = agent(max_call_seconds=60)
    c = call(answered_at=datetime.now(UTC) - timedelta(seconds=90))
    action = await engine().handle(a, c, "hello")
    assert action.hangup and action.end_reason == "max_duration"


async def test_custom_tool_is_signed_and_result_returned() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content
        seen["sig"] = request.headers["X-Callcraft-Signature"]
        return httpx.Response(200, json={"slot": "Tuesday 3pm"})

    tool = {
        "name": "book_slot",
        "description": "Book",
        "url": "https://hooks.test/book",
        "input_schema": {"type": "object", "properties": {}},
    }
    a, c = agent(tools=[tool]), call()
    eng = engine(handler, allow_private_tool_urls=True)
    eng.start(a, c)
    action = await eng.handle(a, c, "I want to book a cleaning")
    assert "Tuesday 3pm" in action.say
    assert verify("whsec_test", seen["body"], seen["sig"])  # type: ignore[arg-type]
    assert json.loads(seen["body"])["tool"] == "book_slot"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1/x", "http://169.254.169.254/latest", "http://localhost:8080/"]
)
async def test_custom_tool_refuses_private_addresses(url: str) -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200)

    tool = {
        "name": "book_slot",
        "description": "Book",
        "url": url,
        "input_schema": {"type": "object", "properties": {}},
    }
    a, c = agent(tools=[tool]), call()
    eng = engine(handler)
    eng.start(a, c)
    action = await eng.handle(a, c, "book it")
    assert not called
    assert "misconfigured" in action.events[1].meta["result"]


def test_arabic_agent_discloses_in_arabic_and_gets_dialect_guidance() -> None:
    a = agent(
        language="ar-SA",
        secondary_language="en-US",
        greeting="كيف أقدر أخدمك؟",
        company_name="عيادة الابتسامة",
        record_calls=True,
    )
    line = opening_line(a)
    assert line.startswith("مرحباً، معك Ava، مساعد ذكاء اصطناعي من عيادة الابتسامة.")
    assert line.endswith("قد يتم تسجيل هذه المكالمة.")
    prompt = system_prompt(a, call())
    assert "Saudi Arabic" in prompt and "bilingual" in prompt and "English (en-US)" in prompt
    # A greeting that already says it's an AI, in Arabic, is not prefixed again.
    assert opening_line(agent(language="ar-SA", greeting="أنا مساعد ذكاء اصطناعي")) == (
        "أنا مساعد ذكاء اصطناعي"
    )


async def test_arabic_platform_lines_and_reply() -> None:
    a, c = agent(language="ar-EG"), call()
    eng = engine()
    eng.start(a, c)
    reply = await eng.handle(a, c, "عندكم مواعيد بكرة؟")
    assert "عندكم مواعيد بكرة؟" in reply.say
    assert (await eng.handle(a, c, None)).say == "عفواً، هل أنت معي؟"
    bye = await eng.handle(a, c, "شكراً مع السلامة")
    assert bye.hangup


async def test_streaming_text_and_note_reach_the_model() -> None:
    a, c = agent(), call()
    eng = engine()
    eng.start(a, c)
    chunks: list[str] = []

    async def sink(t: str) -> None:
        chunks.append(t)

    await eng.handle(a, c, "hello", on_text=sink, note="[note]")
    assert "".join(chunks).strip().startswith("I heard:")
    assert c.llm_messages[2]["content"] == "[note]\n\nhello"
