"""Python client for the speech and voice-agent APIs.

    from callcraft_client import Client
    client = Client(api_key="cc_live_...", base_url="https://voice.example.com")
    result = client.transcribe("call.wav", word_timestamps=True)
    audio = client.synthesize("هلا والله", voice="ar-SA-ZariyahNeural")

Needs httpx; realtime streaming also needs websockets (>= 13).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any, BinaryIO

import httpx


class ApiError(Exception):
    def __init__(self, status: int, detail: Any) -> None:
        super().__init__(f"{status}: {detail}")
        self.status, self.detail = status, detail


class Client:
    def __init__(
        self,
        api_key: str,
        base_url: str,
        *,
        timeout: float = 120.0,
        http: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.http = http or httpx.Client(base_url=self.base_url, timeout=timeout)
        self.http.headers["Authorization"] = f"Bearer {api_key}"

    def _check(self, r: httpx.Response) -> httpx.Response:
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise ApiError(r.status_code, detail)
        return r

    # --- speech-to-text ---

    def transcribe(
        self,
        audio: str | Path | bytes | BinaryIO,
        *,
        language: str = "auto",
        word_timestamps: bool = False,
    ) -> dict[str, Any]:
        """Transcribe a recording of any length. language: "auto" or locales such as
        "ar-EG,en-US". Returns text, language, dialect, segments, words, credits."""
        if isinstance(audio, str | Path):
            name, data = Path(audio).name, Path(audio).read_bytes()
        elif isinstance(audio, bytes):
            name, data = "audio.wav", audio
        else:
            name, data = getattr(audio, "name", "audio.wav"), audio.read()
        r = self.http.post(
            "/v1/speech/transcriptions",
            files={"file": (Path(str(name)).name, data)},
            data={"language": language, "word_timestamps": str(word_timestamps).lower()},
        )
        return self._check(r).json()  # type: ignore[no-any-return]

    def stream_transcribe(
        self, chunks: Iterable[bytes], *, language: str = "auto"
    ) -> Iterator[dict[str, Any]]:
        """Realtime transcription of 16 kHz mono pcm16 chunks (about 100 ms each).
        Yields events: speech_started, partial, final, and finally done."""
        from websockets.sync.client import connect

        r = self.http.post("/v1/speech/realtime", params={"language": language})
        ticket = self._check(r).json()
        url = self.base_url.replace("http", "ws", 1) + ticket["ws_path"]
        with connect(url) as ws:

            def pump() -> None:
                for chunk in chunks:
                    ws.send(chunk)
                ws.send(json.dumps({"type": "stop"}))

            sender = threading.Thread(target=pump, daemon=True)
            sender.start()
            for message in ws:
                event = json.loads(message)
                yield event
                if event["type"] == "done":
                    break
            sender.join(timeout=5)

    # --- text-to-speech ---

    def synthesize(
        self, text: str, *, voice: str = "", language: str = "", format: str = "wav"
    ) -> bytes:
        r = self.http.post(
            "/v1/speech/synthesis",
            json={"text": text, "voice": voice, "language": language, "format": format},
        )
        return self._check(r).content

    def synthesize_stream(
        self, text: str, *, voice: str = "", language: str = ""
    ) -> Iterator[bytes]:
        """Yield 16 kHz mono pcm16 as each sentence is synthesised."""
        body = {"text": text, "voice": voice, "language": language, "stream": True}
        with self.http.stream("POST", "/v1/speech/synthesis", json=body) as r:
            if r.status_code >= 400:
                r.read()
                self._check(r)
            yield from r.iter_bytes()

    def voices(self) -> list[dict[str, str]]:
        return self._check(self.http.get("/v1/speech/voices")).json()  # type: ignore[no-any-return]

    # --- voice agents and account ---

    def create_agent(self, **agent: Any) -> dict[str, Any]:
        return self._check(self.http.post("/v1/agents", json=agent)).json()  # type: ignore[no-any-return]

    def agents(self) -> list[dict[str, Any]]:
        return self._check(self.http.get("/v1/agents")).json()  # type: ignore[no-any-return]

    def call(self, **body: Any) -> dict[str, Any]:
        """Place an outbound call: agent_id, to, from_number, consent_confirmed, ..."""
        return self._check(self.http.post("/v1/calls", json=body)).json()  # type: ignore[no-any-return]

    def billing(self) -> dict[str, Any]:
        return self._check(self.http.get("/v1/billing")).json()  # type: ignore[no-any-return]
