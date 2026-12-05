from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from callcraft import audio, tokens
from callcraft.config import Settings
from callcraft.live import SentenceSplitter
from callcraft.llm import FakeLLM
from callcraft.main import create_app
from callcraft.speech import FakeSTT, pick_language
from tests.conftest import ADMIN, AGENT


class QuickTTS:
    """0.1 s of tone per sentence, and remembers what it was asked to say."""

    def __init__(self) -> None:
        self.said: list[tuple[str, str]] = []

    async def synthesize(self, text: str, *, language: str, voice: str) -> bytes:
        self.said.append((text, language))
        return audio.tone(0.1)


def frames(pcm: bytes, size: int = audio.FRAME_BYTES) -> list[bytes]:
    return [pcm[i : i + size] for i in range(0, len(pcm), size)]


SPEECH = audio.tone(0.5, 300, 8000) + audio.silence(1.0)


@pytest.fixture
def live_app(tmp_path: Path):  # type: ignore[no-untyped-def]
    stt = FakeSTT(["What are your hours?", "ok goodbye"])
    tts = QuickTTS()
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'live.db'}",
        admin_token=ADMIN,
        llm_provider="fake",
        secret_key="s" * 32,
        public_base_url="https://voice.test",
    )
    app = create_app(settings, llm=FakeLLM(), stt=stt, tts=tts)
    with TestClient(app) as client:
        org = client.post(
            "/v1/organizations", json={"name": "Acme"}, headers={"X-Admin-Token": ADMIN}
        ).json()
        h = {"Authorization": f"Bearer {org['api_key']}"}
        agent = client.post("/v1/agents", json=AGENT, headers=h).json()
        yield client, h, agent, stt, tts


def read_until(ws: Any, kind: str, limit: int = 200) -> tuple[dict[str, Any], int]:
    """Read events until one of `kind`; return it and how many audio chunks came first."""
    audio_chunks = 0
    for _ in range(limit):
        msg = ws.receive()
        if msg.get("bytes"):
            audio_chunks += 1
            continue
        event = json.loads(msg["text"])
        if event["type"] == kind:
            return event, audio_chunks
    raise AssertionError(f"no {kind} event")


def test_sentence_splitter_streams_english_and_arabic() -> None:
    s = SentenceSplitter()
    out = s.push("Hello there. How ")
    out += s.push("can I help? أهلاً وسهلاً. كيف أقدر ")
    out += s.push("أساعدك؟ ")
    assert out == ["Hello there.", "How can I help?", "أهلاً وسهلاً.", "كيف أقدر أساعدك؟"]
    assert s.push("no end yet") == [] and s.flush() == ["no end yet"]


def test_pick_language_by_script() -> None:
    assert pick_language("مرحبا", "en-US", "ar-SA") == "ar-SA"
    assert pick_language("Hello", "ar-SA", "en-US") == "en-US"
    assert pick_language("Hello", "ar-SA", None) == "ar-SA"


def test_browser_live_conversation(live_app) -> None:  # type: ignore[no-untyped-def]
    client, h, agent, _stt, tts = live_app
    ticket = client.post(f"/v1/agents/{agent['id']}/live", headers=h).json()
    with client.websocket_connect(ticket["ws_path"]) as ws:
        greeting, _ = read_until(ws, "agent")
        assert "AI assistant" in greeting["text"]
        time.sleep(0.15)  # let the greeting finish playing so this is not a barge-in
        for f in frames(SPEECH):
            ws.send_bytes(f)
        caller, _ = read_until(ws, "caller")
        assert caller["text"] == "What are your hours?"
        reply, chunks = read_until(ws, "agent")
        assert "What are your hours?" in reply["text"] and chunks >= 1
        time.sleep(0.15)
        for f in frames(SPEECH):
            ws.send_bytes(f)
        ended, _ = read_until(ws, "ended")
        assert ended["reason"] == "agent_hangup"

    call = client.get(f"/v1/calls/{ticket['call_id']}", headers=h).json()
    assert call["status"] == "completed" and call["end_reason"] == "agent_hangup"
    assert [t["role"] for t in call["turns"]][:3] == ["agent", "caller", "agent"]
    # Reply was spoken sentence by sentence as it streamed.
    assert ("I heard: What are your hours?.", "en-US") in tts.said


def test_live_token_required(live_app) -> None:  # type: ignore[no-untyped-def]
    client, *_ = live_app
    from starlette.websockets import WebSocketDisconnect

    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/v1/live/ws?token=bad") as ws,
    ):
        ws.receive()
    expired = tokens.make("s" * 32, "call_x", ttl_seconds=-1)
    assert tokens.verify("s" * 32, expired) is None


