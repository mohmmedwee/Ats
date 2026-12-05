"""Unauthenticated endpoints behind the public website."""

from __future__ import annotations

import time
from collections import defaultdict, deque

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.ext.asyncio import AsyncSession

from callcraft import billing
from callcraft.db import get_session
from callcraft.models import Agent, Lead
from callcraft.routers.live import LiveTicket, open_web_call
from callcraft.runtime import Runtime, get_runtime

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
lead_limiter = RateLimiter(limit=5, window_seconds=3600)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.get("/config")
async def config(rt: Runtime = Depends(get_runtime)) -> dict[str, object]:
    return {
        "brand": rt.settings.brand_name,
        "demo_available": bool(rt.settings.demo_agent_id),
        "demo_max_seconds": rt.settings.demo_max_seconds,
        "plans": [p.__dict__ for p in billing.PLANS.values()],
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
    ticket = await open_web_call(session, rt, agent)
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
