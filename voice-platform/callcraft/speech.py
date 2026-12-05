"""Speech-to-text and text-to-speech providers for the live channel.

- azure: Azure AI Speech REST. Broad Arabic dialect coverage for both directions
  (ar-SA, ar-AE, ar-EG, ar-JO, ar-KW, ar-QA, ar-MA ... and en-*).
- openai_compatible: any self-hosted speech server exposing
  /v1/audio/transcriptions and /v1/audio/speech (Whisper- and TTS-serving stacks
  commonly do). This is the sovereign / on-premises option.
- fake: offline, deterministic; used by tests and demos without credentials.
All providers take and return 16 kHz pcm16.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Protocol
from xml.sax.saxutils import escape, quoteattr

import httpx

from callcraft import audio
from callcraft.config import Settings

ARABIC = re.compile(r"[؀-ۿ]")

# Default neural voices per locale (Azure names). Agents may override.
AZURE_VOICES = {
    "ar-SA": "ar-SA-ZariyahNeural",
    "ar-AE": "ar-AE-FatimaNeural",
    "ar-EG": "ar-EG-SalmaNeural",
    "ar-JO": "ar-JO-SanaNeural",
    "ar-KW": "ar-KW-NouraNeural",
    "ar-QA": "ar-QA-AmalNeural",
    "ar-BH": "ar-BH-LailaNeural",
    "ar-OM": "ar-OM-AyshaNeural",
    "ar-MA": "ar-MA-MounaNeural",
    "en-US": "en-US-AvaNeural",
    "en-GB": "en-GB-SoniaNeural",
}


@dataclass
class Transcript:
    text: str
    language: str
    confidence: float = 0.0


class STT(Protocol):
    async def transcribe(self, pcm: bytes, languages: list[str]) -> Transcript: ...


class TTS(Protocol):
    async def synthesize(self, text: str, *, language: str, voice: str) -> bytes: ...


def pick_language(text: str, primary: str, secondary: str | None) -> str:
    """Speak Arabic text with an Arabic voice and Latin text with the other one."""
    if not secondary:
        return primary
    is_ar = bool(ARABIC.search(text))
    for lang in (primary, secondary):
        if lang.startswith("ar") == is_ar:
            return lang
    return primary


class FakeSTT:
    """Returns a fixed line per utterance, so offline demos and tests are deterministic."""

    def __init__(self, script: list[str] | None = None) -> None:
        self.script = list(script or [])

    async def transcribe(self, pcm: bytes, languages: list[str]) -> Transcript:
        if self.script:
            return Transcript(self.script.pop(0), languages[0], 1.0)
        secs = audio.duration_seconds(pcm)
        return Transcript(f"(you spoke for {secs:.1f} seconds)", languages[0], 1.0)


class FakeTTS:
    """A short tone per sentence: proves the audio path without a speech vendor."""

    async def synthesize(self, text: str, *, language: str, voice: str) -> bytes:
        secs = min(3.0, 0.2 + 0.03 * len(text))
        return audio.tone(secs, 523.0 if language.startswith("ar") else 440.0, 3000)


class AzureSTT:
    def __init__(self, key: str, region: str, http: httpx.AsyncClient) -> None:
        self.key, self.region, self.http = key, region, http

    async def _one(self, wav: bytes, language: str) -> Transcript:
        url = (
            f"https://{self.region}.stt.speech.microsoft.com/speech/recognition/"
            "conversation/cognitiveservices/v1"
        )
        resp = await self.http.post(
            url,
            params={"language": language, "format": "detailed"},
            content=wav,
            headers={
                "Ocp-Apim-Subscription-Key": self.key,
                "Content-Type": "audio/wav; codecs=audio/pcm; samplerate=16000",
                "Accept": "application/json",
            },
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("RecognitionStatus") != "Success" or not data.get("NBest"):
            return Transcript("", language, 0.0)
        best = data["NBest"][0]
        return Transcript(
            best.get("Display", "").strip(), language, float(best.get("Confidence", 0))
        )

    async def transcribe(self, pcm: bytes, languages: list[str]) -> Transcript:
        wav = audio.to_wav(pcm)
        # Bilingual agents: recognise in both languages at once, keep the surer one.
        results = await asyncio.gather(*(self._one(wav, lang) for lang in languages))
        return max(results, key=lambda r: (bool(r.text), r.confidence))


class AzureTTS:
    def __init__(self, key: str, region: str, http: httpx.AsyncClient) -> None:
        self.key, self.region, self.http = key, region, http

    async def synthesize(self, text: str, *, language: str, voice: str) -> bytes:
        voice = voice or AZURE_VOICES.get(language) or AZURE_VOICES["en-US"]
        ssml = (
            f"<speak version='1.0' xml:lang={quoteattr(language)}>"
            f"<voice name={quoteattr(voice)}>{escape(text)}</voice></speak>"
        )
        resp = await self.http.post(
            f"https://{self.region}.tts.speech.microsoft.com/cognitiveservices/v1",
            content=ssml.encode(),
            headers={
                "Ocp-Apim-Subscription-Key": self.key,
                "Content-Type": "application/ssml+xml",
                "X-Microsoft-OutputFormat": "raw-16khz-16bit-mono-pcm",
                "User-Agent": "callcraft",
            },
            timeout=15,
        )
        resp.raise_for_status()
        return resp.content


class OpenAICompatibleSTT:
    """Self-hosted Whisper-style server: POST {base}/audio/transcriptions."""

    def __init__(self, base_url: str, api_key: str, model: str, http: httpx.AsyncClient) -> None:
        self.base, self.key, self.model, self.http = base_url.rstrip("/"), api_key, model, http

    async def transcribe(self, pcm: bytes, languages: list[str]) -> Transcript:
        data = {"model": self.model, "response_format": "json"}
        if len(languages) == 1:  # let the model detect the language when bilingual
            data["language"] = languages[0].split("-")[0]
        resp = await self.http.post(
            f"{self.base}/audio/transcriptions",
            data=data,
            files={"file": ("audio.wav", audio.to_wav(pcm), "audio/wav")},
            headers={"Authorization": f"Bearer {self.key}"} if self.key else {},
            timeout=20,
        )
        resp.raise_for_status()
        text = str(resp.json().get("text", "")).strip()
        lang = (
            next((x for x in languages if x.startswith("ar")), languages[0])
            if ARABIC.search(text)
            else languages[-1]
            if len(languages) > 1
            else languages[0]
        )
        return Transcript(text, lang, 1.0 if text else 0.0)


class OpenAICompatibleTTS:
    """Self-hosted TTS server: POST {base}/audio/speech returning raw pcm16."""

    def __init__(
        self, base_url: str, api_key: str, model: str, rate: int, http: httpx.AsyncClient
    ) -> None:
        self.base, self.key, self.model, self.http = base_url.rstrip("/"), api_key, model, http
        self.rate = rate

    async def synthesize(self, text: str, *, language: str, voice: str) -> bytes:
        resp = await self.http.post(
            f"{self.base}/audio/speech",
            json={
                "model": self.model,
                "input": text,
                "voice": voice or "default",
                "response_format": "pcm",
            },
            headers={"Authorization": f"Bearer {self.key}"} if self.key else {},
            timeout=30,
        )
        resp.raise_for_status()
        import numpy as np

        samples = np.frombuffer(resp.content, dtype=np.int16)
        return audio.resample(samples, self.rate, audio.RATE).tobytes()


def build_speech(settings: Settings, http: httpx.AsyncClient) -> tuple[STT, TTS]:
    stt: STT
    tts: TTS
    match settings.stt_provider:
        case "azure":
            stt = AzureSTT(settings.azure_speech_key, settings.azure_speech_region, http)
        case "openai_compatible":
            stt = OpenAICompatibleSTT(
                settings.speech_base_url, settings.speech_api_key, settings.stt_model, http
            )
        case _:
            stt = FakeSTT()
    match settings.tts_provider:
        case "azure":
            tts = AzureTTS(settings.azure_speech_key, settings.azure_speech_region, http)
        case "openai_compatible":
            tts = OpenAICompatibleTTS(
                settings.speech_base_url,
                settings.speech_api_key,
                settings.tts_model,
                settings.tts_sample_rate,
                http,
            )
        case _:
            tts = FakeTTS()
    return stt, tts
