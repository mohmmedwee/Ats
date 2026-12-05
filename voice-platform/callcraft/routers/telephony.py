"""Twilio webhooks. Every request is signature-checked against the public URL."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from callcraft import billing, services, tokens
from callcraft.db import get_session
from callcraft.engine import Action
from callcraft.models import Agent, Call, Organization, PhoneNumber
from callcraft.runtime import Runtime, get_runtime
from callcraft.telephony import twilio

router = APIRouter(prefix="/telephony/twilio")
log = logging.getLogger("callcraft.telephony")

XML = "application/xml"


async def twilio_params(request: Request, rt: Runtime = Depends(get_runtime)) -> dict[str, str]:
    form = await request.form()
    params = {k: str(v) for k, v in form.items()}
    token = rt.settings.twilio_auth_token
    if not token:
        if rt.settings.is_production:
            raise HTTPException(403, "telephony not configured")
        return params  # local development without Twilio credentials
    url = rt.settings.public_base_url.rstrip("/") + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    if not twilio.is_valid_request(token, url, params, request.headers.get("X-Twilio-Signature")):
        raise HTTPException(403, "invalid Twilio signature")
    return params


def _live_twiml(rt: Runtime, call: Call) -> Response:
    base = rt.settings.public_base_url.rstrip("/")
    ws_url = base.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    token = tokens.make(rt.secret, call.id, ttl_seconds=120)
    body = twilio.stream(f"{ws_url}/telephony/twilio/media", token)
    return Response(content=body, media_type=XML)


def _twiml(rt: Runtime, agent: Agent, call: Call, action: Action) -> Response:
    default_voice = "Polly.Hala-Neural" if agent.language.startswith("ar") else ""
    voice = agent.voice or default_voice or rt.settings.twilio_voice
    lang = agent.language
    if action.transfer_to:
        body = twilio.transfer(action.say, action.transfer_to, voice=voice, language=lang)
    elif action.hangup:
        body = twilio.hangup(action.say, voice=voice, language=lang)
    else:
        url = f"{rt.settings.public_base_url.rstrip('/')}/telephony/twilio/gather/{call.id}"
        body = twilio.gather(action.say, url, voice=voice, language=lang)
    return Response(content=body, media_type=XML)


def _reject(text: str) -> Response:
    return Response(
        content=twilio.hangup(text, voice="Polly.Joanna-Neural", language="en-US"), media_type=XML
    )


async def _maybe_record(rt: Runtime, agent: Agent, call: Call) -> None:
    if (
        agent.record_calls
        and call.direction == "inbound"
        and rt.twilio.configured
        and call.provider_sid
    ):
        try:
            await rt.twilio.start_recording(
                call.provider_sid,
                f"{rt.settings.public_base_url.rstrip('/')}/telephony/twilio/recording/{call.id}",
            )
        except Exception:
            log.warning("could not start recording for %s", call.id)


@router.post("/inbound")
async def inbound(
    params: dict[str, str] = Depends(twilio_params),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> Response:
    number = await session.scalar(select(PhoneNumber).where(PhoneNumber.e164 == params.get("To")))
    if number is None or number.agent_id is None:
        return _reject("Sorry, this number is not in service.")
    agent = await session.get(Agent, number.agent_id)
    org = await session.get(Organization, number.organization_id)
    if agent is None or org is None:
        return _reject("Sorry, this number is not in service.")

    call = await session.scalar(select(Call).where(Call.provider_sid == params.get("CallSid")))
    if call is None:
        try:
            await billing.require_credit(session, org)
        except billing.InsufficientCredit:
            log.warning("rejecting inbound call for %s: no credit", org.id)
            return _reject("Sorry, this line is not available right now. Please try again later.")
        call = Call(
            organization_id=org.id,
            agent_id=agent.id,
            direction="inbound",
            from_number=params.get("From", ""),
            to_number=params.get("To", ""),
            provider_sid=params.get("CallSid"),
            status="in-progress",
            answered_at=datetime.now(UTC),
        )
        session.add(call)
        await session.flush()
    if rt.live_enabled(agent.voice_mode):
        await session.commit()
        await _maybe_record(rt, agent, call)
        return _live_twiml(rt, call)
    action = rt.engine(org).start(agent, call)
    await services.record(session, call, action)
    await session.commit()
    await _maybe_record(rt, agent, call)
    return _twiml(rt, agent, call, action)


async def _load(session: AsyncSession, call_id: str) -> tuple[Call, Agent, Organization]:
    call = await session.get(Call, call_id)
    if call is None:
        raise HTTPException(404, "call not found")
    agent = await session.get(Agent, call.agent_id)
    org = await session.get(Organization, call.organization_id)
    if agent is None or org is None:
        raise HTTPException(404, "call not found")
    return call, agent, org


@router.post("/outbound/{call_id}")
async def outbound_answered(
    call_id: str,
    params: dict[str, str] = Depends(twilio_params),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> Response:
    call, agent, org = await _load(session, call_id)
    if params.get("CallSid") and call.provider_sid and params["CallSid"] != call.provider_sid:
        raise HTTPException(403, "call mismatch")
    call.status = "in-progress"
    call.answered_at = call.answered_at or datetime.now(UTC)
    if rt.live_enabled(agent.voice_mode):
        await session.commit()
        return _live_twiml(rt, call)
    action = rt.engine(org).start(agent, call)
    await services.record(session, call, action)
    await session.commit()
    return _twiml(rt, agent, call, action)


@router.post("/gather/{call_id}")
async def gathered(
    call_id: str,
    params: dict[str, str] = Depends(twilio_params),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> Response:
    call, agent, org = await _load(session, call_id)
    if params.get("CallSid") and call.provider_sid and params["CallSid"] != call.provider_sid:
        raise HTTPException(403, "call mismatch")
    if call.ended_at is not None:
        return _reject("")
    action = await rt.engine(org).handle(agent, call, params.get("SpeechResult"))
    await services.record(session, call, action)
    await session.commit()
    return _twiml(rt, agent, call, action)


@router.post("/status")
async def status_callback(
    background: BackgroundTasks,
    params: dict[str, str] = Depends(twilio_params),
    session: AsyncSession = Depends(get_session),
    rt: Runtime = Depends(get_runtime),
) -> Response:
    call = await session.scalar(select(Call).where(Call.provider_sid == params.get("CallSid")))
    if call is None:
        return Response(status_code=204)
    status = params.get("CallStatus", "")
    if status == "in-progress" and call.answered_at is None:
        call.answered_at = datetime.now(UTC)
    if status in services.TERMINAL:
        org = await session.get(Organization, call.organization_id)
        assert org is not None
        duration = int(params.get("CallDuration") or 0)
        if await services.finalize(session, call, org, status=status, duration_seconds=duration):
            background.add_task(services.after_call, rt, call.id)
    elif call.ended_at is None:
        call.status = status or call.status
    await session.commit()
    return Response(status_code=204)


@router.post("/recording/{call_id}")
async def recording_callback(
    call_id: str,
    params: dict[str, str] = Depends(twilio_params),
    session: AsyncSession = Depends(get_session),
) -> Response:
    call = await session.get(Call, call_id)
    if call is not None and params.get("RecordingUrl"):
        call.recording_url = params["RecordingUrl"]
        await session.commit()
    return Response(status_code=204)
