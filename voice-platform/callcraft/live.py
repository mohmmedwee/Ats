"""Live (streaming) voice sessions, shared by the browser and phone channels.

Pipeline per caller turn:
  audio frames -> VAD endpointing -> speech-to-text -> ConversationEngine with the
  reply streamed -> split into sentences -> text-to-speech per sentence -> audio out.
The first sentence is spoken while the model is still writing the rest.

Barge-in: if the caller starts talking while the agent is speaking, playback is
cleared at once, the unspoken remainder is dropped, and the next turn tells the
model what the caller actually heard.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from typing import Any, Protocol

from callcraft import audio, dialects, services
from callcraft.db import sessionmaker
from callcraft.engine import Action
from callcraft.models import Agent, Call, Organization
from callcraft.runtime import Runtime
from callcraft.speech import ARABIC, pick_language

log = logging.getLogger("callcraft.live")

_SENTENCE_END = re.compile(r"(.+?[.!?؟…\n])(\s+|$)", re.S)
_SOFT_BREAK = re.compile(r"(.{60,}?[,،;:])\s")


class Transport(Protocol):
    async def send_audio(self, pcm: bytes) -> None: ...
    async def clear(self) -> None: ...
    async def send_event(self, event: dict[str, Any]) -> None: ...
    async def hangup(self) -> None: ...
    async def transfer(self, number: str) -> None: ...


class SentenceSplitter:
    """Turns a stream of text deltas into speakable sentences."""

    def __init__(self) -> None:
        self.buf = ""

    def push(self, delta: str) -> list[str]:
        self.buf += delta
        out: list[str] = []
        while True:
            m = _SENTENCE_END.match(self.buf) or _SOFT_BREAK.match(self.buf)
            if not m:
                break
            sentence = m.group(1).strip()
            self.buf = self.buf[m.end() :]
            if sentence:
                out.append(sentence)
        return out

    def flush(self) -> list[str]:
        rest, self.buf = self.buf.strip(), ""
        return [rest] if rest else []


class LiveSession:
    def __init__(
        self,
        rt: Runtime,
        call_id: str,
        transport: Transport,
        *,
        max_seconds: int | None = None,
    ) -> None:
        self.rt = rt
        self.call_id = call_id
        self.t = transport
        self.max_seconds = max_seconds
        self.vad = audio.VAD(end_silence_ms=rt.settings.endpointing_ms)
        self.loop = asyncio.get_running_loop()
        self.started_at = self.loop.time()
        self.pending = b""
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.playing_until = 0.0
        self.last_activity = self.loop.time()
        self.generation = 0
        self.reply_parts: list[tuple[float, str]] = []  # (start time, sentence)
        self.note: str | None = None
        self.busy = False
        self.ended = False
        self.end_reason: str | None = None
        self.agent: Agent | None = None
        self.dialect: dialects.DialectGuess | None = None  # the caller's, once known
        self._tasks: list[asyncio.Task[None]] = []

    # --- lifecycle -------------------------------------------------------------

    async def start(self) -> None:
        async with sessionmaker()() as db:
            call, agent, org = await self._load(db)
            self.agent = agent
            action = self.rt.engine(org).start(agent, call)
            await services.record(db, call, action)
            await db.commit()
        await self.t.send_event({"type": "agent", "text": action.say})
        await self._speak(action.say, self.generation)
        self._tasks = [
            asyncio.create_task(self._worker()),
            asyncio.create_task(self._watchdog()),
        ]

    async def end(self, reason: str = "caller_hangup") -> None:
        if self.ended:
            return
        self.ended = True
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        async with sessionmaker()() as db:
            call, _agent, org = await self._load(db)
            call.end_reason = call.end_reason or self.end_reason or reason
            first = await services.finalize(db, call, org)
            await db.commit()
        if first:
            self.rt.spawn(services.after_call(self.rt, self.call_id))
        with contextlib.suppress(Exception):  # the peer may already be gone
            await self.t.send_event({"type": "ended", "reason": self.end_reason or reason})

    # --- audio in --------------------------------------------------------------

    async def feed(self, pcm: bytes) -> None:
        if self.ended:
            return
        self.pending += pcm
        while len(self.pending) >= audio.FRAME_BYTES:
            frame = self.pending[: audio.FRAME_BYTES]
            self.pending = self.pending[audio.FRAME_BYTES :]
            utterance = self.vad.feed(frame)
            if self.vad.speech_started:
                self.vad.speech_started = False
                self.last_activity = self.loop.time()
                if self.speaking:
                    await self._barge_in()
            if utterance:
                self.last_activity = self.loop.time()
                await self.queue.put(utterance)

    @property
    def speaking(self) -> bool:
        return self.loop.time() < self.playing_until

    async def _barge_in(self) -> None:
        now = self.loop.time()
        heard = " ".join(text for start, text in self.reply_parts if start <= now)
        self.note = (
            f'[The caller interrupted you. Of your last reply they heard only: "{heard}"]'
            if heard
            else "[The caller interrupted you before hearing your last reply.]"
        )
        self.generation += 1
        self.playing_until = now
        await self.t.clear()
        await self.t.send_event({"type": "interrupted"})

    # --- audio out -------------------------------------------------------------

    async def _speak(self, text: str, generation: int) -> None:
        if not text or self.ended or generation != self.generation:
            return
        assert self.agent is not None
        lang = pick_language(text, self.agent.language, self.agent.secondary_language)
        voice = (
            self.agent.secondary_live_voice
            if lang == self.agent.secondary_language and self.agent.secondary_live_voice
            else self.agent.live_voice
            if lang == self.agent.language
            else ""
        )
        caller_locale = self.dialect.locale if self.dialect else None
        if lang.startswith("ar") and caller_locale and caller_locale != lang:
            lang, voice = caller_locale, ""  # that dialect's default voice
        try:
            pcm = await self.rt.tts.synthesize(text, language=lang, voice=voice)
        except Exception:
            log.exception("speech synthesis failed for call %s", self.call_id)
            return
        if generation != self.generation or self.ended:
            return  # interrupted while synthesising
        start = max(self.loop.time(), self.playing_until)
        self.playing_until = start + audio.duration_seconds(pcm)
        self.reply_parts.append((start, text))
        await self.t.send_audio(pcm)

    async def _wait_for_playback(self) -> None:
        # playing_until moves while we wait, so poll rather than wait on one event.
        while self.speaking and not self.ended:  # noqa: ASYNC110
            await asyncio.sleep(0.05)

    # --- turns -----------------------------------------------------------------

    async def _worker(self) -> None:
        assert self.agent is not None
        languages = [self.agent.language]
        if self.agent.secondary_language:
            languages.append(self.agent.secondary_language)
        while not self.ended:
            item = await self.queue.get()
            self.busy = True
            try:
                if item is None:
                    await self._turn(None)
                    continue
                while not self.queue.empty():  # caller kept talking: one turn
                    more = self.queue.get_nowait()
                    if more:
                        item += more
                try:
                    heard = await self.rt.stt.transcribe(item, languages)
                except Exception:
                    log.exception("speech recognition failed for call %s", self.call_id)
                    continue
                if heard.text:
                    await self.t.send_event(
                        {"type": "caller", "text": heard.text, "language": heard.language}
                    )
                    await self._follow_dialect(heard.text)
                    await self._turn(heard.text)
            except Exception:
                log.exception("live turn failed for call %s", self.call_id)
            finally:
                self.busy = False
                self.last_activity = max(self.last_activity, self.loop.time())

    async def _follow_dialect(self, text: str) -> None:
        """Match the caller's Arabic dialect when the agent is set to."""
        agent = self.agent
        if agent is None or not agent.match_dialect or not agent.language.startswith("ar"):
            return
        if not ARABIC.search(text):
            return
        guess = dialects.detect(text)
        if guess.dialect in ("unknown", "msa") or guess.confidence < 0.5:
            return
        if self.dialect is not None and self.dialect.dialect == guess.dialect:
            return
        self.dialect = guess
        await self.t.send_event({"type": "dialect", **guess.as_dict()})

    def _dialect_note(self) -> str | None:
        if self.dialect is None or self.agent is None:
            return None
        if self.dialect.locale == self.agent.language:
            return None
        label = self.dialect.label
        return f"[The caller speaks {label}. Reply in natural spoken {label}.]"

    async def _turn(self, text: str | None) -> None:
        generation = self.generation
        self.reply_parts = []
        splitter = SentenceSplitter()
        sentences: asyncio.Queue[str | None] = asyncio.Queue()
        streamed = False

        async def speaker() -> None:
            while (s := await sentences.get()) is not None:
                await self._speak(s, generation)

        speaker_task = asyncio.create_task(speaker())

        async def on_text(delta: str) -> None:
            nonlocal streamed
            for s in splitter.push(delta):
                streamed = True
                await sentences.put(s)

        note, self.note = self.note, None
        dialect_note = self._dialect_note()
        if dialect_note:
            note = f"{dialect_note} {note}" if note else dialect_note
        async with sessionmaker()() as db:
            call, agent, org = await self._load(db)
            action: Action = await self.rt.engine(org).handle(
                agent, call, text, on_text=on_text, note=note
            )
            await services.record(db, call, action)
            await db.commit()
        for s in splitter.flush():
            streamed = True
            await sentences.put(s)
        if not streamed and action.say:  # fixed platform lines are not streamed
            await sentences.put(action.say)
        await sentences.put(None)
        await speaker_task
        if action.say:
            await self.t.send_event({"type": "agent", "text": action.say})

        if action.hangup or action.transfer_to:
            self.end_reason = action.end_reason
            await self._wait_for_playback()
            await asyncio.sleep(0.3)
            if action.transfer_to:
                await self.t.send_event({"type": "transfer", "to": action.transfer_to})
                await self.t.transfer(action.transfer_to)
            else:
                await self.t.hangup()
            await self.end(action.end_reason or "agent_hangup")

    async def _watchdog(self) -> None:
        idle_after = self.rt.settings.idle_reprompt_seconds
        while not self.ended:
            await asyncio.sleep(0.25)
            now = self.loop.time()
            if self.max_seconds and now - self.started_at > self.max_seconds:
                self.end_reason = "max_duration"
                await self.t.hangup()
                await self.end("max_duration")
                return
            quiet_since = max(self.last_activity, self.playing_until)
            if (
                not self.busy
                and not self.speaking
                and not self.vad.in_speech
                and self.queue.empty()
                and now - quiet_since > idle_after
            ):
                self.last_activity = now
                await self.queue.put(None)

    async def _load(self, db: Any) -> tuple[Call, Agent, Organization]:
        call = await db.get(Call, self.call_id)
        agent = await db.get(Agent, call.agent_id)
        org = await db.get(Organization, call.organization_id)
        return call, agent, org
