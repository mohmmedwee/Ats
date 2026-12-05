from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx

from callcraft import db, privacy
from callcraft.llm import OpenAICompatibleLLM, _to_chat_messages
from callcraft.models import Call, Turn
from tests.conftest import AGENT, auth, make_org


def test_redaction_masks_numbers_emails_ibans_in_both_scripts() -> None:
    text = (
        "رقمي ٠٥٥١٢٣٤٥٦٧ and +966 55 123 4567, mail sam@example.com, SA03 8000 0000 6080 1016 7519"
    )
    out = privacy.redact(text)
    assert "٠٥٥١٢٣٤٥٦٧" not in out and "4567" not in out
    assert "[email]" in out and "[iban]" in out
    assert privacy.redact("Tuesday at 3pm, room 12") == "Tuesday at 3pm, room 12"


async def test_keys_settings_and_audit_log(client: httpx.AsyncClient) -> None:
    org = await make_org(client)
    h = auth(org)
    agent = (await client.post("/v1/agents", json=AGENT, headers=h)).json()

    r = await client.post("/v1/api-keys", json={"name": "ci"}, headers=h)
    assert r.status_code == 201
    new = r.json()
    h2 = {"Authorization": f"Bearer {new['api_key']}"}
    assert (await client.get("/v1/agents", headers=h2)).status_code == 200
    keys = (await client.get("/v1/api-keys", headers=h)).json()
    assert len(keys) == 2 and all("api_key" not in k for k in keys)
    me_id = next(k["id"] for k in keys if k["id"] != new["id"])
    assert (await client.delete(f"/v1/api-keys/{me_id}", headers=h)).status_code == 409
    assert (await client.delete(f"/v1/api-keys/{new['id']}", headers=h)).status_code == 204
    assert (await client.get("/v1/agents", headers=h2)).status_code == 401

    r = await client.put(
        "/v1/organization/settings", json={"retention_days": 30, "redact_pii": True}, headers=h
    )
    assert r.json() == {"retention_days": 30, "redact_pii": True}

    actions = [e["action"] for e in (await client.get("/v1/audit-events", headers=h)).json()]
    assert actions[:4] == [
        "organization.settings_updated",
        "api_key.revoked",
        "api_key.created",
        "agent.created",
    ]
    assert actions[-1] == "organization.created"

    # With redaction on, stored transcripts are masked.
    sid = (await client.post(f"/v1/agents/{agent['id']}/sessions", headers=h)).json()["call_id"]
    await client.post(
        f"/v1/sessions/{sid}/messages", json={"text": "call me on 0551234567"}, headers=h
    )
    turns = (await client.get(f"/v1/calls/{sid}", headers=h)).json()["turns"]
    assert all("0551234567" not in t["text"] for t in turns)


async def test_retention_purges_old_transcripts(client: httpx.AsyncClient) -> None:
    org = await make_org(client)
    h = auth(org)
    agent = (await client.post("/v1/agents", json=AGENT, headers=h)).json()
    sid = (await client.post(f"/v1/agents/{agent['id']}/sessions", headers=h)).json()["call_id"]
    await client.post(f"/v1/sessions/{sid}/end", headers=h)
    await client.put(
        "/v1/organization/settings", json={"retention_days": 7, "redact_pii": False}, headers=h
    )

    assert await privacy.apply_retention() == 0  # nothing old enough yet
    await privacy.apply_retention(now=datetime.now(UTC) + timedelta(days=8))
    async with db.sessionmaker()() as s:
        call = await s.get(Call, sid)
        assert call is not None and call.summary is None and call.duration_seconds >= 0
        from sqlalchemy import select

        assert (await s.execute(select(Turn).where(Turn.call_id == sid))).first() is None


async def test_public_site_endpoints(client: httpx.AsyncClient) -> None:
    cfg = (await client.get("/public/config")).json()
    assert (
        cfg["brand"] == "Callcraft"
        and not cfg["demo_available"]
        and cfg["prices"]["currency"] == "SAR"
    )
    assert (await client.post("/public/demo/live")).status_code == 404
    lead = {"name": "سارة", "email": "sara@example.com", "company": "Clinic", "locale": "ar"}
    assert (await client.post("/public/leads", json=lead)).status_code == 201
    assert (await client.post("/public/leads", json={**lead, "email": "nope"})).status_code == 422
    for path in ("/", "/app"):
        r = await client.get(path)
        assert r.status_code == 200 and "<html" in r.text


def test_history_converts_to_chat_completions_shape() -> None:
    history = [
        {"role": "user", "content": "[connected]"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "One moment."},
                {"type": "tool_use", "id": "t1", "name": "book", "input": {"day": "Tue"}},
            ],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "booked"}],
        },
    ]
    out = _to_chat_messages("sys", history)
    assert out[0] == {"role": "system", "content": "sys"}
    assert out[2]["tool_calls"][0]["function"]["name"] == "book"
    assert out[3] == {"role": "tool", "tool_call_id": "t1", "content": "booked"}


async def test_self_hosted_llm_parses_tool_calls() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": "حاضر.",
                            "tool_calls": [
                                {
                                    "id": "c1",
                                    "type": "function",
                                    "function": {
                                        "name": "end_call",
                                        "arguments": '{"reason": "done"}',
                                    },
                                }
                            ],
                        }
                    }
                ]
            },
        )

    llm = OpenAICompatibleLLM(
        "http://llm.local/v1", "", httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    res = await llm.respond(
        system="s",
        messages=[{"role": "user", "content": "x"}],
        tools=[{"name": "end_call", "description": "", "input_schema": {"type": "object"}}],
        model="local-arabic",
        effort="low",
    )
    assert res.text == "حاضر." and res.tool_calls[0].input == {"reason": "done"}
