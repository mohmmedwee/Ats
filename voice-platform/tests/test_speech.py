from __future__ import annotations

import io
import json
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from callcraft import audio, billing, dialects
from callcraft.config import Settings
from callcraft.db import sessionmaker
from callcraft.llm import FakeLLM
from callcraft.main import create_app
from callcraft.models import CreditGrant, Organization
from callcraft.speech import FakeSTT, split_for_speech
from tests.conftest import ADMIN, AGENT, auth, make_org

SPEECH = audio.tone(0.6, 300, 8000) + audio.silence(1.0)


def wav_file(pcm: bytes, rate: int = audio.RATE, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


# --- dialects -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "dialect"),
    [
        ("أبغى أحجز موعد الحين", "saudi"),
        ("عايز أحجز ميعاد النهارده لو سمحت", "egyptian"),
        ("بدي احجز موعد هلق", "levantine"),
        ("شلونك، اكو موعد باجر؟", "iraqi"),
        ("بغيت نحجز موعد دابا واش ممكن", "maghrebi"),
        ("هل يمكنني حجز موعد من فضلك", "msa"),
        ("مرحبا", "unknown"),
        ("I would like to book", "unknown"),
    ],
)
def test_dialect_detection(text: str, dialect: str) -> None:
    assert dialects.detect(text).dialect == dialect


def test_dialect_normalisation_handles_diacritics_and_prefixes() -> None:
    assert dialects.detect("وَعَايِزْ أَحْجِزْ").dialect == "egyptian"
    assert dialects.detect("وكده تمام").dialect == "egyptian"


def test_audio_helpers_decode_wav_and_split_long_audio() -> None:
    stereo = audio.tone(1.0) * 1  # mono samples
    import numpy as np

    samples = np.frombuffer(stereo, dtype=np.int16)
    interleaved = np.repeat(samples, 2).tobytes()
    pcm = audio.from_wav(
        wav_file(
            audio.resample(
                np.frombuffer(interleaved, dtype=np.int16), audio.RATE, 44_100
            ).tobytes(),
            44_100,
            2,
        )
    )
    assert abs(audio.duration_seconds(pcm) - 1.0) < 0.05
    with pytest.raises(audio.UnsupportedAudio):
        audio.from_wav(b"RIFF....WAVEjunk")
    long = (audio.tone(1.0) + audio.silence(0.2)) * 60  # 72 seconds
    chunks = audio.split_long(long)
    assert len(chunks) == 3 and b"".join(chunks) == long
    assert all(audio.duration_seconds(c) <= 30 for c in chunks)


def test_split_for_speech() -> None:
    assert split_for_speech("Hello there. How are you? أهلاً وسهلاً.") == [
        "Hello there.",
        "How are you?",
        "أهلاً وسهلاً.",
    ]
    assert all(len(p) <= 400 for p in split_for_speech("word " * 300))


# --- credits --------------------------------------------------------------------------


async def test_credit_ledger_spends_soonest_expiring_first_and_carries_overdraft(
    client: httpx.AsyncClient,
) -> None:
    org = await make_org(client)
    r = await client.get("/v1/billing", headers=auth(org))
    assert r.json()["balance"] == 5_000 and r.json()["prices"]["currency"] == "SAR"

    async with sessionmaker()() as db:
        o = await db.get(Organization, org["id"])
        assert o is not None
        soon = await billing.grant(db, o, 1_000, source="adjustment", valid_days=10)
        expired = await billing.grant(db, o, 9_999, source="adjustment")
        expired.expires_at = datetime.now(UTC) - timedelta(days=1)
        await db.flush()
        assert await billing.balance(db, o) == 6_000
        await billing.charge(db, o, "phone_minute", 2)  # 1,100 credits
        await db.flush()
        assert soon.remaining == 0 and await billing.balance(db, o) == 4_900
        await billing.charge(db, o, "phone_minute", 10)  # 5,500: 600 short
        assert o.credit_overdraft == 600 and await billing.balance(db, o) == -600
        with pytest.raises(billing.InsufficientCredit):
            await billing.require_credit(db, o)
        await db.commit()

    # Calls and speech are refused at zero balance with 402.
    r = await client.post("/v1/speech/synthesis", json={"text": "hello"}, headers=auth(org))
    assert r.status_code == 402

    # A paid pack settles the overdraft first and moves the plan.
    r = await client.post(
        f"/v1/organizations/{org['id']}/credits",
        json={"plan": "starter", "reference": "pay_123"},
        headers={"X-Admin-Token": ADMIN},
    )
    assert r.status_code == 201 and r.json()["balance"] == 100_000 - 600
    assert (
        await client.post(f"/v1/organizations/{org['id']}/credits", json={"credits": 5}, headers={})
    ).status_code == 403
    me = (await client.get("/v1/me", headers=auth(org))).json()
    assert me["plan"]["key"] == "starter" and me["credit_balance"] == 99_400

    async with sessionmaker()() as db:
        grants = (
            await db.execute(
                CreditGrant.__table__.select().where(CreditGrant.organization_id == org["id"])
            )
        ).all()
        assert any(g.amount_halalas == 9_900 for g in grants)


