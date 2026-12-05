"""Plans and metering. Voice minutes are billed per second, rounded up to the cent."""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    monthly_fee_cents: int
    included_minutes: int
    cents_per_minute: float
    concurrent_calls: int


PLANS: dict[str, Plan] = {
    "starter": Plan("starter", "Starter (pay as you go)", 0, 0, 14.0, 5),
    "growth": Plan("growth", "Growth", 49_900, 5_000, 11.0, 25),
    "scale": Plan("scale", "Scale", 199_900, 25_000, 9.0, 100),
    "enterprise": Plan("enterprise", "Enterprise", 0, 0, 7.0, 500),
}


def plan_for(key: str) -> Plan:
    return PLANS.get(key, PLANS["starter"])


def call_charge_cents(duration_seconds: int, plan: Plan) -> int:
    """Usage charge for one call before included minutes are netted off."""
    if duration_seconds <= 0:
        return 0
    return math.ceil(duration_seconds * plan.cents_per_minute / 60)


def period_invoice_cents(total_seconds: int, plan: Plan) -> dict[str, int]:
    """What a billing period costs: fee plus overage beyond included minutes."""
    included_seconds = plan.included_minutes * 60
    billable = max(0, total_seconds - included_seconds)
    usage = math.ceil(billable * plan.cents_per_minute / 60)
    return {
        "platform_fee_cents": plan.monthly_fee_cents,
        "usage_cents": usage,
        "total_cents": plan.monthly_fee_cents + usage,
        "included_seconds": included_seconds,
        "billable_seconds": billable,
    }
