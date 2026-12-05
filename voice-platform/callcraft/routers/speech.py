"""Speech APIs: speech-to-text (batch and realtime) and text-to-speech.

These are standalone building blocks, billed per use, for customers who bring their
own conversation logic. The voice agents use the same providers internally.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import Any
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from callcraft import audio, billing, dialects, tokens
from callcraft.auth import current_org
from callcraft.db import get_session, sessionmaker
from callcraft.models import Organization
from callcraft.runtime import Runtime, get_runtime
from callcraft.speech import (
    ARABIC,
    STT,
    TTS,
    synthesize_stream,
    transcribe_long,
    voice_catalog,
)

router = APIRouter(prefix="/v1/speech", tags=["speech"])
log = logging.getLogger("callcraft.speech")

MAX_UPLOAD_BYTES = 100 * 1024 * 1024
AUTO_LANGUAGES = ["ar-SA", "en-US"]


def parse_languages(value: str) -> list[str]:
    """'auto' (Arabic and English) or a comma-separated list such as 'ar-EG,en-US'."""
    if not value or value == "auto":
        return list(AUTO_LANGUAGES)
    langs = [x.strip() for x in value.split(",") if x.strip()]
    if not langs or len(langs) > 4 or any(len(x) > 16 for x in langs):
        raise HTTPException(422, "language must be 'auto' or up to 4 locale codes")
    return langs


def dialect_of(text: str) -> dict[str, object] | None:
    return dialects.detect(text).as_dict() if ARABIC.search(text) else None


def stt_secret(rt: Runtime) -> str:
    # Separate from live-call tokens, so one kind of ticket never opens the other.
    return rt.secret + ":stt"


# --- Voices --------------------------------------------------------------------------


@router.get("/voices")
async def voices(
    org: Organization = Depends(current_org), rt: Runtime = Depends(get_runtime)
) -> list[dict[str, str]]:
    return voice_catalog(rt.settings)


# --- Speech-to-text, batch ------------------------------------------------------------


async def transcribe_upload(
    stt: STT, data: bytes, languages: list[str], *, words: bool
) -> dict[str, Any]:
    try:
        pcm = await audio.decode(data)
    except audio.UnsupportedAudio as exc:
        raise HTTPException(415, str(exc)) from exc
    if not pcm:
        raise HTTPException(422, "the audio is empty")
    transcript, segments = await transcribe_long(stt, pcm, languages, words=words)
    return {
        "text": transcript.text,
        "language": transcript.language,
        "dialect": dialect_of(transcript.text),
        "confidence": round(transcript.confidence, 3),
        "duration_seconds": round(audio.duration_seconds(pcm), 2),
        "segments": segments,
        "words": [w.__dict__ for w in transcript.words] if words else None,
    }


@router.post("/transcriptions")
async def transcribe(
    file: UploadFile = File(description="WAV (16-bit PCM); mp3/m4a/ogg/webm with ffmpeg"),
    language: str = Form(default="auto"),
    word_timestamps: bool = Form(default=False),
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> dict[str, Any]:
    """Transcribe a recording of any length. Long audio is split at pauses and
    recognised in parallel. Returns the text, the detected language and Arabic
    dialect, timed segments, and optional word timestamps."""
    languages = parse_languages(language)
    await billing.require_credit(session, org)
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "files up to 100 MB")
    result = await transcribe_upload(rt.stt, data, languages, words=word_timestamps)
    result["credits"] = await billing.charge(
        session, org, "stt_batch", result["duration_seconds"] / 60
    )
    await session.commit()
    return result


# --- Text-to-speech -------------------------------------------------------------------


class SynthesisIn(BaseModel):
    text: str = Field(min_length=1, max_length=10_000)
    language: str = Field(default="", max_length=16, description="Blank: from the text")
    voice: str = Field(default="", max_length=64, description="Blank: the locale's default")
    format: str = Field(default="wav", pattern="^(wav|pcm)$")
    stream: bool = Field(
        default=False,
        description="Stream raw pcm16 (16 kHz mono) sentence by sentence as it is made",
    )


def synthesis_language(body: SynthesisIn) -> str:
    if body.language:
        return body.language
    if body.voice and body.voice.count("-") >= 2:
        return "-".join(body.voice.split("-")[:2])
    return "ar-SA" if ARABIC.search(body.text) else "en-US"


async def synthesize_response(tts: TTS, body: SynthesisIn) -> Response:
    language = synthesis_language(body)
    if body.stream:
        chunks = synthesize_stream(tts, body.text, language=language, voice=body.voice)
        return StreamingResponse(
            chunks,
            media_type="audio/L16; rate=16000; channels=1",
            headers={"X-Sample-Rate": str(audio.RATE)},
        )
    pcm = b"".join(
        [c async for c in synthesize_stream(tts, body.text, language=language, voice=body.voice)]
    )
    if body.format == "pcm":
        return Response(pcm, media_type="audio/L16; rate=16000; channels=1")
    return Response(audio.to_wav(pcm), media_type="audio/wav")


@router.post("/synthesis", response_class=Response)
async def synthesize(
    body: SynthesisIn,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> Response:
    """Turn text into speech. Billed per 1,000 characters."""
    await billing.require_credit(session, org)
    if body.stream:  # charged up front: the response is already under way
        await billing.charge(session, org, "tts", len(body.text) / 1000)
        await session.commit()
        return await synthesize_response(rt.tts, body)
    response = await synthesize_response(rt.tts, body)
    await billing.charge(session, org, "tts", len(body.text) / 1000)
    await session.commit()
    return response


# --- Speech-to-text, realtime ---------------------------------------------------------


class RealtimeTicket(BaseModel):
    token: str
    ws_path: str
    sample_rate: int = audio.RATE


def realtime_ticket(rt: Runtime, owner: str, languages: list[str]) -> RealtimeTicket:
    token = tokens.make(stt_secret(rt), f"{owner}|{','.join(languages)}", ttl_seconds=60)
    return RealtimeTicket(token=token, ws_path=f"/v1/speech/realtime/ws?token={quote(token)}")


@router.post("/realtime", response_model=RealtimeTicket, status_code=201)
async def start_realtime(
    language: str = "auto",
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> RealtimeTicket:
    """Open a streaming transcription session. Connect a WebSocket to ws_path within
    60 seconds and send 16 kHz mono pcm16 in binary frames (about 100 ms each). You
    receive JSON: `partial` while someone speaks, `final` when they pause, and `done`
    after you send {"type": "stop"}."""
    languages = parse_languages(language)
    await billing.require_credit(session, org)
    return realtime_ticket(rt, org.id, languages)


class RealtimeTranscriber:
    """VAD-segmented streaming recognition with interim results.

    While someone is speaking, the utterance so far is re-recognised about once a
    second and sent as a `partial`; when they pause, the whole utterance is sent as a
    `final` with timings. Providers with native streaming recognition can replace the
    re-recognition step without changing the protocol.
    """

    PARTIAL_EVERY = 1.0
    MIN_PARTIAL_SECONDS = 0.6

    def __init__(self, rt: Runtime, ws: WebSocket, languages: list[str]) -> None:
        self.rt, self.ws, self.languages = rt, ws, languages
        self.vad = audio.VAD(end_silence_ms=min(rt.settings.endpointing_ms, 600))
        self.pending = b""
        self.received = 0  # bytes of audio received
        self.utterance = 0
        self.last_partial = 0.0
        self.partial_task: asyncio.Task[None] | None = None
        self.finals: asyncio.Queue[tuple[int, bytes, float] | None] = asyncio.Queue()
        self.worker = asyncio.create_task(self._final_worker())

    @property
    def seconds(self) -> float:
        return self.received / (audio.RATE * 2)

    async def send(self, event: dict[str, Any]) -> None:
        await self.ws.send_text(json.dumps(event, ensure_ascii=False))

    async def feed(self, pcm: bytes) -> None:
        self.pending += pcm
        while len(self.pending) >= audio.FRAME_BYTES:
            frame = self.pending[: audio.FRAME_BYTES]
            self.pending = self.pending[audio.FRAME_BYTES :]
            self.received += len(frame)
            utterance = self.vad.feed(frame)
            if self.vad.speech_started:
                self.vad.speech_started = False
                await self.send({"type": "speech_started", "at": round(self.seconds, 2)})
            if utterance:
                await self._close_utterance(utterance)
            elif self.vad.in_speech:
                self._maybe_partial()

    async def _close_utterance(self, pcm: bytes) -> None:
        self.utterance += 1
        if self.partial_task is not None:
            self.partial_task.cancel()
            self.partial_task = None
        await self.finals.put((self.utterance, pcm, self.seconds))

    def _maybe_partial(self) -> None:
        now = time.monotonic()
        if self.partial_task is not None and not self.partial_task.done():
            return
        if now - self.last_partial < self.PARTIAL_EVERY:
            return
        pcm = self.vad.partial
        if audio.duration_seconds(pcm) < self.MIN_PARTIAL_SECONDS:
            return
        self.last_partial = now
        self.partial_task = asyncio.create_task(self._partial(self.utterance, pcm))

    async def _partial(self, utterance: int, pcm: bytes) -> None:
        try:
            heard = await self.rt.stt.transcribe(pcm, self.languages)
        except Exception:
            log.exception("partial recognition failed")
            return
        if heard.text and utterance == self.utterance:
            await self.send({"type": "partial", "text": heard.text, "language": heard.language})

    async def _final_worker(self) -> None:
        while (item := await self.finals.get()) is not None:
            _n, pcm, end = item
            try:
                heard = await self.rt.stt.transcribe(pcm, self.languages, words=True)
            except Exception:
                log.exception("final recognition failed")
                await self.send({"type": "error", "message": "recognition failed"})
                continue
            if not heard.text:
                continue
            start = max(0.0, end - audio.duration_seconds(pcm))
            await self.send(
                {
                    "type": "final",
                    "text": heard.text,
                    "language": heard.language,
                    "dialect": dialect_of(heard.text),
                    "start": round(start, 2),
                    "end": round(end, 2),
                    "words": [
                        {
                            "text": w.text,
                            "start": round(w.start + start, 2),
                            "end": round(w.end + start, 2),
                        }
                        for w in heard.words
                    ],
                }
            )

    async def stop(self) -> None:
        """Flush speech still in progress and wait for every final."""
        if self.vad.in_speech:
            await self._close_utterance(self.vad.partial)
        await self.finals.put(None)
        await self.worker

    def cancel(self) -> None:
        self.worker.cancel()
        if self.partial_task is not None:
            self.partial_task.cancel()


async def run_realtime(
    ws: WebSocket, rt: Runtime, languages: list[str], *, max_seconds: float
) -> float:
    """Serve one realtime transcription socket. Returns the seconds of audio received."""
    session = RealtimeTranscriber(rt, ws, languages)
    stopped = False
    try:
        await session.send({"type": "ready", "sample_rate": audio.RATE, "languages": languages})
        while session.seconds < max_seconds:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes"):
                await session.feed(msg["bytes"])
            elif msg.get("text"):
                with contextlib.suppress(ValueError, AttributeError):
                    if json.loads(msg["text"]).get("type") == "stop":
                        break
        await session.stop()
        stopped = True
        await session.send({"type": "done", "audio_seconds": round(session.seconds, 2)})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if not stopped:
            session.cancel()
        with contextlib.suppress(Exception):
            await ws.close()
    return session.seconds


@router.websocket("/realtime/ws")
async def realtime_ws(ws: WebSocket, token: str = "") -> None:
    rt: Runtime = ws.app.state.runtime
    subject = tokens.verify(stt_secret(rt), token)
    if subject is None or "|" not in subject:
        await ws.close(code=4401)
        return
    owner, langs = subject.split("|", 1)
    await ws.accept()
    public = owner == "public"
    max_seconds = rt.settings.playground_max_seconds if public else 3600.0
    seconds = await run_realtime(ws, rt, langs.split(","), max_seconds=max_seconds)
    if public or seconds <= 0:
        return

    async def meter() -> None:
        async with sessionmaker()() as db:
            org = await db.get(Organization, owner)
            if org is not None:
                await billing.charge(db, org, "stt_realtime", seconds / 60)
                await db.commit()

    await rt.finish(meter())
