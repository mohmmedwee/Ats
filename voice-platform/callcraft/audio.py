"""Audio primitives for the live channel.

Internally every stream is 16 kHz, 16-bit, mono PCM ("pcm16"). Phone audio
(8 kHz G.711 mu-law) is converted at the edge.
"""

from __future__ import annotations

import asyncio
import io
import shutil
import wave

import numpy as np

RATE = 16_000
FRAME_MS = 20
FRAME_BYTES = RATE * FRAME_MS // 1000 * 2  # 640 bytes per 20 ms frame

_BIAS = 0x84
_CLIP = 32635


def _ulaw_decode_table() -> np.ndarray:
    u = ~np.arange(256, dtype=np.int32) & 0xFF
    sign = u & 0x80
    exponent = (u >> 4) & 0x07
    mantissa = u & 0x0F
    sample = (((mantissa << 3) + _BIAS) << exponent) - _BIAS
    return np.where(sign != 0, -sample, sample).astype(np.int16)


_DECODE = _ulaw_decode_table()


def ulaw_to_pcm16(data: bytes) -> np.ndarray:
    return _DECODE[np.frombuffer(data, dtype=np.uint8)]


def pcm16_to_ulaw(samples: np.ndarray) -> bytes:
    x = samples.astype(np.int32)
    sign = np.where(x < 0, 0x80, 0)
    x = np.minimum(np.abs(x), _CLIP) + _BIAS
    exponent = np.floor(np.log2(x)).astype(np.int32) - 7
    exponent = np.clip(exponent, 0, 7)
    mantissa = (x >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa) & 0xFF).astype(np.uint8).tobytes()


