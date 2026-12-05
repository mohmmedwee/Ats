from __future__ import annotations

import time

from callcraft import billing
from callcraft.signing import sign, verify
from callcraft.telephony import twilio


def test_twilio_signature_round_trip_and_tamper() -> None:
    params = {"CallSid": "CA123", "From": "+15550001111", "To": "+15550002222"}
    url = "https://voice.test/telephony/twilio/inbound"
    sig = twilio.compute_signature("tok", url, params)
    assert twilio.is_valid_request("tok", url, params, sig)
    assert not twilio.is_valid_request("tok", url, {**params, "To": "+1999"}, sig)
    assert not twilio.is_valid_request("other", url, params, sig)
    assert not twilio.is_valid_request("tok", url, params, None)


def test_twiml_escapes_spoken_text() -> None:
    xml = twilio.gather("Tom & Jerry <3", "https://x.test/g?a=1&b=2", voice="v", language="en-US")
    assert "Tom &amp; Jerry &lt;3" in xml
    assert 'action="https://x.test/g?a=1&amp;b=2"' in xml
    assert "<Hangup/>" in twilio.hangup("bye", voice="v", language="en-US")
    assert "<Dial>+1415</Dial>" in twilio.transfer("hold", "+1415", voice="v", language="en-US")


def test_credit_pricing_rounds_up_per_second() -> None:
    assert billing.credits_for("phone_minute", 0) == 0
    assert billing.credits_for("phone_minute", 1) == 550
    assert billing.credits_for("phone_minute", 61 / 60) == 560  # 559.17 rounds up
    assert billing.credits_for("tts", 0.3) == 60
    assert billing.credits_for("stt_batch", 2.0) == 30
    assert billing.call_product("web") == "agent_minute"
    assert billing.call_product("inbound") == "phone_minute"
    assert billing.plan_for("nope").key == "free"
    prices = billing.price_list()
    assert prices["currency"] == "SAR" and len(prices["plans"]) == 5  # type: ignore[arg-type]


def test_webhook_signature_verify() -> None:
    body = b'{"event":"call.ended"}'
    header = sign("whsec", body)
    assert verify("whsec", body, header)
    assert not verify("whsec", body + b" ", header)
    assert not verify("whsec", body, sign("whsec", body, int(time.time()) - 3600))
    assert not verify("whsec", body, "garbage")
