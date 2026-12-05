from __future__ import annotations

import asyncio

import httpx

from callcraft.telephony import twilio
from tests.conftest import AGENT, BASE, TWILIO_TOKEN, auth, make_org


def signed(path: str, params: dict[str, str]) -> dict[str, object]:
    sig = twilio.compute_signature(TWILIO_TOKEN, BASE + path, params)
    return {"data": params, "headers": {"X-Twilio-Signature": sig}}


async def test_org_creation_requires_admin_token(client: httpx.AsyncClient) -> None:
    r = await client.post("/v1/organizations", json={"name": "x"})
    assert r.status_code == 403
    r = await client.post(
        "/v1/organizations", json={"name": "x"}, headers={"X-Admin-Token": "wrong"}
    )
    assert r.status_code == 403


async def test_api_key_required(client: httpx.AsyncClient) -> None:
    assert (await client.get("/v1/agents")).status_code == 401
    bad = {"Authorization": "Bearer cc_live_deadbeef_nope"}
    assert (await client.get("/v1/agents", headers=bad)).status_code == 401


async def test_agent_crud_and_tenant_isolation(client: httpx.AsyncClient) -> None:
    acme, other = await make_org(client), await make_org(client, "Other")
    r = await client.post("/v1/agents", json=AGENT, headers=auth(acme))
    assert r.status_code == 201, r.text
    agent_id = r.json()["id"]

    assert (await client.get(f"/v1/agents/{agent_id}", headers=auth(other))).status_code == 404
    assert (await client.get("/v1/agents", headers=auth(other))).json() == []

    r = await client.put(f"/v1/agents/{agent_id}", json={**AGENT, "name": "Bo"}, headers=auth(acme))
    assert r.json()["name"] == "Bo"
    assert (await client.delete(f"/v1/agents/{agent_id}", headers=auth(acme))).status_code == 204


async def test_agent_validation(client: httpx.AsyncClient) -> None:
    org = await make_org(client)
    bad_tool = {
        **AGENT,
        "tools": [
            {
                "name": "end_call",
                "description": "x",
                "url": "https://x.test",
                "input_schema": {"type": "object"},
            }
        ],
    }
    assert (await client.post("/v1/agents", json=bad_tool, headers=auth(org))).status_code == 422
    bad_num = {**AGENT, "transfer_number": "555-0100"}
    assert (await client.post("/v1/agents", json=bad_num, headers=auth(org))).status_code == 422


async def test_web_session_runs_engine_and_analysis(client: httpx.AsyncClient) -> None:
    org = await make_org(client)
    agent_id = (await client.post("/v1/agents", json=AGENT, headers=auth(org))).json()["id"]

    r = await client.post(f"/v1/agents/{agent_id}/sessions", headers=auth(org))
    assert r.status_code == 201
    call_id = r.json()["call_id"]
    assert "AI assistant" in r.json()["reply"]

    r = await client.post(
        f"/v1/sessions/{call_id}/messages", json={"text": "Are you open?"}, headers=auth(org)
    )
    assert not r.json()["ended"]
    r = await client.post(
        f"/v1/sessions/{call_id}/messages", json={"text": "great, goodbye"}, headers=auth(org)
    )
    assert r.json()["ended"]

    await asyncio.sleep(0.05)
    detail = (await client.get(f"/v1/calls/{call_id}", headers=auth(org))).json()
    assert detail["status"] == "completed" and detail["credits_used"] == 0
    assert [t["role"] for t in detail["turns"]][:3] == ["agent", "caller", "agent"]
    assert detail["summary"] and detail["extracted"]["patient_name"] is None
    r = await client.post(
        f"/v1/sessions/{call_id}/messages", json={"text": "hi"}, headers=auth(org)
    )
    assert r.status_code == 409


async def test_inbound_phone_call_end_to_end(client: httpx.AsyncClient) -> None:
    org = await make_org(client)
    agent_id = (await client.post("/v1/agents", json=AGENT, headers=auth(org))).json()["id"]
    r = await client.post(
        "/v1/phone-numbers", json={"e164": "+15550002222", "agent_id": agent_id}, headers=auth(org)
    )
    assert r.status_code == 201

    params = {"CallSid": "CA1", "From": "+15550001111", "To": "+15550002222"}
    # Unsigned requests are rejected.
    assert (await client.post("/telephony/twilio/inbound", data=params)).status_code == 403

    r = await client.post(
        "/telephony/twilio/inbound", **signed("/telephony/twilio/inbound", params)
    )
    assert r.status_code == 200 and "<Gather" in r.text and "AI assistant" in r.text
    call_id = (await client.get("/v1/calls", headers=auth(org))).json()[0]["id"]

    path = f"/telephony/twilio/gather/{call_id}"
    said = {**params, "SpeechResult": "Do you take walk-ins?"}
    r = await client.post(path, **signed(path, said))
    assert "Do you take walk-ins?" in r.text and "<Gather" in r.text
    said = {**params, "SpeechResult": "can I speak to a human"}
    r = await client.post(path, **signed(path, said))
    assert "<Dial>+14155550100</Dial>" in r.text

    status = {**params, "CallStatus": "completed", "CallDuration": "125"}
    r = await client.post("/telephony/twilio/status", **signed("/telephony/twilio/status", status))
    assert r.status_code == 204
    await asyncio.sleep(0.05)
    call = (await client.get(f"/v1/calls/{call_id}", headers=auth(org))).json()
    assert call["duration_seconds"] == 125 and call["credits_used"] == 1146
    assert call["end_reason"] == "transferred"

    usage = (await client.get("/v1/usage", headers=auth(org))).json()
    assert usage["calls"] == 1 and usage["credits"] == 1146
    assert usage["by_product"][0]["product"] == "phone_minute"


async def test_unknown_number_is_rejected_politely(client: httpx.AsyncClient) -> None:
    params = {"CallSid": "CA9", "From": "+15550001111", "To": "+15559999999"}
    r = await client.post(
        "/telephony/twilio/inbound", **signed("/telephony/twilio/inbound", params)
    )
    assert "not in service" in r.text and "<Hangup/>" in r.text


async def test_outbound_call_guards(client: httpx.AsyncClient) -> None:
    org = await make_org(client)
    agent_id = (await client.post("/v1/agents", json=AGENT, headers=auth(org))).json()["id"]
    body = {
        "agent_id": agent_id,
        "to": "+15550003333",
        "from_number": "+15550002222",
        "recipient_timezone": "Pacific/Kiritimati",
        "consent_confirmed": False,
    }
    r = await client.post("/v1/calls", json=body, headers=auth(org))
    assert r.status_code == 422 and "consent" in r.text
    r = await client.post(
        "/v1/calls", json={**body, "recipient_timezone": "Mars/Base"}, headers=auth(org)
    )
    assert r.status_code == 422