async def test_invoiced_organizations_are_metered_but_never_refused(
    client: httpx.AsyncClient,
) -> None:
    org = await make_org(client)
    r = await client.put(
        f"/v1/organizations/{org['id']}/billing",
        json={"plan": "enterprise", "billing_mode": "invoice"},
        headers={"X-Admin-Token": ADMIN},
    )
    assert r.json() == {"plan": "enterprise", "billing_mode": "invoice"}
    async with sessionmaker()() as db:
        o = await db.get(Organization, org["id"])
        assert o is not None
        await billing.charge(db, o, "phone_minute", 100)
        await billing.require_credit(db, o)  # does not raise
        assert await billing.balance(db, o) == 5_000
        await db.commit()
    usage = (await client.get("/v1/usage", headers=auth(org))).json()
    assert usage["credits"] == 55_000


# --- speech APIs ----------------------------------------------------------------------


async def test_batch_transcription_with_word_timestamps_and_dialect(
    client: httpx.AsyncClient,
) -> None:
    org = await make_org(client)
    long = (audio.tone(1.0, 300, 8000) + audio.silence(0.3)) * 50  # 65 seconds
    r = await client.post(
        "/v1/speech/transcriptions",
        files={"file": ("call.wav", wav_file(long), "audio/wav")},
        data={"language": "ar-EG,en-US", "word_timestamps": "true"},
        headers=auth(org),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["segments"]) == 3 and body["duration_seconds"] == 65.0
    assert body["words"] and body["words"][-1]["end"] > 60
    assert body["credits"] == 17  # 65/60 * 15 rounded up
    assert body["dialect"] is None  # the fake recogniser answers in English

    bad = await client.post(
        "/v1/speech/transcriptions",
        files={"file": ("x.wav", b"not audio at all", "audio/wav")},
        headers=auth(org),
    )
    assert bad.status_code == 415
    usage = (await client.get("/v1/usage", headers=auth(org))).json()
    assert usage["by_product"] == [
        {
            "product": "stt_batch",
            "unit": "audio minute",
            "requests": 1,
            "quantity": pytest.approx(1.083, abs=0.001),
            "credits": 17,
            "sar": 0.02,
        }
    ]


async def test_synthesis_wav_pcm_and_stream(client: httpx.AsyncClient) -> None:
    org = await make_org(client)
    text = "أهلاً وسهلاً. كيف أقدر أساعدك اليوم؟"
    r = await client.post("/v1/speech/synthesis", json={"text": text}, headers=auth(org))
    assert r.status_code == 200 and r.content[:4] == b"RIFF"
    assert r.headers["content-type"] == "audio/wav"
    r = await client.post(
        "/v1/speech/synthesis",
        json={"text": text, "stream": True, "voice": "ar-EG-SalmaNeural"},
        headers=auth(org),
    )
    assert r.status_code == 200 and r.headers["x-sample-rate"] == "16000"
    assert len(r.content) > 0 and len(r.content) % 2 == 0
    voices = (await client.get("/v1/speech/voices", headers=auth(org))).json()
    assert voices and "id" in voices[0]
    billing_view = (await client.get("/v1/billing", headers=auth(org))).json()
    assert billing_view["balance"] == 5_000 - 2 * 8  # 35 chars -> 7 credits, twice


