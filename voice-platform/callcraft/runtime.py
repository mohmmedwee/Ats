"""Process-wide services, created once in the app lifespan."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import Request

from callcraft.config import Settings
from callcraft.engine import ConversationEngine
from callcraft.llm import LLM
from callcraft.models import Organization
from callcraft.speech import STT, TTS
from callcraft.telephony.twilio import TwilioClient


@dataclass
class Runtime:
    settings: Settings
    llm: LLM
    http: httpx.AsyncClient
    twilio: TwilioClient
    stt: STT
    tts: TTS
    secret: str
    _background: set[asyncio.Task[Any]] = field(default_factory=set)

    def spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """Run work after a response without letting the task be garbage-collected."""
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def finish(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Run cleanup that must complete even if the calling handler is cancelled
        (e.g. the caller's connection drops)."""
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(self.spawn(coro))

    def live_enabled(self, agent_voice_mode: str) -> bool:
        if agent_voice_mode == "live":
            return True
        if agent_voice_mode == "turn":
            return False
        return self.settings.stt_provider != "fake" and self.settings.tts_provider != "fake"

    def engine(self, org: Organization) -> ConversationEngine:
        return ConversationEngine(self.llm, self.settings, self.http, org.webhook_secret)


def get_runtime(request: Request) -> Runtime:
    return request.app.state.runtime  # type: ignore[no-any-return]
