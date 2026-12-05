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
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Protocol
from xml.sax.saxutils import escape, quoteattr

import httpx

from callcraft import audio
from callcraft.config import Settings

ARABIC = re.compile(r"[؀-ۿ]")

# Default neural voice per locale (Azure names). Agents may override.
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
    "ar-IQ": "ar-IQ-RanaNeural",
    "ar-LB": "ar-LB-LaylaNeural",
    "ar-SY": "ar-SY-AmanyNeural",
    "en-US": "en-US-AvaNeural",
    "en-GB": "en-GB-SoniaNeural",
}

# The voice catalog offered through the speech API: (voice id, locale, gender).
AZURE_CATALOG: list[tuple[str, str, str]] = [
    ("ar-SA-ZariyahNeural", "ar-SA", "female"),
    ("ar-SA-HamedNeural", "ar-SA", "male"),
    ("ar-AE-FatimaNeural", "ar-AE", "female"),
    ("ar-AE-HamdanNeural", "ar-AE", "male"),
    ("ar-KW-NouraNeural", "ar-KW", "female"),
    ("ar-KW-FahedNeural", "ar-KW", "male"),
    ("ar-QA-AmalNeural", "ar-QA", "female"),
    ("ar-QA-MoazNeural", "ar-QA", "male"),
    ("ar-BH-LailaNeural", "ar-BH", "female"),
    ("ar-BH-AliNeural", "ar-BH", "male"),
    ("ar-OM-AyshaNeural", "ar-OM", "female"),
    ("ar-OM-AbdullahNeural", "ar-OM", "male"),
    ("ar-EG-SalmaNeural", "ar-EG", "female"),
    ("ar-EG-ShakirNeural", "ar-EG", "male"),
    ("ar-JO-SanaNeural", "ar-JO", "female"),
    ("ar-JO-TaimNeural", "ar-JO", "male"),
    ("ar-LB-LaylaNeural", "ar-LB", "female"),
    ("ar-LB-RamiNeural", "ar-LB", "male"),
    ("ar-SY-AmanyNeural", "ar-SY", "female"),
    ("ar-SY-LaithNeural", "ar-SY", "male"),
    ("ar-IQ-RanaNeural", "ar-IQ", "female"),
    ("ar-IQ-BasselNeural", "ar-IQ", "male"),
    ("ar-MA-MounaNeural", "ar-MA", "female"),
    ("ar-MA-JamalNeural", "ar-MA", "male"),
    ("en-US-AvaNeural", "en-US", "female"),
    ("en-US-AndrewNeural", "en-US", "male"),
    ("en-GB-SoniaNeural", "en-GB", "female"),
    ("en-GB-RyanNeural", "en-GB", "male"),
]

TTS_SENTENCE = re.compile(r"[^.!?؟…\n]+[.!?؟…\n]*")


@dataclass
class Word:
    text: str
    start: float  # seconds from the start of the audio
    end: float


@dataclass
class Transcript:
    text: str
    language: str
    confidence: float = 0.0
    words: list[Word] = field(default_factory=list)


class STT(Protocol):
    async def transcribe(
        self, pcm: bytes, languages: list[str], *, words: bool = False
    ) -> Transcript: ...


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

    async def transcribe(
        self, pcm: bytes, languages: list[str], *, words: bool = False
    ) -> Transcript:
        secs = audio.duration_seconds(pcm)
        text = self.script.pop(0) if self.script else f"(you spoke for {secs:.1f} seconds)"
        lang = pick_language(text, languages[0], languages[1] if len(languages) > 1 else None)
        timed: list[Word] = []
        if words:  # spread the words evenly over the audio
            parts = text.split()
            step = secs / max(1, len(parts))
            timed = [
                Word(w, round(i * step, 2), round((i + 1) * step, 2)) for i, w in enumerate(parts)
            ]
        return Transcript(text, lang, 1.0, timed)


class FakeTTS:
    """A short tone per sentence: proves the audio path without a speech vendor."""

    async def synthesize(self, text: str, *, language: str, voice: str) -> bytes:
        secs = min(3.0, 0.2 + 0.03 * len(text))
        return audio.tone(secs, 523.0 if language.startswith("ar") else 440.0, 3000)


