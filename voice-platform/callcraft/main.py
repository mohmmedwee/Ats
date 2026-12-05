"""ASGI entrypoint: uvicorn callcraft.main:app"""

from __future__ import annotations

import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from callcraft import billing, db, privacy
from callcraft.config import Settings, get_settings
from callcraft.llm import LLM, build_llm
from callcraft.routers import api, live, public, telephony
from callcraft.runtime import Runtime
from callcraft.speech import STT, TTS, build_speech
from callcraft.telephony.twilio import TwilioClient

STATIC = Path(__file__).parent / "static"


def create_app(
    settings: Settings | None = None,
    llm: LLM | None = None,
    stt: STT | None = None,
    tts: TTS | None = None,
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(level=logging.INFO)
        db.init_engine(settings.database_url)
        await db.create_all()
        async with httpx.AsyncClient() as http:
            default_stt, default_tts = build_speech(settings, http)
            rt = Runtime(
                settings=settings,
                llm=llm or build_llm(settings),
                http=http,
                twilio=TwilioClient(settings.twilio_account_sid, settings.twilio_auth_token, http),
                stt=stt or default_stt,
                tts=tts or default_tts,
                # Without a configured key, live tokens stay valid until restart only.
                secret=settings.secret_key or secrets.token_urlsafe(32),
            )
            app.state.runtime = rt
            rt.spawn(privacy.retention_loop(rt))
            yield
            for task in list(rt._background):
                task.cancel()
        await db.dispose()

    app = FastAPI(title="Callcraft Voice Agent Platform", version="0.2.0", lifespan=lifespan)
    app.state.demo_calls = {}  # call_id -> max seconds, for public demo sessions
    app.include_router(api.router)
    app.include_router(live.router)
    app.include_router(public.router)
    app.include_router(telephony.router)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/plans")
    async def plans() -> list[dict[str, object]]:
        return [p.__dict__ for p in billing.PLANS.values()]

    @app.get("/", include_in_schema=False)
    async def website() -> FileResponse:
        return FileResponse(STATIC / "site.html")

    @app.get("/app", include_in_schema=False)
    async def dashboard() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    return app


app = create_app()
