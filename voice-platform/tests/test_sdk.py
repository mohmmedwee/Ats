"""The Python SDK against a real server on a local port."""

from __future__ import annotations

import socket
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import uvicorn

from callcraft import audio
from callcraft.config import Settings
from callcraft.llm import FakeLLM
from callcraft.main import create_app
from callcraft.speech import FakeSTT
from tests.conftest import ADMIN

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))
from callcraft_client import ApiError, Client


@pytest.fixture
def server(tmp_path: Path) -> Iterator[str]:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'sdk.db'}",
        admin_token=ADMIN,
        llm_provider="fake",
        secret_key="k" * 32,
    )
    app = create_app(settings, llm=FakeLLM(), stt=FakeSTT(["بدي احجز موعد هلق"] * 20))
    srv = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield base
    srv.should_exit = True
    thread.join(timeout=10)


def test_python_sdk_end_to_end(server: str) -> None:
    org = httpx.post(
        f"{server}/v1/organizations", json={"name": "SDK"}, headers={"X-Admin-Token": ADMIN}
    ).json()
    client = Client(api_key=org["api_key"], base_url=server)

    wav = audio.to_wav(audio.tone(1.0, 300, 8000))
    result = client.transcribe(wav, word_timestamps=True)
    assert "text" in result and result["duration_seconds"] == 1.0

    out = client.synthesize("مرحبا، كيف حالك؟")
    assert out[:4] == b"RIFF"
    streamed = b"".join(client.synthesize_stream("Hello. How are you?"))
    assert len(streamed) > 0
    assert client.voices()

    speech = audio.tone(1.2, 300, 8000) + audio.silence(1.0)
    chunks = [speech[i : i + 3200] for i in range(0, len(speech), 3200)]
    events = list(client.stream_transcribe(chunks, language="ar-JO,en-US"))
    finals = [e for e in events if e["type"] == "final"]
    assert events[-1]["type"] == "done" and finals
    assert finals[-1]["dialect"]["dialect"] == "levantine"

    with pytest.raises(ApiError) as err:
        Client(api_key="cc_live_bad_key", base_url=server).voices()
    assert err.value.status == 401
    assert client.billing()["balance"] < 5_000
