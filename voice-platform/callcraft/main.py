"""ASGI entrypoint: uvicorn callcraft.main:app"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.responses import FileResponse

from callcraft import billing, db
from callcraft.config import Settings, get_settings
from callcraft.llm import LLM, build_llm
from callcraft.routers import api, telephony
from callcraft.runtime import Runtime
from callcraft.telephony.twilio import TwilioClient

STATIC = Path(__file__).parent / "static"


def create_app(settings: Settings | None = None, llm: LLM | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(level=logging.INFO)
        db.init_engine(settings.database_url)
        await db.create_all()
        async with httpx.AsyncClient() as http:
            app.state.runtime = Runtime(
                settings=settings,
                llm=llm or build_llm(settings),
                http=http,
                twilio=TwilioClient(settings.twilio_account_sid, settings.twilio_auth_token, http),
            )
            yield
        await db.dispose()

    app = FastAPI(title="Callcraft Voice Agent Platform", version="0.1.0", lifespan=lifespan)
    app.include_router(api.router)
    app.include_router(telephony.router)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/plans")
    async def plans() -> list[dict[str, object]]:
        return [p.__dict__ for p in billing.PLANS.values()]

    @app.get("/", include_in_schema=False)
    async def dashboard() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    return app


app = create_app()
