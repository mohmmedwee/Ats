"""Tables. Every tenant-owned row carries organization_id; every query filters on it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from callcraft.db import Base


def _id(prefix: str):  # type: ignore[no-untyped-def]
    return lambda: f"{prefix}_{uuid.uuid4().hex[:20]}"


def utcnow() -> datetime:
    return datetime.now(UTC)


class Organization(Base):
    __tablename__ = "organizations"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=_id("org"))
    name: Mapped[str] = mapped_column(String(200))
    plan: Mapped[str] = mapped_column(String(32), default="free")
    # prepaid: usage draws credits and stops at zero; invoice: metered, billed later.
    billing_mode: Mapped[str] = mapped_column(String(16), default="prepaid")
    # Credits used beyond the balance by work already in flight; settled by the next top-up.
    credit_overdraft: Mapped[int] = mapped_column(Integer, default=0)
    # Data governance: 0 keeps transcripts forever.
    retention_days: Mapped[int] = mapped_column(Integer, default=0)
    redact_pii: Mapped[bool] = mapped_column(default=False)
    # Secret used to sign webhooks we send to the customer.
    webhook_secret: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApiKey(Base):
    __tablename__ = "api_keys"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=_id("key"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String(100), default="default")
    prefix: Mapped[str] = mapped_column(String(16), index=True)
    secret_hash: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Agent(Base):
    __tablename__ = "agents"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=_id("agt"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    company_name: Mapped[str] = mapped_column(String(200), default="")
    language: Mapped[str] = mapped_column(String(16), default="en-US")
    # Bilingual agents switch to this language when the caller does.
    secondary_language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    voice: Mapped[str] = mapped_column(String(64), default="")  # carrier voice (turn mode)
    live_voice: Mapped[str] = mapped_column(String(64), default="")  # TTS voice (live mode)
    secondary_live_voice: Mapped[str] = mapped_column(String(64), default="")
    # auto: live streaming when a speech provider is configured, else turn-based
    voice_mode: Mapped[str] = mapped_column(String(8), default="auto")
    report_language: Mapped[str] = mapped_column(String(8), default="en")
    # Arabic agents: answer in the dialect the caller speaks, with a voice from it.
    match_dialect: Mapped[bool] = mapped_column(default=True)
    greeting: Mapped[str] = mapped_column(Text)
    instructions: Mapped[str] = mapped_column(Text)
    knowledge: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(64), default="")
    effort: Mapped[str] = mapped_column(String(16), default="")
    transfer_number: Mapped[str | None] = mapped_column(String(32), nullable=True)
    max_call_seconds: Mapped[int] = mapped_column(Integer, default=600)
    record_calls: Mapped[bool] = mapped_column(default=False)
    # Custom HTTP tools: [{name, description, url, input_schema}]
    tools: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    # Fields to extract after each call: JSON Schema "properties" object.
    extraction_schema: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    webhook_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class PhoneNumber(Base):
    __tablename__ = "phone_numbers"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=_id("pn"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    e164: Mapped[str] = mapped_column(String(32), unique=True)
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Call(Base):
    __tablename__ = "calls"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=_id("call"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"), index=True)
    direction: Mapped[str] = mapped_column(String(16))  # inbound | outbound | web
    from_number: Mapped[str] = mapped_column(String(32), default="")
    to_number: Mapped[str] = mapped_column(String(32), default="")
    status: Mapped[str] = mapped_column(String(24), default="queued")
    provider_sid: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    end_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Outbound only: context the agent should know (e.g. appointment details).
    context: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # Model conversation state, so stateless webhooks can resume the dialogue.
    llm_messages: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    sentiment: Mapped[str | None] = mapped_column(String(16), nullable=True)
    extracted: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    silence_count: Mapped[int] = mapped_column(Integer, default=0)
    recording_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0)
    # Free calls (the text test console, the public website demo) are not metered.
    metered: Mapped[bool] = mapped_column(default=True)
    credits_used: Mapped[int] = mapped_column(Integer, default=0)

    turns: Mapped[list[Turn]] = relationship(
        back_populates="call", order_by="Turn.seq", cascade="all, delete-orphan"
    )


class Turn(Base):
    """One line of the human-readable transcript (speech or tool event)."""

    __tablename__ = "turns"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    call_id: Mapped[str] = mapped_column(ForeignKey("calls.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(16))  # agent | caller | tool | system
    text: Mapped[str] = mapped_column(Text)
    meta: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    call: Mapped[Call] = relationship(back_populates="turns")


class AuditEvent(Base):
    """Who changed what. Append-only."""

    __tablename__ = "audit_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    actor: Mapped[str] = mapped_column(String(64))  # api key id, "admin", or "system"
    action: Mapped[str] = mapped_column(String(64))
    target: Mapped[str] = mapped_column(String(64), default="")
    detail: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Lead(Base):
    """Sign-up / contact requests from the public website."""

    __tablename__ = "leads"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str] = mapped_column(String(200))
    company: Mapped[str] = mapped_column(String(200), default="")
    phone: Mapped[str] = mapped_column(String(40), default="")
    message: Mapped[str] = mapped_column(Text, default="")
    locale: Mapped[str] = mapped_column(String(8), default="en")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class CreditGrant(Base):
    """Credits added to an organization: the free allowance, a top-up, an adjustment."""

    __tablename__ = "credit_grants"
    id: Mapped[str] = mapped_column(String(40), primary_key=True, default=_id("cg"))
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    source: Mapped[str] = mapped_column(String(16))  # free | topup | adjustment
    credits: Mapped[int] = mapped_column(Integer)
    remaining: Mapped[int] = mapped_column(Integer)
    amount_halalas: Mapped[int] = mapped_column(Integer, default=0)  # what was paid
    reference: Mapped[str] = mapped_column(String(120), default="")  # payment / invoice id
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class UsageRecord(Base):
    """One metered use of a product. Append-only."""

    __tablename__ = "usage_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey("organizations.id"), index=True)
    product: Mapped[str] = mapped_column(String(32))
    quantity: Mapped[float] = mapped_column(Float)
    credits: Mapped[int] = mapped_column(Integer)
    reference: Mapped[str] = mapped_column(String(64), default="")  # call id / request id
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
