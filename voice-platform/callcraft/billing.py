"""Prepaid credits, priced in Saudi riyals.

Customers buy credit packs; every product draws credits per unit used:

    voice agent (web / app)     per minute of conversation, billed per second
    voice agent (phone)         per minute, includes carrier minutes
    speech-to-text, batch       per minute of audio
    speech-to-text, realtime    per minute of audio streamed
    text-to-speech              per 1,000 characters

Credits from a pack expire 12 months after purchase and are spent soonest-expiring
first. When the balance reaches zero, new work is refused (HTTP 402) until the next
top-up; work already in flight (a call in progress) finishes, and the shortfall is
carried as an overdraft that the next top-up settles first.

Enterprise organizations can be switched to invoiced billing: usage is metered the
same way, nothing is refused, and finance invoices the period.

Prices here are launch assumptions to verify against cost of goods (see
docs/company-plan.md), not a commitment.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from callcraft.models import CreditGrant, Organization, UsageRecord

CREDITS_PER_SAR = 1000  # one credit = 0.001 SAR at list price
VALIDITY_DAYS = 365


@dataclass(frozen=True)
class Product:
    key: str
    name: str
    unit: str
    credits_per_unit: int


PRODUCTS: dict[str, Product] = {
    p.key: p
    for p in (
        Product("agent_minute", "Voice agent (web and app)", "minute", 400),
        Product("phone_minute", "Voice agent (phone, carrier included)", "minute", 550),
        Product("stt_batch", "Speech-to-text, batch", "audio minute", 15),
        Product("stt_realtime", "Speech-to-text, realtime", "audio minute", 25),
        Product("tts", "Text-to-speech", "1,000 characters", 200),
    )
}


@dataclass(frozen=True)
class Plan:
    """A credit pack. Larger packs buy credits cheaper; the plan also sets limits."""

    key: str
    name: str
    price_sar: float
    credits: int
    concurrent_calls: int
    invoiced: bool = False


PLANS: dict[str, Plan] = {
    p.key: p
    for p in (
        Plan("free", "Free", 0, 5_000, 2),
        Plan("starter", "Starter", 99, 100_000, 5),
        Plan("growth", "Growth", 449, 500_000, 25),
        Plan("scale", "Scale", 1_699, 2_000_000, 100),
        Plan("enterprise", "Enterprise", 0, 0, 500, invoiced=True),
    )
}


class InsufficientCredit(Exception):
    """The organization's prepaid balance is used up."""


def plan_for(key: str) -> Plan:
    return PLANS.get(key, PLANS["free"])


def credits_for(product: str, quantity: float) -> int:
    """Credits for a quantity of one product, rounded up to a whole credit."""
    if quantity <= 0:
        return 0
    return math.ceil(quantity * PRODUCTS[product].credits_per_unit - 1e-9)


def call_product(direction: str) -> str:
    return "agent_minute" if direction == "web" else "phone_minute"


def price_list() -> dict[str, object]:
    return {
        "currency": "SAR",
        "credits_per_sar": CREDITS_PER_SAR,
        "validity_days": VALIDITY_DAYS,
        "products": [asdict(p) for p in PRODUCTS.values()],
        "plans": [asdict(p) for p in PLANS.values()],
    }


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


async def balance(session: AsyncSession, org: Organization) -> int:
    """Spendable credits: unexpired grants minus any overdraft."""
    now = datetime.now(UTC)
    grants = (
        await session.execute(
            select(CreditGrant).where(
                CreditGrant.organization_id == org.id, CreditGrant.remaining > 0
            )
        )
    ).scalars()
    total = sum(g.remaining for g in grants if _aware(g.expires_at) > now)
    return total - org.credit_overdraft


async def grant(
    session: AsyncSession,
    org: Organization,
    credits: int,
    *,
    source: str,
    amount_halalas: int = 0,
    reference: str = "",
    valid_days: int = VALIDITY_DAYS,
) -> CreditGrant:
    """Add credits. An outstanding overdraft is settled from them first."""
    settle = min(org.credit_overdraft, credits)
    org.credit_overdraft -= settle
    row = CreditGrant(
        organization_id=org.id,
        source=source,
        credits=credits,
        remaining=credits - settle,
        amount_halalas=amount_halalas,
        reference=reference,
        expires_at=datetime.now(UTC) + timedelta(days=valid_days),
    )
    session.add(row)
    return row


async def require_credit(session: AsyncSession, org: Organization) -> None:
    """Refuse new work for a prepaid organization with nothing left to spend."""
    if org.billing_mode == "invoice":
        return
    if await balance(session, org) <= 0:
        raise InsufficientCredit(org.id)


async def charge(
    session: AsyncSession,
    org: Organization,
    product: str,
    quantity: float,
    *,
    reference: str = "",
) -> int:
    """Meter usage and draw the credits. Never refuses: callers check first with
    require_credit, so work in flight can always finish."""
    credits = credits_for(product, quantity)
    if credits == 0:
        return 0
    session.add(
        UsageRecord(
            organization_id=org.id,
            product=product,
            quantity=quantity,
            credits=credits,
            reference=reference,
        )
    )
    if org.billing_mode == "invoice":
        return credits
    now = datetime.now(UTC)
    grants = (
        await session.execute(
            select(CreditGrant)
            .where(CreditGrant.organization_id == org.id, CreditGrant.remaining > 0)
            .order_by(CreditGrant.expires_at)
        )
    ).scalars()
    due = credits
    for g in grants:
        if due == 0:
            break
        if _aware(g.expires_at) <= now:
            continue
        take = min(g.remaining, due)
        g.remaining -= take
        due -= take
    org.credit_overdraft += due
    return credits


async def usage_summary(
    session: AsyncSession, org: Organization, since: datetime
) -> list[dict[str, object]]:
    rows = (
        await session.execute(
            select(
                UsageRecord.product,
                func.count(),
                func.coalesce(func.sum(UsageRecord.quantity), 0.0),
                func.coalesce(func.sum(UsageRecord.credits), 0),
            )
            .where(UsageRecord.organization_id == org.id, UsageRecord.created_at >= since)
            .group_by(UsageRecord.product)
        )
    ).all()
    return [
        {
            "product": r[0],
            "unit": PRODUCTS[r[0]].unit if r[0] in PRODUCTS else "",
            "requests": int(r[1]),
            "quantity": round(float(r[2]), 3),
            "credits": int(r[3]),
            "sar": round(int(r[3]) / CREDITS_PER_SAR, 2),
        }
        for r in rows
    ]
