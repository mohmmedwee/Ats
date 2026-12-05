"""ASGI entrypoint: uvicorn callcraft.main:app"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from callcraft import billing, db, privacy
from callcraft.config import Settings, get_settings
from callcraft.llm import LLM, build_llm
from callcraft.routers import api, live, public, speech, telephony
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
            retention = rt.spawn(privacy.retention_loop(rt))
            yield
            # Let in-flight work (call finalisation, post-call analysis) finish before
            # the database closes; cancel whatever is still running after a grace period.
            retention.cancel()
            pending = [t for t in rt._background if t is not retention]
            if pending:
                _done, stuck = await asyncio.wait(pending, timeout=10)
                for task in stuck:
                    task.cancel()
            await asyncio.gather(*rt._background, return_exceptions=True)
        await db.dispose()

    app = FastAPI(title="Callcraft Voice Agent Platform", version="0.3.0", lifespan=lifespan)
    app.state.demo_calls = {}  # call_id -> max seconds, for public demo sessions
    app.include_router(api.router)
    app.include_router(live.router)
    app.include_router(public.router)
    app.include_router(speech.router)
    app.include_router(telephony.router)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/prices")
    async def prices() -> dict[str, object]:
        return billing.price_list()

    @app.exception_handler(billing.InsufficientCredit)
    async def no_credit(request: Request, exc: billing.InsufficientCredit) -> JSONResponse:
        return JSONResponse(
            status_code=402,
            content={"detail": "your credit balance is used up; top up to continue"},
        )

    @app.get("/", include_in_schema=False)
    async def website() -> FileResponse:
        return FileResponse(STATIC / "site.html")

    @app.get("/app", include_in_schema=False)
    async def dashboard() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    return app


app = create_app()
