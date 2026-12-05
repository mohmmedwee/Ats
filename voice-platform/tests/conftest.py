from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from callcraft.config import Settings
from callcraft.llm import FakeLLM
from callcraft.main import create_app

ADMIN = "test-admin-token"
TWILIO_TOKEN = "twilio-test-token"
BASE = "https://voice.test"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        admin_token=ADMIN,
        llm_provider="fake",
        public_base_url=BASE,
        twilio_auth_token=TWILIO_TOKEN,
    )


@pytest.fixture
async def client(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(settings, llm=FakeLLM())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
            yield c


async def make_org(client: httpx.AsyncClient, name: str = "Acme") -> dict[str, str]:
    r = await client.post(
        "/v1/organizations", json={"name": name}, headers={"X-Admin-Token": ADMIN}
    )
    assert r.status_code == 201, r.text
    return r.json()


def auth(org: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {org['api_key']}"}


AGENT = {
    "name": "Ava",
    "company_name": "Bright Smile Dental",
    "greeting": "Thanks for calling. How can I help?",
    "instructions": "Book cleanings and answer questions about the clinic.",
    "knowledge": "Open Monday to Friday, 9am to 5pm.",
    "transfer_number": "+14155550100",
    "extraction_schema": {"patient_name": {"type": "string"}},
}
