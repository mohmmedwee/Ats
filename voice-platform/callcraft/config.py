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

    # Live (streaming) voice. Providers: azure | openai_compatible | fake
    stt_provider: str = "fake"
    tts_provider: str = "fake"
    azure_speech_key: str = ""
    azure_speech_region: str = ""
    # Self-hosted speech server (sovereign deployments)
    speech_base_url: str = ""
    speech_api_key: str = ""
    stt_model: str = "whisper-large-v3"
    tts_model: str = "tts-1"
    tts_sample_rate: int = 24000
    # Caller must be quiet this long before the agent answers.
    endpointing_ms: int = 700
    # Seconds of caller silence before the agent checks in.
    idle_reprompt_seconds: float = 8.0

    # Self-hosted language model (OpenAI-compatible chat API, e.g. vLLM), used when
    # llm_provider = "openai_compatible".
    llm_base_url: str = ""
    llm_api_key: str = ""

    # Signs live-session tokens. Required in production.
    secret_key: str = ""

    # Credits granted to every new organization (see billing.py).
    free_credits: int = 5_000

    # Public website
    brand_name: str = "Callcraft"
    demo_agent_id: str = ""
    demo_max_seconds: int = 180
    # No-signup speech playground on the website (rate-limited, nothing stored).
    playground_enabled: bool = True
    playground_max_seconds: int = 60
    playground_max_chars: int = 300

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
    if settings.is_production and len(settings.secret_key) < 32:
        raise RuntimeError("CALLCRAFT_SECRET_KEY (32+ chars) must be set in production")
    if settings.is_production and not settings.twilio_auth_token:
        raise RuntimeError("CALLCRAFT_TWILIO_AUTH_TOKEN must be set in production")
    return settings
