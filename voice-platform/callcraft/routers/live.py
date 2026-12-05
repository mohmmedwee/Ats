"""Live voice over WebSockets: the browser console/demo and Twilio Media Streams."""

from __future__ import annotations

import base64
import contextlib
import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from callcraft import audio, billing, tokens
from callcraft.auth import current_org
from callcraft.db import get_session
from callcraft.live import LiveSession
from callcraft.models import Agent, Call, Organization
from callcraft.runtime import Runtime, get_runtime

router = APIRouter()
log = logging.getLogger("callcraft.live")


class LiveTicket(BaseModel):
    call_id: str
    token: str
    ws_path: str
    sample_rate: int = audio.RATE


async def open_web_call(
    session: AsyncSession, rt: Runtime, agent: Agent, *, metered: bool = True
) -> LiveTicket:
    call = Call(
        organization_id=agent.organization_id,
        agent_id=agent.id,
        direction="web",
        status="in-progress",
        answered_at=datetime.now(UTC),
        metered=metered,
    )
    session.add(call)
    await session.commit()
    token = tokens.make(rt.secret, call.id, ttl_seconds=60)
    return LiveTicket(call_id=call.id, token=token, ws_path=f"/v1/live/ws?token={token}")


@router.post("/v1/agents/{agent_id}/live", response_model=LiveTicket, status_code=201)
async def start_live(
    agent_id: str,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> LiveTicket:
    """Open a live voice session with an agent. Connect a WebSocket to ws_path within
    60 seconds, send 16 kHz mono pcm16 as binary frames, play back what you receive."""
    agent = await session.get(Agent, agent_id)
    if agent is None or agent.organization_id != org.id:
        raise HTTPException(404, "agent not found")
    await billing.require_credit(session, org)
    return await open_web_call(session, rt, agent)


class BrowserTransport:
    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws

    async def send_audio(self, pcm: bytes) -> None:
        await self.ws.send_bytes(pcm)

    async def clear(self) -> None:
        await self.ws.send_text(json.dumps({"type": "clear"}))

    async def send_event(self, event: dict[str, Any]) -> None:
        await self.ws.send_text(json.dumps(event, ensure_ascii=False))

    async def hangup(self) -> None:
        return None

    async def transfer(self, number: str) -> None:
        return None


@router.websocket("/v1/live/ws")
async def live_ws(ws: WebSocket, token: str = "") -> None:
    rt: Runtime = ws.app.state.runtime
    call_id = tokens.verify(rt.secret, token)
    if call_id is None:
        await ws.close(code=4401)
        return
    await ws.accept()
    max_seconds = ws.app.state.demo_calls.pop(call_id, None)
    session = LiveSession(rt, call_id, BrowserTransport(ws), max_seconds=max_seconds)
    try:
        await session.start()
        while not session.ended:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes"):
                await session.feed(msg["bytes"])
            elif msg.get("text") and json.loads(msg["text"]).get("type") == "end":
                break
    except WebSocketDisconnect:
        pass
    finally:
        await rt.finish(session.end("caller_hangup"))
        with contextlib.suppress(Exception):
            await ws.close()


class TwilioTransport:
    """Twilio Media Streams: 8 kHz mu-law, base64 in JSON messages."""

    def __init__(self, ws: WebSocket, rt: Runtime, stream_sid: str, call_sid: str) -> None:
        self.ws, self.rt, self.stream_sid, self.call_sid = ws, rt, stream_sid, call_sid

    async def send_audio(self, pcm: bytes) -> None:
        payload = base64.b64encode(audio.phone_out(pcm)).decode()
        await self.ws.send_text(
            json.dumps(
                {"event": "media", "streamSid": self.stream_sid, "media": {"payload": payload}}
            )
        )

    async def clear(self) -> None:
        await self.ws.send_text(json.dumps({"event": "clear", "streamSid": self.stream_sid}))

    async def send_event(self, event: dict[str, Any]) -> None:
        return None

    async def hangup(self) -> None:
        if self.rt.twilio.configured:
            await self.rt.twilio.update_call(self.call_sid, {"Status": "completed"})

    async def transfer(self, number: str) -> None:
        if self.rt.twilio.configured:
            from callcraft.telephony.twilio import dial_twiml

            await self.rt.twilio.update_call(self.call_sid, {"Twiml": dial_twiml(number)})


@router.websocket("/telephony/twilio/media")
async def twilio_media(ws: WebSocket) -> None:
    rt: Runtime = ws.app.state.runtime
    await ws.accept()
    session: LiveSession | None = None
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            event = msg.get("event")
            if event == "start":
                start = msg["start"]
                call_id = tokens.verify(
                    rt.secret, start.get("customParameters", {}).get("token", "")
                )
                if call_id is None:
                    await ws.close(code=4401)
                    return
                transport = TwilioTransport(ws, rt, start["streamSid"], start.get("callSid", ""))
                session = LiveSession(rt, call_id, transport)
                await session.start()
            elif event == "media" and session is not None:
                if msg["media"].get("track", "inbound") == "inbound":
                    await session.feed(audio.phone_in(base64.b64decode(msg["media"]["payload"])))
            elif event == "stop":
                break
    except WebSocketDisconnect:
        pass
    finally:
        if session is not None:
            await rt.finish(session.end("caller_hangup"))
