"""Platform settings. Every value comes from the environment (prefix CALLCRAFT_)."""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CALLCRAFT_", env_file=".env", extra="ignore")

    env: str = "development"
    database_url: str = "sqlite+aiosqlite:///./callcraft.db"
    # Public base URL Twilio calls back to, e.g. https://voice.example.com
    public_base_url: str = "http://localhost:8080"
    # Bootstraps organizations via POST /v1/organizations. Empty disables that endpoint.
    admin_token: str = ""

    # Language model. "anthropic" in production, "fake" for tests and offline demos.
    llm_provider: str = "anthropic"
    default_model: str = "claude-opus-5-5"
    # Phone conversations are latency-bound: keep reasoning effort low by default.
    default_effort: str = "low"
    analysis_model: str = "claude-opus-5-5"

    # Telephony (Twilio). Signature validation is skipped only when no token is set
    # AND env is not production.
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_voice: str = "Polly.Joanna-Neural"

    # Outbound HTTP tools: block private/loopback targets (SSRF guard).
    allow_private_tool_urls: bool = False
    tool_timeout_seconds: float = 8.0
    max_tool_rounds: int = 4

    @property
    def is_production(self) -> bool:
        return self.env == "production"


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    if settings.is_production and not settings.twilio_auth_token:
        raise RuntimeError("CALLCRAFT_TWILIO_AUTH_TOKEN must be set in production")
    return settings
