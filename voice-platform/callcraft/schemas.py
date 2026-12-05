"""Request and response bodies for the public API."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

from callcraft.engine import BUILTIN_TOOLS

E164 = re.compile(r"^\+[1-9]\d{6,14}$")
TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
EFFORTS = {"", "low", "medium", "high", "xhigh", "max"}
LANG = re.compile(r"^[a-z]{2}(-[A-Z]{2})?$")


class ToolDef(BaseModel):
    name: str
    description: str = Field(max_length=1024)
    url: HttpUrl
    input_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}}
    )

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not TOOL_NAME.match(v) or v in BUILTIN_TOOLS:
            raise ValueError("tool name must be 1-64 of [a-zA-Z0-9_-] and not a built-in")
        return v

    @field_validator("input_schema")
    @classmethod
    def _schema(cls, v: dict[str, Any]) -> dict[str, Any]:
        if v.get("type") != "object":
            raise ValueError('input_schema must be a JSON Schema with "type": "object"')
        return v


class AgentIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    company_name: str = Field(default="", max_length=200)
    language: str = "en-US"
    secondary_language: str | None = Field(
        default=None, description="Second language the agent switches to, e.g. en-US"
    )
    voice: str = Field(default="", description="Carrier voice for turn-based phone calls")
    live_voice: str = Field(default="", description="Speech voice for live mode")
    secondary_live_voice: str = ""
    voice_mode: str = Field(default="auto", pattern="^(auto|live|turn)$")
    report_language: str = Field(default="en", pattern="^(en|ar)$")
    match_dialect: bool = Field(
        default=True,
        description="Arabic agents: reply in the dialect the caller speaks, with a voice "
        "from that dialect (live mode)",
    )
    greeting: str = Field(min_length=1, max_length=1000)
    instructions: str = Field(min_length=1, max_length=20_000)
    knowledge: str = Field(default="", max_length=200_000)
    model: str = ""
    effort: str = ""
    transfer_number: str | None = None
    max_call_seconds: int = Field(default=600, ge=30, le=7200)
    record_calls: bool = False
    tools: list[ToolDef] = Field(default_factory=list, max_length=20)
    extraction_schema: dict[str, Any] = Field(
        default_factory=dict,
        description="JSON Schema properties to extract after each call, e.g. "
        '{"appointment_time": {"type": "string"}}',
    )
    webhook_url: HttpUrl | None = None

    @field_validator("transfer_number")
    @classmethod
    def _e164(cls, v: str | None) -> str | None:
        if v and not E164.match(v):
            raise ValueError("transfer_number must be E.164, e.g. +14155550100")
        return v or None

    @field_validator("language", "secondary_language")
    @classmethod
    def _lang(cls, v: str | None) -> str | None:
        if v and not LANG.match(v):
            raise ValueError("use a locale like ar-SA or en-US")
        return v or None

    @field_validator("effort")
    @classmethod
    def _effort(cls, v: str) -> str:
        if v not in EFFORTS:
            raise ValueError(f"effort must be one of {sorted(EFFORTS)}")
        return v

    @field_validator("tools")
    @classmethod
    def _unique(cls, v: list[ToolDef]) -> list[ToolDef]:
        names = [t.name for t in v]
        if len(names) != len(set(names)):
            raise ValueError("tool names must be unique")
        return v

    def to_row(self) -> dict[str, Any]:
        data = self.model_dump(mode="json")
        return data


class AgentOut(AgentIn):
    model_config = ConfigDict(from_attributes=True)
    id: str
    created_at: datetime
    updated_at: datetime


class PhoneNumberIn(BaseModel):
    e164: str
    agent_id: str | None = None

    @field_validator("e164")
    @classmethod
    def _e164(cls, v: str) -> str:
        if not E164.match(v):
            raise ValueError("must be E.164, e.g. +14155550100")
        return v


class PhoneNumberOut(PhoneNumberIn):
    model_config = ConfigDict(from_attributes=True)
    id: str


class OutboundCallIn(BaseModel):
    agent_id: str
    to: str
    from_number: str
    context: dict[str, Any] = Field(default_factory=dict)
    recipient_timezone: str = Field(
        description="IANA zone of the person called; calls are only placed 08:00-21:00 there"
    )
    consent_confirmed: bool = Field(
        description="You confirm you hold the recipient's prior express consent to be called "
        "by an AI voice agent. Required by law in many jurisdictions."
    )

    @field_validator("to", "from_number")
    @classmethod
    def _e164(cls, v: str) -> str:
        if not E164.match(v):
            raise ValueError("must be E.164")
        return v

    @field_validator("recipient_timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("unknown time zone") from exc
        return v

    @field_validator("context")
    @classmethod
    def _ctx(cls, v: dict[str, Any]) -> dict[str, Any]:
        if any(k.startswith("_") for k in v):
            raise ValueError("context keys may not start with '_'")
        return v


class TurnOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    seq: int
    role: str
    text: str
    meta: dict[str, Any]
    created_at: datetime


class CallOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    agent_id: str
    direction: str
    from_number: str
    to_number: str
    status: str
    end_reason: str | None
    summary: str | None
    sentiment: str | None
    extracted: dict[str, Any]
    recording_url: str | None
    created_at: datetime
    answered_at: datetime | None
    ended_at: datetime | None
    duration_seconds: int
    credits_used: int


class CallDetail(CallOut):
    turns: list[TurnOut]


class SessionMessageIn(BaseModel):
    text: str = Field(max_length=4000)


class SessionReply(BaseModel):
    call_id: str
    reply: str
    ended: bool
    transferred_to: str | None = None
