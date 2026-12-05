from __future__ import annotations

import httpx

from callcraft.schemas import AgentIn
from callcraft.templates import TEMPLATES
from tests.conftest import auth, make_org


def test_every_template_is_a_valid_agent_and_discloses_ai() -> None:
    assert len(TEMPLATES) == 6
    for tpl in TEMPLATES.values():
        AgentIn(**tpl.agent)
        first = tpl.sample[0]
        assert first[0] == "agent" and ("ذكي" in first[1] or "AI" in first[1])


async def test_public_templates_carry_live_dialect_labels(client: httpx.AsyncClient) -> None:
    cases = {c["key"]: c for c in (await client.get("/public/templates")).json()}
    assert set(cases) == set(TEMPLATES)
    dialect_of = {
        key: next(
            line["dialect"]["dialect"]
            for line in c["sample"]
            if line["role"] == "caller" and line.get("dialect", {}).get("confidence", 0) >= 0.5
        )
        for key, c in cases.items()
    }
    assert dialect_of == {
        "clinic": "saudi",
        "real_estate": "gulf",
        "bank": "saudi",
        "government": "msa",
        "delivery": "egyptian",
        "hospitality": "levantine",
    }
    assert cases["clinic"]["title"]["ar"] == "استقبال العيادة"


async def test_create_agent_from_template(client: httpx.AsyncClient) -> None:
    org = await make_org(client)
    r = await client.post(
        "/v1/agents/from-template",
        json={"template": "delivery", "company_name": "Fast Box"},
        headers=auth(org),
    )
    assert r.status_code == 201, r.text
    agent = r.json()
    assert agent["language"] == "ar-EG" and agent["company_name"] == "Fast Box"
    assert agent["extraction_schema"]["order_number"] == {"type": "string"}
    bad = await client.post(
        "/v1/agents/from-template", json={"template": "nope"}, headers=auth(org)
    )
    assert bad.status_code == 422
    events = (await client.get("/v1/audit-events", headers=auth(org))).json()
    assert any(e["detail"].get("template") == "delivery" for e in events)
