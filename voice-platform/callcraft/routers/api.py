"""Public REST API (v1). Authenticated with an organization API key."""

from __future__ import annotations

import hmac
import secrets
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    status,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from callcraft import billing, privacy, services
from callcraft.auth import current_org, new_api_key
from callcraft.db import get_session
from callcraft.models import (
    Agent,
    ApiKey,
    AuditEvent,
    Call,
    CreditGrant,
    Organization,
    PhoneNumber,
)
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
from callcraft.templates import TEMPLATES

router = APIRouter(prefix="/v1")


# --- Organizations (operator-only bootstrap) -------------------------------------


class OrgIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    plan: str = "free"


class OrgCreated(BaseModel):
    id: str
    name: str
    plan: str
    api_key: str
    webhook_secret: str


def _require_admin(rt: Runtime, token: str | None) -> None:
    expected = rt.settings.admin_token
    if not expected or not token or not hmac.compare_digest(token, expected):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admin token required")


@router.post("/organizations", response_model=OrgCreated, status_code=201)
async def create_org(
    body: OrgIn,
    x_admin_token: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> OrgCreated:
    _require_admin(rt, x_admin_token)
    if body.plan not in billing.PLANS:
        raise HTTPException(422, f"plan must be one of {sorted(billing.PLANS)}")
    plan = billing.PLANS[body.plan]
    org = Organization(
        name=body.name,
        plan=body.plan,
        billing_mode="invoice" if plan.invoiced else "prepaid",
        webhook_secret=f"whsec_{secrets.token_urlsafe(24)}",
    )
    session.add(org)
    await session.flush()
    if rt.settings.free_credits > 0:
        await billing.grant(session, org, rt.settings.free_credits, source="free")
    full, prefix, digest = new_api_key()
    session.add(ApiKey(organization_id=org.id, prefix=prefix, secret_hash=digest))
    await privacy.audit(
        session, org.id, "admin", "organization.created", org.id, {"plan": body.plan}
    )
    await session.commit()
    return OrgCreated(
        id=org.id, name=org.name, plan=org.plan, api_key=full, webhook_secret=org.webhook_secret
    )


class TopUpIn(BaseModel):
    """Record a payment. With `plan`, the pack's credits and price apply and the
    organization moves to that plan; otherwise give `credits` (and what was paid)."""

    plan: str | None = None
    credits: int | None = Field(default=None, gt=0, le=1_000_000_000)
    amount_sar: float = Field(default=0, ge=0)
    reference: str = Field(default="", max_length=120)
    source: str = Field(default="topup", pattern="^(topup|adjustment)$")


@router.post("/organizations/{org_id}/credits", status_code=201)
async def top_up(
    org_id: str,
    body: TopUpIn,
    x_admin_token: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> dict[str, object]:
    """Operator endpoint, called by the payment integration once a payment clears."""
    _require_admin(rt, x_admin_token)
    org = await session.get(Organization, org_id)
    if org is None:
        raise HTTPException(404, "organization not found")
    credits, amount = body.credits, body.amount_sar
    if body.plan is not None:
        pack = billing.PLANS.get(body.plan)
        if pack is None or pack.invoiced or pack.price_sar == 0:
            raise HTTPException(422, "plan must be a paid credit pack")
        credits, amount = pack.credits, pack.price_sar
        org.plan = pack.key
    if not credits:
        raise HTTPException(422, "give a plan or a number of credits")
    row = await billing.grant(
        session,
        org,
        credits,
        source=body.source,
        amount_halalas=round(amount * 100),
        reference=body.reference,
    )
    await privacy.audit(
        session,
        org.id,
        "admin",
        "credits.granted",
        org.id,
        {"credits": credits, "amount_sar": amount, "reference": body.reference},
    )
    await session.commit()
    return {
        "grant_id": row.id,
        "credits": credits,
        "expires_at": row.expires_at.isoformat(),
        "balance": await billing.balance(session, org),
    }


class BillingModeIn(BaseModel):
    plan: str | None = None
    billing_mode: str | None = Field(default=None, pattern="^(prepaid|invoice)$")


@router.put("/organizations/{org_id}/billing")
async def set_billing(
    org_id: str,
    body: BillingModeIn,
    x_admin_token: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> dict[str, str]:
    """Operator endpoint: move an organization to a plan or to invoiced billing."""
    _require_admin(rt, x_admin_token)
    org = await session.get(Organization, org_id)
    if org is None:
        raise HTTPException(404, "organization not found")
    if body.plan is not None:
        if body.plan not in billing.PLANS:
            raise HTTPException(422, f"plan must be one of {sorted(billing.PLANS)}")
        org.plan = body.plan
    if body.billing_mode is not None:
        org.billing_mode = body.billing_mode
    await privacy.audit(
        session, org.id, "admin", "billing.changed", org.id, body.model_dump(exclude_none=True)
    )
    await session.commit()
    return {"plan": org.plan, "billing_mode": org.billing_mode}


@router.get("/me")
async def me(
    org: Organization = Depends(current_org), session: AsyncSession = Depends(get_session)
) -> dict[str, object]:
    plan = billing.plan_for(org.plan)
    return {
        "id": org.id,
        "name": org.name,
        "plan": asdict(plan),
        "billing_mode": org.billing_mode,
        "credit_balance": await billing.balance(session, org),
    }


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
    request: Request,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> Agent:
    agent = Agent(organization_id=org.id, **body.to_row())
    session.add(agent)
    await session.flush()
    await privacy.audit(
        session, org.id, _actor(request), "agent.created", agent.id, {"name": agent.name}
    )
    await session.commit()
    return agent


class FromTemplateIn(BaseModel):
    template: str
    company_name: str | None = Field(default=None, max_length=200)
    name: str | None = Field(default=None, max_length=200)


@router.post("/agents/from-template", response_model=AgentOut, status_code=201)
async def create_agent_from_template(
    body: FromTemplateIn,
    request: Request,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> Agent:
    """Create an agent from a use-case template (see GET /public/templates), then edit
    its knowledge to match the business."""
    tpl = TEMPLATES.get(body.template)
    if tpl is None:
        raise HTTPException(422, f"template must be one of {sorted(TEMPLATES)}")
    fields = {**tpl.agent, **body.model_dump(exclude_none=True, exclude={"template"})}
    agent = Agent(organization_id=org.id, **AgentIn(**fields).to_row())
    session.add(agent)
    await session.flush()
    await privacy.audit(
        session,
        org.id,
        _actor(request),
        "agent.created",
        agent.id,
        {"name": agent.name, "template": tpl.key},
    )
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
    request: Request,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> Agent:
    agent = await _agent(session, org, agent_id)
    changed = [k for k, v in body.to_row().items() if getattr(agent, k) != v]
    for key, value in body.to_row().items():
        setattr(agent, key, value)
    await privacy.audit(
        session, org.id, _actor(request), "agent.updated", agent.id, {"fields": changed}
    )
    await session.commit()
    await session.refresh(agent)
    return agent


@router.delete("/agents/{agent_id}", status_code=204)
async def delete_agent(
    agent_id: str,
    request: Request,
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
    await privacy.audit(session, org.id, _actor(request), "agent.deleted", agent_id)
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
    request: Request,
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
    await session.flush()
    await privacy.audit(
        session,
        org.id,
        _actor(request),
        "phone_number.added",
        number.id,
        {"e164": number.e164, "agent_id": number.agent_id},
    )
    await session.commit()
    return number


@router.put("/phone-numbers/{number_id}", response_model=PhoneNumberOut)
async def assign_number(
    number_id: str,
    body: PhoneNumberIn,
    request: Request,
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
    await privacy.audit(
        session,
        org.id,
        _actor(request),
        "phone_number.assigned",
        number.id,
        {"agent_id": body.agent_id},
    )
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
    request: Request,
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
    await billing.require_credit(session, org)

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
    await session.flush()
    await privacy.audit(
        session,
        org.id,
        _actor(request),
        "call.placed",
        call.id,
        {"to": body.to, "consent_confirmed": True, "recipient_timezone": body.recipient_timezone},
    )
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
        metered=False,  # the text test console is free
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
            select(
                Call.agent_id,
                func.count(),
                func.coalesce(func.sum(Call.duration_seconds), 0),
                func.coalesce(func.sum(Call.credits_used), 0),
            )
            .where(Call.organization_id == org.id, Call.created_at >= since)
            .group_by(Call.agent_id)
        )
    ).all()
    products = await billing.usage_summary(session, org, since)
    return {
        "since": since.isoformat(),
        "plan": org.plan,
        "calls": sum(int(r[1]) for r in rows),
        "minutes": round(sum(int(r[2]) for r in rows) / 60, 1),
        "by_agent": [
            {
                "agent_id": r[0],
                "calls": int(r[1]),
                "minutes": round(int(r[2]) / 60, 1),
                "credits": int(r[3]),
            }
            for r in rows
        ],
        "by_product": products,
        "credits": sum(int(p["credits"]) for p in products),  # type: ignore[call-overload]
    }


@router.get("/billing")
async def billing_overview(
    org: Organization = Depends(current_org), session: AsyncSession = Depends(get_session)
) -> dict[str, object]:
    """Balance, active credit grants, and the price list."""
    grants = (
        await session.execute(
            select(CreditGrant)
            .where(CreditGrant.organization_id == org.id)
            .order_by(CreditGrant.created_at.desc())
            .limit(50)
        )
    ).scalars()
    return {
        "plan": org.plan,
        "billing_mode": org.billing_mode,
        "balance": await billing.balance(session, org),
        "overdraft": org.credit_overdraft,
        "grants": [
            {
                "id": g.id,
                "source": g.source,
                "credits": g.credits,
                "remaining": g.remaining,
                "amount_sar": g.amount_halalas / 100,
                "reference": g.reference,
                "created_at": g.created_at.isoformat(),
                "expires_at": g.expires_at.isoformat(),
            }
            for g in grants
        ],
        "prices": billing.price_list(),
    }


# --- Organization settings, API keys, audit log (enterprise) -----------------------


def _actor(request: Request) -> str:
    return getattr(request.state, "actor", "unknown")


class OrgSettings(BaseModel):
    retention_days: int = Field(ge=0, le=3650, description="0 keeps transcripts forever")
    redact_pii: bool = Field(description="Mask phone numbers, emails, IDs in stored transcripts")


@router.get("/organization/settings", response_model=OrgSettings)
async def get_org_settings(org: Organization = Depends(current_org)) -> OrgSettings:
    return OrgSettings(retention_days=org.retention_days, redact_pii=org.redact_pii)


@router.put("/organization/settings", response_model=OrgSettings)
async def put_org_settings(
    body: OrgSettings,
    request: Request,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> OrgSettings:
    org = await session.merge(org)
    before = {"retention_days": org.retention_days, "redact_pii": org.redact_pii}
    org.retention_days, org.redact_pii = body.retention_days, body.redact_pii
    await privacy.audit(
        session,
        org.id,
        _actor(request),
        "organization.settings_updated",
        org.id,
        {"before": before, "after": body.model_dump()},
    )
    await session.commit()
    return body


class KeyOut(BaseModel):
    id: str
    name: str
    prefix: str
    created_at: datetime
    revoked_at: datetime | None


class KeyCreated(KeyOut):
    api_key: str


class KeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)


@router.get("/api-keys", response_model=list[KeyOut])
async def list_keys(
    org: Organization = Depends(current_org), session: AsyncSession = Depends(get_session)
) -> list[KeyOut]:
    rows = await session.execute(
        select(ApiKey).where(ApiKey.organization_id == org.id).order_by(ApiKey.created_at)
    )
    return [
        KeyOut(
            id=k.id, name=k.name, prefix=k.prefix, created_at=k.created_at, revoked_at=k.revoked_at
        )
        for k in rows.scalars()
    ]


@router.post("/api-keys", response_model=KeyCreated, status_code=201)
async def create_key(
    body: KeyIn,
    request: Request,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> KeyCreated:
    full, prefix, digest = new_api_key()
    key = ApiKey(organization_id=org.id, name=body.name, prefix=prefix, secret_hash=digest)
    session.add(key)
    await session.flush()
    await privacy.audit(
        session, org.id, _actor(request), "api_key.created", key.id, {"name": body.name}
    )
    await session.commit()
    return KeyCreated(
        id=key.id,
        name=key.name,
        prefix=prefix,
        created_at=key.created_at,
        revoked_at=None,
        api_key=full,
    )


@router.delete("/api-keys/{key_id}", status_code=204)
async def revoke_key(
    key_id: str,
    request: Request,
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
) -> None:
    key = await session.get(ApiKey, key_id)
    if key is None or key.organization_id != org.id:
        raise HTTPException(404, "key not found")
    if key.id == _actor(request):
        raise HTTPException(409, "you cannot revoke the key you are using")
    key.revoked_at = key.revoked_at or datetime.now(UTC)
    await privacy.audit(session, org.id, _actor(request), "api_key.revoked", key.id)
    await session.commit()


class AuditOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    actor: str
    action: str
    target: str
    detail: dict[str, Any]
    created_at: datetime


@router.get("/audit-events", response_model=list[AuditOut])
async def audit_events(
    org: Organization = Depends(current_org),
    session: AsyncSession = Depends(get_session),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[AuditEvent]:
    rows = await session.execute(
        select(AuditEvent)
        .where(AuditEvent.organization_id == org.id)
        .order_by(AuditEvent.id.desc())
        .limit(limit)
    )
    return list(rows.scalars())