def test_twilio_media_stream(live_app) -> None:  # type: ignore[no-untyped-def]
    client, h, agent, _stt, _tts = live_app
    client.put(f"/v1/agents/{agent['id']}", json={**AGENT, "voice_mode": "live"}, headers=h)
    client.post(
        "/v1/phone-numbers", json={"e164": "+15550002222", "agent_id": agent["id"]}, headers=h
    )
    # Twilio auth token is unset in this app, so local dev accepts unsigned webhooks.
    r = client.post(
        "/telephony/twilio/inbound",
        data={"CallSid": "CA1", "From": "+15550001111", "To": "+15550002222"},
    )
    assert '<Connect><Stream url="wss://voice.test/telephony/twilio/media">' in r.text
    token = r.text.split('name="token" value="')[1].split('"')[0]

    with client.websocket_connect("/telephony/twilio/media") as ws:
        ws.send_text(json.dumps({"event": "connected"}))
        ws.send_text(
            json.dumps(
                {
                    "event": "start",
                    "start": {
                        "streamSid": "MZ1",
                        "callSid": "CA1",
                        "customParameters": {"token": token},
                    },
                }
            )
        )
        first = json.loads(ws.receive_text())
        assert first["event"] == "media" and first["streamSid"] == "MZ1"
        assert len(base64.b64decode(first["media"]["payload"])) == 800  # 0.1 s at 8 kHz
        time.sleep(0.15)
        ulaw = audio.pcm16_to_ulaw(
            audio.resample(__import__("numpy").frombuffer(SPEECH, dtype="int16"), 16000, 8000)
        )
        for f in frames(ulaw, 160):
            ws.send_text(
                json.dumps(
                    {
                        "event": "media",
                        "media": {"track": "inbound", "payload": base64.b64encode(f).decode()},
                    }
                )
            )
        reply = json.loads(ws.receive_text())
        assert reply["event"] == "media"
        ws.send_text(json.dumps({"event": "stop"}))

    for _ in range(50):  # the server finalises the call just after the socket closes
        calls = client.get("/v1/calls", headers=h).json()
        if calls[0]["status"] == "completed":
            break
        time.sleep(0.05)
    assert calls[0]["direction"] == "inbound" and calls[0]["status"] == "completed"


async def test_barge_in_clears_audio_and_tells_model(tmp_path: Path) -> None:
    from callcraft import db
    from callcraft.live import LiveSession
    from callcraft.models import Call, Organization
    from tests.test_engine import agent as make_agent

    class Recorder:
        def __init__(self) -> None:
            self.events: list[dict[str, Any]] = []
            self.cleared = 0

        async def send_audio(self, pcm: bytes) -> None: ...
        async def clear(self) -> None:
            self.cleared += 1

        async def send_event(self, event: dict[str, Any]) -> None:
            self.events.append(event)

        async def hangup(self) -> None: ...
        async def transfer(self, number: str) -> None: ...

    class SlowTTS:
        async def synthesize(self, text: str, *, language: str, voice: str) -> bytes:
            return audio.tone(5.0)

    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'b.db'}", llm_provider="fake"
    )
    app = create_app(settings, llm=FakeLLM(), stt=FakeSTT(["wait"]), tts=SlowTTS())
    async with app.router.lifespan_context(app):
        async with db.sessionmaker()() as s:
            org = Organization(name="o", webhook_secret="w")
            s.add(org)
            await s.flush()
            ag = make_agent(id=None, organization_id=org.id)
            s.add(ag)
            await s.flush()
            call = Call(organization_id=org.id, agent_id=ag.id, direction="web")
            s.add(call)
            await s.commit()
            call_id = call.id
        rt = app.state.runtime
        t = Recorder()
        live = LiveSession(rt, call_id, t)
        await live.start()
        assert live.speaking
        for f in frames(SPEECH):
            await live.feed(f)
        assert t.cleared == 1 and {"type": "interrupted"} in t.events
        await asyncio.sleep(0.2)  # the worker answers with the interruption noted
        async with db.sessionmaker()() as s:
            c = await s.get(Call, call_id)
            assert c is not None
            assert "interrupted you" in c.llm_messages[2]["content"]
            assert c.llm_messages[2]["content"].endswith("wait")
        await live.end()


def test_live_agent_follows_the_callers_dialect(live_app) -> None:  # type: ignore[no-untyped-def]
    client, h, agent, stt, tts = live_app
    saudi = {**AGENT, "language": "ar-SA", "greeting": "هلا والله، كيف أقدر أخدمك؟"}
    client.put(f"/v1/agents/{agent['id']}", json=saudi, headers=h)
    stt.script[:] = ["عايز أحجز ميعاد النهارده لو سمحت", "مع السلامة"]
    ticket = client.post(f"/v1/agents/{agent['id']}/live", headers=h).json()
    with client.websocket_connect(ticket["ws_path"]) as ws:
        read_until(ws, "agent")
        time.sleep(0.15)
        for f in frames(SPEECH):
            ws.send_bytes(f)
        dialect, _ = read_until(ws, "dialect")
        assert dialect["dialect"] == "egyptian" and dialect["locale"] == "ar-EG"
        read_until(ws, "agent")
        ws.send_text(json.dumps({"type": "end"}))
    greeting_lang = tts.said[0][1]
    reply_langs = {lang for _text, lang in tts.said[1:]}
    assert greeting_lang == "ar-SA" and reply_langs == {"ar-EG"}
