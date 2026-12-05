"""Twilio Programmable Voice: request validation, TwiML, and the REST calls we need.

This channel is turn-based: Twilio does speech recognition (<Gather input="speech">)
and speech synthesis (<Say>), and we answer each utterance with the next TwiML
document. It works on any Twilio number with no media servers to run. The
streaming channel (Media Streams + our own STT/TTS) is on the roadmap for
lower latency and barge-in.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Mapping
from xml.sax.saxutils import escape, quoteattr

import httpx


def compute_signature(auth_token: str, url: str, params: Mapping[str, str]) -> str:
    payload = url + "".join(f"{k}{params[k]}" for k in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def is_valid_request(
    auth_token: str, url: str, params: Mapping[str, str], signature: str | None
) -> bool:
    if not signature:
        return False
    return hmac.compare_digest(compute_signature(auth_token, url, params), signature)


def _say(text: str, voice: str, language: str) -> str:
    return f"<Say voice={quoteattr(voice)} language={quoteattr(language)}>{escape(text)}</Say>"


def gather(text: str, action_url: str, *, voice: str, language: str) -> str:
    """Speak, then listen for the caller's reply and post it to action_url.

    If the caller says nothing, Twilio falls through to <Redirect>, which posts
    to the same URL with no SpeechResult; the engine treats that as silence.
    """
    action = quoteattr(action_url)
    return (
        '<?xml version="1.0" encoding="UTF-8"?><Response>'
        f'<Gather input="speech" action={action} method="POST" speechTimeout="auto" '
        f'language={quoteattr(language)} actionOnEmptyResult="true">'
        f"{_say(text, voice, language)}</Gather>"
        f'<Redirect method="POST">{escape(action_url)}</Redirect>'
        "</Response>"
    )


def hangup(text: str, *, voice: str, language: str) -> str:
    say = _say(text, voice, language) if text else ""
    return f'<?xml version="1.0" encoding="UTF-8"?><Response>{say}<Hangup/></Response>'


def transfer(text: str, number: str, *, voice: str, language: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><Response>'
        f"{_say(text, voice, language)}<Dial>{escape(number)}</Dial></Response>"
    )


def dial_twiml(number: str) -> str:
    return f"<Response><Dial>{escape(number)}</Dial></Response>"


def stream(ws_url: str, token: str) -> str:
    """Hand the call's audio to our live pipeline over a Media Streams WebSocket."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?><Response><Connect>'
        f"<Stream url={quoteattr(ws_url)}>"
        f'<Parameter name="token" value={quoteattr(token)}/>'
        "</Stream></Connect></Response>"
    )


class TwilioClient:
    def __init__(self, account_sid: str, auth_token: str, http: httpx.AsyncClient) -> None:
        self.account_sid = account_sid
        self.auth_token = auth_token
        self.http = http
        self.base = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}"

    @property
    def configured(self) -> bool:
        return bool(self.account_sid and self.auth_token)

    async def create_call(
        self, *, to: str, from_: str, answer_url: str, status_url: str, record: bool
    ) -> str:
        data: list[tuple[str, str]] = [
            ("To", to),
            ("From", from_),
            ("Url", answer_url),
            ("Method", "POST"),
            ("StatusCallback", status_url),
            ("StatusCallbackMethod", "POST"),
        ]
        data += [
            ("StatusCallbackEvent", e) for e in ("initiated", "ringing", "answered", "completed")
        ]
        if record:
            data.append(("Record", "true"))
        resp = await self.http.post(
            f"{self.base}/Calls.json", data=data, auth=(self.account_sid, self.auth_token)
        )
        resp.raise_for_status()
        return str(resp.json()["sid"])

    async def update_call(self, call_sid: str, data: dict[str, str]) -> None:
        """Hang up ({"Status": "completed"}) or redirect ({"Twiml": ...}) a live call."""
        resp = await self.http.post(
            f"{self.base}/Calls/{call_sid}.json",
            data=data,
            auth=(self.account_sid, self.auth_token),
        )
        resp.raise_for_status()

    async def start_recording(self, call_sid: str, callback_url: str) -> None:
        resp = await self.http.post(
            f"{self.base}/Calls/{call_sid}/Recordings.json",
            data={"RecordingStatusCallback": callback_url},
            auth=(self.account_sid, self.auth_token),
        )
        resp.raise_for_status()
