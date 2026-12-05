"""Process-wide services, created once in the app lifespan."""

from __future__ import annotations

from dataclasses import dataclass

import httpx
from fastapi import Request

from callcraft.config import Settings
from callcraft.engine import ConversationEngine
from callcraft.llm import LLM
from callcraft.models import Organization
from callcraft.telephony.twilio import TwilioClient


@dataclass
class Runtime:
    settings: Settings
    llm: LLM
    http: httpx.AsyncClient
    twilio: TwilioClient

    def engine(self, org: Organization) -> ConversationEngine:
        return ConversationEngine(self.llm, self.settings, self.http, org.webhook_secret)


def get_runtime(request: Request) -> Runtime:
    return request.app.state.runtime  # type: ignore[no-any-return]