class AzureSTT:
    def __init__(self, key: str, region: str, http: httpx.AsyncClient) -> None:
        self.key, self.region, self.http = key, region, http

    async def _one(self, wav: bytes, language: str, words: bool) -> Transcript:
        url = (
            f"https://{self.region}.stt.speech.microsoft.com/speech/recognition/"
            "conversation/cognitiveservices/v1"
        )
        resp = await self.http.post(
            url,
            params={
                "language": language,
                "format": "detailed",
                **({"wordLevelTimestamps": "true"} if words else {}),
            },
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
        tick = 1e-7  # Azure offsets are in 100 ns units
        timed = [
            Word(
                str(w.get("Word", "")),
                round(w.get("Offset", 0) * tick, 2),
                round((w.get("Offset", 0) + w.get("Duration", 0)) * tick, 2),
            )
            for w in best.get("Words", []) or []
        ]
        return Transcript(
            best.get("Display", "").strip(), language, float(best.get("Confidence", 0)), timed
        )

    async def transcribe(
        self, pcm: bytes, languages: list[str], *, words: bool = False
    ) -> Transcript:
        wav = audio.to_wav(pcm)
        # Several candidate languages/dialects: recognise in all at once, keep the surest.
        results = await asyncio.gather(*(self._one(wav, lang, words) for lang in languages))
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

    async def transcribe(
        self, pcm: bytes, languages: list[str], *, words: bool = False
    ) -> Transcript:
        data: dict[str, str] = {
            "model": self.model,
            "response_format": "verbose_json" if words else "json",
        }
        if words:
            data["timestamp_granularities[]"] = "word"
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
        body = resp.json()
        text = str(body.get("text", "")).strip()
        timed = [
            Word(str(w.get("word", "")).strip(), float(w.get("start", 0)), float(w.get("end", 0)))
            for w in body.get("words", []) or []
        ]
        lang = (
            next((x for x in languages if x.startswith("ar")), languages[0])
            if ARABIC.search(text)
            else languages[-1]
            if len(languages) > 1
            else languages[0]
        )
        return Transcript(text, lang, 1.0 if text else 0.0, timed)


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


def voice_catalog(settings: Settings) -> list[dict[str, str]]:
    """Voices the configured TTS provider offers, for the speech API and dashboard."""
    from callcraft.dialects import DIALECTS

    labels = {locale: label for label, locale in DIALECTS.values()}
    if settings.tts_provider == "azure":
        return [
            {"id": v, "locale": loc, "gender": g, "dialect": labels.get(loc, loc)}
            for v, loc, g in AZURE_CATALOG
        ]
    # Self-hosted and fake providers: the server decides; expose its default voice.
    return [{"id": "default", "locale": "ar-SA", "gender": "", "dialect": "server default"}]


def split_for_speech(text: str, max_chars: int = 400) -> list[str]:
    """Sentences (or pieces of over-long ones) small enough to synthesise one by one."""
    out: list[str] = []
    for m in TTS_SENTENCE.finditer(text):
        sentence = m.group(0).strip()
        while len(sentence) > max_chars:
            cut = sentence.rfind(" ", 0, max_chars)
            cut = cut if cut > 0 else max_chars
            out.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if sentence:
            out.append(sentence)
    return out


async def synthesize_stream(
    tts: TTS, text: str, *, language: str, voice: str
) -> AsyncIterator[bytes]:
    """Speak long text sentence by sentence; the first audio arrives after one sentence."""
    for sentence in split_for_speech(text):
        yield await tts.synthesize(sentence, language=language, voice=voice)


async def transcribe_long(
    stt: STT, pcm: bytes, languages: list[str], *, words: bool = False
) -> tuple[Transcript, list[dict[str, object]]]:
    """Transcribe audio of any length: split at pauses into chunks of at most 30 s,
    recognise them concurrently, and stitch the text and word times back together."""
    chunks = audio.split_long(pcm)
    sem = asyncio.Semaphore(4)

    async def one(chunk: bytes) -> Transcript:
        async with sem:
            return await stt.transcribe(chunk, languages, words=words)

    parts = await asyncio.gather(*(one(c) for c in chunks))
    offset = 0.0
    segments: list[dict[str, object]] = []
    all_words: list[Word] = []
    for chunk, part in zip(chunks, parts, strict=True):
        length = audio.duration_seconds(chunk)
        if part.text:
            segments.append(
                {
                    "start": round(offset, 2),
                    "end": round(offset + length, 2),
                    "text": part.text,
                    "language": part.language,
                }
            )
        all_words += [
            Word(w.text, round(w.start + offset, 2), round(w.end + offset, 2)) for w in part.words
        ]
        offset += length
    texts = [p for p in parts if p.text]
    langs = [p.language for p in texts]
    language = max(set(langs), key=langs.count) if langs else languages[0]
    confidence = sum(p.confidence for p in texts) / len(texts) if texts else 0.0
    text = " ".join(p.text for p in texts)
    return Transcript(text, language, confidence, all_words), segments
