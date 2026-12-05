# Deployment

The same code runs in three shapes. Only environment variables change.

| | Managed cloud | In-region | On-premises (sovereign) |
|---|---|---|---|
| Language model | Claude (Anthropic API) | Claude through a provider and region you approve, or self-hosted | Self-hosted open model behind an OpenAI-compatible API (`llm_provider=openai_compatible`) |
| Speech | Azure AI Speech | Azure AI Speech in an approved region, or self-hosted | Self-hosted Whisper-style STT + TTS server (`*_provider=openai_compatible`) |
| Telephony | Twilio | Twilio, or a local carrier via SIP (roadmap) | Local carrier via SIP (roadmap) |
| Database | Managed PostgreSQL | PostgreSQL in region | Your PostgreSQL |

Check each provider's current regions and data-handling terms against your residency rules
before you commit to a shape. This document does not certify any provider for any
jurisdiction.

## Managed cloud

```bash
cp .env.example .env
# set ADMIN_TOKEN, SECRET_KEY, PUBLIC_BASE_URL, ANTHROPIC_API_KEY,
# AZURE_SPEECH_KEY/REGION, STT/TTS_PROVIDER=azure, TWILIO_*
docker compose up --build -d
```

## On-premises

Run three internal services next to the platform, then point it at them:

1. **Language model**: an OpenAI-compatible server (vLLM, TGI, or similar) with an
   Arabic-capable open-weights model that supports tool calling. Set
   `CALLCRAFT_LLM_PROVIDER=openai_compatible`, `CALLCRAFT_LLM_BASE_URL`, and the model names.
   Test tool calling (transfer, end call, your tools) in the test console before going live;
   open models vary a lot here.
2. **Speech-to-text**: a Whisper-family server exposing `POST /v1/audio/transcriptions`.
3. **Text-to-speech**: a server exposing `POST /v1/audio/speech` that can return raw
   pcm16 (`response_format: "pcm"`) in Arabic. Set `CALLCRAFT_TTS_SAMPLE_RATE` to its rate.

Set `CALLCRAFT_SPEECH_BASE_URL`, `STT_PROVIDER` and `TTS_PROVIDER` to `openai_compatible`.
With all three internal, no call audio, transcript, or prompt leaves your network.
`CALLCRAFT_ALLOW_PRIVATE_TOOL_URLS=true` lets agents call internal systems as tools.

## Production checklist

- PostgreSQL, not SQLite. Tables are created at start-up; there are no migrations yet,
  so back up before upgrading.
- `CALLCRAFT_ENV=production` refuses to start without `SECRET_KEY` (32+ chars) and Twilio
  credentials.
- TLS in front of the app (WebSockets need `wss://`); `PUBLIC_BASE_URL` must be the
  public HTTPS URL, or Twilio signature checks fail.
- Run one worker per process for now: live sessions and demo limits are in memory. Use
  sticky routing if you run several instances.
- Turn on PII redaction and a retention window per organisation where policy requires.
- Route outbound tool and webhook traffic through an egress proxy (DNS rebinding is not
  prevented by the built-in check).
