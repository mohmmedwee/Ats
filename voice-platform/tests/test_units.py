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


def test_billing_per_second_rounded_up() -> None:
    starter = billing.plan_for("starter")
    assert billing.call_charge_cents(0, starter) == 0
    assert billing.call_charge_cents(60, starter) == 14
    assert billing.call_charge_cents(61, starter) == 15
    growth = billing.plan_for("growth")
    inv = billing.period_invoice_cents(5_000 * 60 + 600, growth)
    assert inv["usage_cents"] == 110 and inv["total_cents"] == 49_900 + 110
    assert billing.plan_for("nope").key == "starter"


def test_webhook_signature_verify() -> None:
    body = b'{"event":"call.ended"}'
    header = sign("whsec", body)
    assert verify("whsec", body, header)
    assert not verify("whsec", body + b" ", header)
    assert not verify("whsec", body, sign("whsec", body, int(time.time()) - 3600))
    assert not verify("whsec", body, "garbage")
