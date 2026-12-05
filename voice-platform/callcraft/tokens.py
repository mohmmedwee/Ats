"""Short-lived signed tokens that authorise one live-audio WebSocket for one call."""

from __future__ import annotations

import hashlib
import hmac
import time


def make(secret: str, call_id: str, ttl_seconds: int = 300) -> str:
    exp = int(time.time()) + ttl_seconds
    mac = hmac.new(secret.encode(), f"{call_id}.{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{call_id}.{exp}.{mac}"


def verify(secret: str, token: str) -> str | None:
    try:
        call_id, exp_s, mac = token.rsplit(".", 2)
        exp = int(exp_s)
    except ValueError:
        return None
    if exp < time.time():
        return None
    good = hmac.new(secret.encode(), f"{call_id}.{exp}".encode(), hashlib.sha256).hexdigest()
    return call_id if hmac.compare_digest(good, mac) else None