# --- realtime and playground ----------------------------------------------------------


@pytest.fixture
def speech_app(tmp_path: Path):  # type: ignore[no-untyped-def]
    stt = FakeSTT(["عايز أحجز ميعاد", "عايز أحجز ميعاد النهارده"])
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'speech.db'}",
        admin_token=ADMIN,
        llm_provider="fake",
        secret_key="s" * 32,
    )
    app = create_app(settings, llm=FakeLLM(), stt=stt)
    with TestClient(app) as client:
        org = client.post(
            "/v1/organizations", json={"name": "Acme"}, headers={"X-Admin-Token": ADMIN}
        ).json()
        yield client, {"Authorization": f"Bearer {org['api_key']}"}


def events_until(ws: Any, kind: str) -> list[dict[str, Any]]:
    seen = []
    for _ in range(100):
        event = json.loads(ws.receive_text())
        seen.append(event)
        if event["type"] == kind:
            return seen
    raise AssertionError(f"no {kind}")


def test_realtime_transcription_sends_partials_and_finals(speech_app: Any) -> None:
    client, h = speech_app
    ticket = client.post("/v1/speech/realtime?language=ar-EG", headers=h).json()
    with client.websocket_connect(ticket["ws_path"]) as ws:
        assert json.loads(ws.receive_text())["type"] == "ready"
        speech = audio.tone(1.8, 300, 8000) + audio.silence(1.0)
        for i in range(0, len(speech), 3200):  # 100 ms chunks
            ws.send_bytes(speech[i : i + 3200])
        seen = events_until(ws, "final")
        ws.send_text(json.dumps({"type": "stop"}))
        done = events_until(ws, "done")[-1]
    kinds = [e["type"] for e in seen]
    assert kinds[0] == "speech_started" and "partial" in kinds
    final = seen[-1]
    assert final["text"] == "عايز أحجز ميعاد النهارده"
    assert final["dialect"]["dialect"] == "egyptian" and final["end"] > final["start"]
    assert done["audio_seconds"] == pytest.approx(2.8, abs=0.05)
    usage = client.get("/v1/usage", headers=h).json()
    assert usage["by_product"][0]["product"] == "stt_realtime"
    assert usage["by_product"][0]["credits"] == 2  # 2.8 s at 25 credits/min

    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/v1/speech/realtime/ws?token=bad") as ws,
    ):
        ws.receive_text()


def test_live_call_token_cannot_open_transcription_socket(speech_app: Any) -> None:
    client, h = speech_app
    agent = client.post("/v1/agents", json=AGENT, headers=h).json()
    live = client.post(f"/v1/agents/{agent['id']}/live", headers=h).json()
    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(f"/v1/speech/realtime/ws?token={live['token']}") as ws,
    ):
        ws.receive_text()


def test_playground_requires_consent_and_limits_input(speech_app: Any) -> None:
    client, _h = speech_app
    clip = {"file": ("clip.wav", wav_file(SPEECH), "audio/wav")}
    assert client.post("/public/playground/transcribe", files=clip).status_code == 422
    r = client.post("/public/playground/transcribe", files=clip, data={"consent": "true"})
    assert r.status_code == 200 and r.json()["dialect"]["dialect"] == "egyptian"
    too_long = {"file": ("l.wav", wav_file(audio.silence(61)), "audio/wav")}
    assert (
        client.post(
            "/public/playground/transcribe", files=too_long, data={"consent": "true"}
        ).status_code
        == 413
    )
    r = client.post("/public/playground/synthesize", json={"text": "مرحبا بك"})
    assert r.status_code == 200 and r.content[:4] == b"RIFF"
    assert client.post("/public/playground/synthesize", json={"text": "x" * 301}).status_code == 413
    assert client.post("/public/playground/realtime").status_code == 422
    ticket = client.post("/public/playground/realtime?consent=true").json()
    assert ticket["ws_path"].startswith("/v1/speech/realtime/ws")
    assert client.get("/public/voices").status_code == 200
