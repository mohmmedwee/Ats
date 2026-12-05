"""Public REST API (v1). Authenticated with an organization API key."""

from __future__ import annotations

import hmac
import secrets
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from callcraft import billing, services
from callcraft.auth import current_org, new_api_key
from callcraft.db import get_session
from callcraft.models import Agent, ApiKey, Call, Organization, PhoneNumber
from callcraft.runtime import Runtime, get_runtime
from callcraft.schemas import (
    AgentIn,
    AgentOut,
    CallDetail,
    CallOut,
    OutboundCallIn,
    PhoneNumberIn,
    PhoneNumberOut,
    SessionMessageIn,
    SessionReply,
)

router = APIRouter(prefix="/v1")


# --- Organizations (operator-only bootstrap) -------------------------------------


class OrgIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    plan: str = "starter"


class OrgCreated(BaseModel):
    id: str
    name: str
    plan: str
    api_key: str
    webhook_secret: str


@router.post("/organizations", response_model=OrgCreated, status_code=201)
async def create_org(
    body: OrgIn,
    x_admin_token: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> OrgCreated:
    expected = rt.settings.admin_token
    if not expected or not x_admin_token or not hmac.compare_digest(x_admin_token, expected):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin token required")
    if body.plan not in billing.PLANS:
        raise HTTPException(422, f"plan must be one of {sorted(billing.PLANS)}")
    org = Organization(
        name=body.name, plan=body.plan, webhook_secret=f"whsec_{secrets.token_urlsafe(24)}"
    )
    session.add(org)
    await session.flush()
    full, prefix, digest = new_api_key()
    session.add(ApiKey(organization_id=org.id, prefix=prefix, secret_hash=digest))
    await session.commit()
    return OrgCreated(
        id=org.id, name=org.name, plan=org.plan, api_key=full, webhook_secret=org.webhook_secret
    )


@router.get("/me")
async def me(org: Organization = Depends(current_org)) -> dict[str, object]:
    plan = billing.plan_for(org.plan)
    return {"id": org.id, "name": org.name, "plan": plan.__dict__}


# --- Agents ------------------------------------------------------------------------


async def _agent(session: AsyncSession, org: Organization, agent_id: str) -> Agent:
    agent = await session.get(Agent, agent_id)
    if agent is None or agent.organization_id != org.id:
        raise HTTPException(404, "agent not found")
    return agent


@router.get("/agents", response_model=list[AgentOut])
async def list_agents(
    org: Organization = Depends(current_org), session: AsyncSession = Depends(get_session)
) -> list[Agent]:
    rows = await session.execute(
        select(Agent).where(Agent.organization_id == org.id).order_by(Agent.created_at.desc())
    )
    return list(rows.scalars())


@router.post("/agents", response_model=AgentOut, status_code=201)
async def create_agent(
    body: AgentIn,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> Agent:
    agent = Agent(organization_id=org.id, **body.to_row())
    session.add(agent)
    await session.commit()
    return agent


@router.get("/agents/{agent_id}", response_model=AgentOut)
async def get_agent(
    agent_id: str,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> Agent:
    return await _agent(session, org, agent_id)


@router.put("/agents/{agent_id}", response_model=AgentOut)
async def update_agent(
    agent_id: str,
    body: AgentIn,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> Agent:
    agent = await _agent(session, org, agent_id)
    for key, value in body.to_row().items():
        setattr(agent, key, value)
    await session.commit()
    await session.refresh(agent)
    return agent


@router.delete("/agents/{agent_id}", status_code=204)
async def delete_agent(
    agent_id: str,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> None:
    agent = await _agent(session, org, agent_id)
    in_use = await session.scalar(
        select(func.count()).select_from(Call).where(Call.agent_id == agent.id)
    )
    if in_use:
        raise HTTPException(409, "agent has call history; keep it or reassign numbers instead")
    numbers = await session.execute(select(PhoneNumber).where(PhoneNumber.agent_id == agent.id))
    for number in numbers.scalars():
        number.agent_id = None
    await session.delete(agent)
    await session.commit()


# --- Phone numbers -----------------------------------------------------------------


@router.get("/phone-numbers", response_model=list[PhoneNumberOut])
async def list_numbers(
    org: Organization = Depends(current_org), session: AsyncSession = Depends(get_session)
) -> list[PhoneNumber]:
    rows = await session.execute(select(PhoneNumber).where(PhoneNumber.organization_id == org.id))
    return list(rows.scalars())


@router.post("/phone-numbers", response_model=PhoneNumberOut, status_code=201)
async def add_number(
    body: PhoneNumberIn,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> PhoneNumber:
    """Register a number you own at Twilio. Point its Voice webhook at
    {PUBLIC_BASE_URL}/telephony/twilio/inbound and its status callback at
    {PUBLIC_BASE_URL}/telephony/twilio/status."""
    if body.agent_id:
        await _agent(session, org, body.agent_id)
    if await session.scalar(select(PhoneNumber).where(PhoneNumber.e164 == body.e164)):
        raise HTTPException(409, "number already registered")
    number = PhoneNumber(organization_id=org.id, e164=body.e164, agent_id=body.agent_id)
    session.add(number)
    await session.commit()
    return number


@router.put("/phone-numbers/{number_id}", response_model=PhoneNumberOut)
async def assign_number(
    number_id: str,
    body: PhoneNumberIn,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> PhoneNumber:
    number = await session.get(PhoneNumber, number_id)
    if number is None or number.organization_id != org.id:
        raise HTTPException(404, "number not found")
    if body.e164 != number.e164:
        raise HTTPException(422, "the number itself cannot change; register a new one")
    if body.agent_id:
        await _agent(session, org, body.agent_id)
    number.agent_id = body.agent_id
    await session.commit()
    return number


# --- Calls -------------------------------------------------------------------------


@router.get("/calls", response_model=list[CallOut])
async def list_calls(
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
    agent_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[Call]:
    q = select(Call).where(Call.organization_id == org.id)
    if agent_id:
        q = q.where(Call.agent_id == agent_id)
    rows = await session.execute(q.order_by(Call.created_at.desc()).limit(limit))
    return list(rows.scalars())


@router.get("/calls/{call_id}", response_model=CallDetail)
async def get_call(
    call_id: str,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> Call:
    call = (
        await session.execute(
            select(Call).options(selectinload(Call.turns)).where(Call.id == call_id)
        )
    ).scalar_one_or_none()
    if call is None or call.organization_id != org.id:
        raise HTTPException(404, "call not found")
    return call


@router.post("/calls", response_model=CallOut, status_code=201)
async def place_call(
    body: OutboundCallIn,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> Call:
    """Place an outbound call. The agent speaks first once the call is answered."""
    if not body.consent_confirmed:
        raise HTTPException(422, "consent_confirmed must be true to place AI voice calls")
    local = datetime.now(ZoneInfo(body.recipient_timezone))
    if not 8 <= local.hour < 21:
        raise HTTPException(422, "outside permitted calling hours (08:00-21:00 recipient time)")
    agent = await _agent(session, org, body.agent_id)
    owned = await session.scalar(
        select(PhoneNumber).where(
            PhoneNumber.e164 == body.from_number, PhoneNumber.organization_id == org.id
        )
    )
    if owned is None:
        raise HTTPException(422, "from_number must be a number registered to your organization")
    if not rt.twilio.configured:
        raise HTTPException(503, "telephony is not configured on this deployment")

    call = Call(
        organization_id=org.id,
        agent_id=agent.id,
        direction="outbound",
        from_number=body.from_number,
        to_number=body.to,
        context=body.context,
        status="queued",
    )
    session.add(call)
    await session.commit()
    base = rt.settings.public_base_url.rstrip("/")
    try:
        call.provider_sid = await rt.twilio.create_call(
            to=body.to,
            from_=body.from_number,
            answer_url=f"{base}/telephony/twilio/outbound/{call.id}",
            status_url=f"{base}/telephony/twilio/status",
            record=agent.record_calls,
        )
        call.status = "initiated"
    except Exception as exc:
        call.status = "failed"
        call.end_reason = "provider_error"
        await session.commit()
        raise HTTPException(502, "the telephony provider rejected the call") from exc
    await session.commit()
    return call


# --- Web test sessions (the dashboard's "talk to your agent" console) --------------


@router.post("/agents/{agent_id}/sessions", response_model=SessionReply, status_code=201)
async def start_session(
    agent_id: str,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> SessionReply:
    agent = await _agent(session, org, agent_id)
    call = Call(
        organization_id=org.id,
        agent_id=agent.id,
        direction="web",
        status="in-progress",
        answered_at=datetime.now(UTC),
    )
    session.add(call)
    await session.flush()
    action = rt.engine(org).start(agent, call)
    await services.record(session, call, action)
    await session.commit()
    return SessionReply(call_id=call.id, reply=action.say, ended=False)


@router.post("/sessions/{call_id}/messages", response_model=SessionReply)
async def session_message(
    call_id: str,
    body: SessionMessageIn,
    background: BackgroundTasks,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> SessionReply:
    call = await session.get(Call, call_id)
    if call is None or call.organization_id != org.id or call.direction != "web":
        raise HTTPException(404, "session not found")
    if call.ended_at is not None:
        raise HTTPException(409, "session has ended")
    agent = await _agent(session, org, call.agent_id)
    action = await rt.engine(org).handle(agent, call, body.text)
    await services.record(session, call, action)
    ended = action.hangup or action.transfer_to is not None
    if ended:
        await services.finalize(session, call, org)
        background.add_task(services.after_call, rt, call.id)
    await session.commit()
    return SessionReply(
        call_id=call.id, reply=action.say, ended=ended, transferred_to=action.transfer_to
    )


@router.post("/sessions/{call_id}/end", response_model=CallOut)
async def end_session(
    call_id: str,
    background: BackgroundTasks,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> Call:
    call = await session.get(Call, call_id)
    if call is None or call.organization_id != org.id or call.direction != "web":
        raise HTTPException(404, "session not found")
    if await services.finalize(session, call, org):
        call.end_reason = call.end_reason or "ended_by_tester"
        background.add_task(services.after_call, rt, call.id)
    await session.commit()
    return call


# --- Usage -------------------------------------------------------------------------


@router.get("/usage")
async def usage(
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
    days: int = Query(default=30, ge=1, le=366),
) -> dict[str, object]:
    since = datetime.now(UTC) - timedelta(days=days)
    rows = (
        await session.execute(
            select(Call.agent_id, func.count(), func.coalesce(func.sum(Call.duration_seconds), 0))
            .where(
                Call.organization_id == org.id, Call.direction != "web", Call.created_at >= since
            )
            .group_by(Call.agent_id)
        )
    ).all()
    total_seconds = sum(int(r[2]) for r in rows)
    plan = billing.plan_for(org.plan)
    return {
        "since": since.isoformat(),
        "plan": plan.key,
        "calls": sum(int(r[1]) for r in rows),
        "minutes": round(total_seconds / 60, 1),
        "by_agent": [
            {"agent_id": r[0], "calls": int(r[1]), "minutes": round(int(r[2]) / 60, 1)}
            for r in rows
        ],
        "estimate": billing.period_invoice_cents(total_seconds, plan),
    }
