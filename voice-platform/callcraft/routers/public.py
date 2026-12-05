"""Unauthenticated endpoints behind the public website."""

from __future__ import annotations

import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.ext.asyncio import AsyncSession

from callcraft import audio, billing, dialects
from callcraft.db import get_session
from callcraft.models import Agent, Lead
from callcraft.routers import speech
from callcraft.routers.live import LiveTicket, open_web_call
from callcraft.runtime import Runtime, get_runtime
from callcraft.speech import ARABIC, voice_catalog
from callcraft.templates import TEMPLATES

router = APIRouter(prefix="/public")


class RateLimiter:
    """In-process sliding window; front it with your edge rate limiter in production."""

    def __init__(self, limit: int, window_seconds: float) -> None:
        self.limit, self.window = limit, window_seconds
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True


demo_limiter = RateLimiter(limit=5, window_seconds=3600)
playground_limiter = RateLimiter(limit=30, window_seconds=3600)
lead_limiter = RateLimiter(limit=5, window_seconds=3600)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.get("/config")
async def config(rt: Runtime = Depends(get_runtime)) -> dict[str, object]:
    return {
        "brand": rt.settings.brand_name,
        "demo_available": bool(rt.settings.demo_agent_id),
        "demo_max_seconds": rt.settings.demo_max_seconds,
        "playground": rt.settings.playground_enabled,
        "playground_max_seconds": rt.settings.playground_max_seconds,
        "playground_max_chars": rt.settings.playground_max_chars,
        "prices": billing.price_list(),
    }


@router.post("/demo/live", response_model=LiveTicket, status_code=201)
async def demo_live(
    request: Request,
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> LiveTicket:
    """Start a short live conversation with the company's own demo agent."""
    if not rt.settings.demo_agent_id:
        raise HTTPException(404, "no demo agent configured")
    if not demo_limiter.allow(_client_ip(request)):
        raise HTTPException(429, "demo limit reached, try again later")
    agent = await session.get(Agent, rt.settings.demo_agent_id)
    if agent is None:
        raise HTTPException(404, "no demo agent configured")
    ticket = await open_web_call(session, rt, agent, metered=False)
    request.app.state.demo_calls[ticket.call_id] = rt.settings.demo_max_seconds
    return ticket


class LeadIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    email: EmailStr
    company: str = Field(default="", max_length=200)
    phone: str = Field(default="", max_length=40)
    message: str = Field(default="", max_length=4000)
    locale: str = Field(default="en", pattern="^(en|ar)$")


@router.post("/leads", status_code=201)
async def create_lead(
    body: LeadIn, request: Request, session: AsyncSession = Depends(get_session)
) -> dict[str, str]:
    if not lead_limiter.allow(_client_ip(request)):
        raise HTTPException(429, "too many requests")
    session.add(Lead(**body.model_dump()))
    await session.commit()
    return {"status": "received"}


# --- Speech playground: try speech-to-text and text-to-speech without an account -----


def _playground(request: Request, rt: Runtime) -> None:
    if not rt.settings.playground_enabled:
        raise HTTPException(404, "the playground is not enabled")
    if not playground_limiter.allow(_client_ip(request)):
        raise HTTPException(429, "playground limit reached, try again later")


def _consent(value: bool) -> None:
    if not value:
        raise HTTPException(
            422, "consent is required: your recording is processed to show the result"
        )


@router.get("/voices")
async def public_voices(rt: Runtime = Depends(get_runtime)) -> list[dict[str, str]]:
    return voice_catalog(rt.settings)


@router.post("/playground/transcribe")
async def playground_transcribe(
    request: Request,
    file: UploadFile = File(),
    language: str = Form(default="auto"),
    consent: bool = Form(default=False),
    rt: Runtime = Depends(get_runtime),
) -> dict[str, object]:
    """Transcribe a short recording. Audio and text are not stored."""
    _consent(consent)
    _playground(request, rt)
    languages = speech.parse_languages(language)
    data = await file.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise HTTPException(413, "the playground takes files up to 10 MB")
    try:
        pcm = await audio.decode(data)
    except audio.UnsupportedAudio as exc:
        raise HTTPException(415, str(exc)) from exc
    limit = rt.settings.playground_max_seconds
    if audio.duration_seconds(pcm) > limit:
        raise HTTPException(413, f"the playground takes up to {limit} seconds of audio")
    return await speech.transcribe_upload(rt.stt, audio.to_wav(pcm), languages, words=True)


@router.post("/playground/synthesize", response_class=Response)
async def playground_synthesize(
    body: speech.SynthesisIn, request: Request, rt: Runtime = Depends(get_runtime)
) -> Response:
    _playground(request, rt)
    if len(body.text) > rt.settings.playground_max_chars:
        raise HTTPException(
            413, f"the playground takes up to {rt.settings.playground_max_chars} characters"
        )
    return await speech.synthesize_response(rt.tts, body.model_copy(update={"stream": False}))


@router.post("/playground/realtime", response_model=speech.RealtimeTicket, status_code=201)
async def playground_realtime(
    request: Request,
    language: str = "auto",
    consent: bool = False,
    rt: Runtime = Depends(get_runtime),
) -> speech.RealtimeTicket:
    """A realtime transcription ticket, capped at the playground length."""
    _consent(consent)
    _playground(request, rt)
    return speech.realtime_ticket(rt, "public", speech.parse_languages(language))


# --- Use-case templates ----------------------------------------------------------------


@router.get("/templates")
async def list_templates() -> list[dict[str, object]]:
    """Ready-made agents with a scripted example conversation each. Caller lines carry
    the dialect our detector finds in them, computed live."""
    out = []
    for tpl in TEMPLATES.values():
        d = tpl.public()
        for line in d["sample"]:
            if line["role"] == "caller" and ARABIC.search(line["text"]):
                line["dialect"] = dialects.detect(line["text"]).as_dict()
        out.append(d)
    return out