def resample(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    if src_rate == dst_rate or samples.size == 0:
        return samples.astype(np.int16)
    n = round(samples.size * dst_rate / src_rate)
    x_old = np.linspace(0.0, 1.0, samples.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, n, endpoint=False)
    return np.interp(x_new, x_old, samples.astype(np.float32)).astype(np.int16)


def phone_in(payload: bytes) -> bytes:
    """8 kHz mu-law from the carrier -> 16 kHz pcm16."""
    return resample(ulaw_to_pcm16(payload), 8_000, RATE).tobytes()


def phone_out(pcm: bytes) -> bytes:
    """16 kHz pcm16 -> 8 kHz mu-law for the carrier."""
    return pcm16_to_ulaw(resample(np.frombuffer(pcm, dtype=np.int16), RATE, 8_000))


def rms(frame: bytes) -> float:
    s = np.frombuffer(frame, dtype=np.int16).astype(np.float32)
    return float(np.sqrt(np.mean(s * s))) if s.size else 0.0


def duration_seconds(pcm: bytes) -> float:
    return len(pcm) / (RATE * 2)


def to_wav(pcm: bytes, rate: int = RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def tone(seconds: float, freq: float = 440.0, amplitude: int = 6000) -> bytes:
    t = np.arange(int(RATE * seconds)) / RATE
    return (np.sin(2 * np.pi * freq * t) * amplitude).astype(np.int16).tobytes()


def silence(seconds: float) -> bytes:
    return bytes(int(RATE * seconds) * 2)


class UnsupportedAudio(ValueError):
    pass


def from_wav(data: bytes) -> bytes:
    """Any PCM16 WAV (any rate, mono or stereo) -> 16 kHz mono pcm16."""
    try:
        with wave.open(io.BytesIO(data), "rb") as w:
            if w.getsampwidth() != 2 or w.getcomptype() != "NONE":
                raise UnsupportedAudio("WAV must be 16-bit PCM")
            channels, rate = w.getnchannels(), w.getframerate()
            frames = w.readframes(w.getnframes())
    except (wave.Error, EOFError) as exc:
        raise UnsupportedAudio("not a readable WAV file") from exc
    samples = np.frombuffer(frames, dtype=np.int16)
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1).astype(np.int16)
    return resample(samples, rate, RATE).tobytes()


async def decode(data: bytes) -> bytes:
    """An uploaded audio file -> 16 kHz mono pcm16. WAV is read directly; other
    formats (mp3, m4a, ogg, webm, flac) need ffmpeg on the host."""
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return from_wav(data)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise UnsupportedAudio("send 16-bit PCM WAV (this server cannot convert other formats)")
    proc = await asyncio.create_subprocess_exec(
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        "pipe:0",
        "-f",
        "s16le",
        "-ac",
        "1",
        "-ar",
        str(RATE),
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, _err = await asyncio.wait_for(proc.communicate(data), timeout=60)
    if proc.returncode != 0 or not out:
        raise UnsupportedAudio("could not decode the audio file")
    return out


def split_long(pcm: bytes, max_seconds: float = 30.0, search_seconds: float = 5.0) -> list[bytes]:
    """Cut long audio into chunks of at most max_seconds, at the quietest 20 ms in
    the last search_seconds of each window, so words are rarely split."""
    max_bytes = int(max_seconds * RATE) * 2
    search = int(search_seconds * 1000 / FRAME_MS)
    chunks: list[bytes] = []
    while len(pcm) > max_bytes:
        window = pcm[:max_bytes]
        n = len(window) // FRAME_BYTES
        candidates = range(max(1, n - search), n)
        cut = min(candidates, key=lambda i: rms(window[i * FRAME_BYTES : (i + 1) * FRAME_BYTES]))
        cut_at = cut * FRAME_BYTES
        chunks.append(pcm[:cut_at])
        pcm = pcm[cut_at:]
    if pcm:
        chunks.append(pcm)
    return chunks


class VAD:
    """Energy voice-activity detector with an adaptive noise floor.

    Feed 20 ms pcm16 frames. Reports when speech starts (for barge-in) and
    returns the whole utterance once the speaker has been quiet for
    `end_silence_ms`. Good enough for clean lines; swap in a neural VAD for noisy ones.
    """

    def __init__(
        self,
        *,
        min_threshold: float = 500.0,
        start_frames: int = 3,
        end_silence_ms: int = 700,
        max_utterance_s: float = 20.0,
        pre_roll_frames: int = 10,
    ) -> None:
        self.min_threshold = min_threshold
        self.start_frames = start_frames
        self.end_frames = end_silence_ms // FRAME_MS
        self.max_frames = int(max_utterance_s * 1000 / FRAME_MS)
        self.pre_roll = pre_roll_frames
        self.noise = min_threshold / 3
        self._history: list[bytes] = []
        self._voiced_run = 0
        self._silent_run = 0
        self._speech: list[bytes] | None = None
        self.speech_started = False  # set on the frame speech begins; caller resets

    @property
    def in_speech(self) -> bool:
        return self._speech is not None

    @property
    def partial(self) -> bytes:
        """The utterance so far, while speech is ongoing (for interim transcripts)."""
        return b"".join(self._speech) if self._speech else b""

    def feed(self, frame: bytes) -> bytes | None:
        level = rms(frame)
        threshold = max(self.min_threshold, self.noise * 3)
        voiced = level > threshold
        if not voiced and self._speech is None:
            self.noise = 0.95 * self.noise + 0.05 * level

        if self._speech is None:
            self._history = [*self._history[-self.pre_roll :], frame]
            self._voiced_run = self._voiced_run + 1 if voiced else 0
            if self._voiced_run >= self.start_frames:
                self._speech = list(self._history)
                self._silent_run = 0
                self.speech_started = True
            return None

        self._speech.append(frame)
        self._silent_run = 0 if voiced else self._silent_run + 1
        if self._silent_run >= self.end_frames or len(self._speech) >= self.max_frames:
            utterance = b"".join(self._speech)
            self._speech = None
            self._history = []
            self._voiced_run = 0
            return utterance
        return None
