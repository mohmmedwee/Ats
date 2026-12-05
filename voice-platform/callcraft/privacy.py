"""Data governance: PII redaction in stored transcripts, retention, audit log."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from callcraft.db import sessionmaker
from callcraft.models import AuditEvent, Call, Organization, Turn

if TYPE_CHECKING:
    from callcraft.runtime import Runtime

log = logging.getLogger("callcraft.privacy")

_DIGIT = r"[0-9٠-٩۰-۹]"  # Latin, Arabic-Indic, Eastern Arabic-Indic
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}\b")
_NUMBER = re.compile(rf"(?:\+?{_DIGIT}[\s-]?){{7,19}}")  # phones, cards, national IDs


def redact(text: str) -> str:
    text = _EMAIL.sub("[email]", text)
    text = _IBAN.sub("[iban]", text)
    return _NUMBER.sub(lambda m: "[number]" + (" " if m.group(0).endswith(" ") else ""), text)


async def audit(
    session: AsyncSession,
    org_id: str,
    actor: str,
    action: str,
    target: str = "",
    detail: dict[str, Any] | None = None,
) -> None:
    session.add(
        AuditEvent(
            organization_id=org_id, actor=actor, action=action, target=target, detail=detail or {}
        )
    )


async def apply_retention(now: datetime | None = None) -> int:
    """Delete transcripts and analysis older than each org's retention window.

    Call metadata (time, duration, charge) is kept for billing and audit.
    """
    now = now or datetime.now(UTC)
    purged = 0
    async with sessionmaker()() as session:
        orgs = (
            (await session.execute(select(Organization).where(Organization.retention_days > 0)))
            .scalars()
            .all()
        )
        for org in orgs:
            cutoff = now - timedelta(days=org.retention_days)
            calls = (
                (
                    await session.execute(
                        select(Call).where(
                            Call.organization_id == org.id,
                            Call.created_at < cutoff,
                            Call.summary.is_not(None) | Call.ended_at.is_not(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            for call in calls:
                await session.execute(delete(Turn).where(Turn.call_id == call.id))
                if (
                    call.summary is None
                    and not call.extracted
                    and not call.recording_url
                    and not call.context
                ):
                    continue
                call.summary = None
                call.extracted = {}
                call.context = {}
                call.recording_url = None
                call.llm_messages = []
                purged += 1
            if calls:
                await audit(
                    session,
                    org.id,
                    "system",
                    "retention.purged",
                    "",
                    {"calls": len(calls), "cutoff": cutoff.isoformat()},
                )
        await session.commit()
    return purged


async def retention_loop(rt: Runtime, interval_seconds: float = 3600) -> None:
    while True:
        try:
            await apply_retention()
        except Exception:
            log.exception("retention run failed")
        await asyncio.sleep(interval_seconds)
