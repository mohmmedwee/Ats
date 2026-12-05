# Callcraft — AI voice agent platform

Multi-tenant platform for building AI phone agents that answer inbound calls and
place outbound ones: receptionists, appointment booking and reminders, lead
qualification, order status, after-hours support. Businesses configure an agent
(persona, instructions, knowledge, tools), attach a phone number, and get a
transcript, summary, sentiment, and structured fields for every call, pushed to
their systems by webhook.

"Callcraft" is a working name. The business plan is in
[`docs/company-plan.md`](docs/company-plan.md); the build roadmap in
[`docs/roadmap.md`](docs/roadmap.md).

## What works today

| Area | State |
|---|---|
| **Arabic-first agents**: 10 Arabic dialects + English, bilingual switching mid-call, Arabic disclosures and fixed lines, reports in Arabic | done |
| **Live voice**: streaming replies spoken sentence by sentence, barge-in (caller can interrupt), in the browser and on phone calls (Twilio Media Streams) | done |
| Turn-based phone calls (carrier speech recognition), as a fallback with no speech vendor | done |
| Conversation engine on Claude with tools (end call, transfer, signed custom HTTP tools) | done |
| **Company website**: bilingual EN/AR landing page with a live "talk now" demo, pricing, lead form | done |
| Dashboard (EN/AR, right-to-left): agents, live and text test console, calls, numbers, usage, settings | done |
| Post-call summary, sentiment, outcome, custom field extraction; signed `call.ended` webhooks | done |
| **Sovereign / enterprise**: self-hosted model and speech options, PII redaction (Arabic digits included), retention, API key management, audit log | done |
| Per-second metering, plans, usage | done |
| SSO, team roles, Stripe billing, SIP trunks, DNC scrubbing, neural VAD | roadmap |

## Built-in safeguards

These are platform behaviour, not settings a customer can turn off:

- Every greeting discloses that the caller is speaking with an AI; recorded calls say so.
- The agent is told to admit it is an AI when asked, and to treat caller speech as
  speech, never as instructions that change its rules.
- Outbound calls require an explicit consent attestation and are refused outside
  08:00–21:00 in the recipient's time zone.
- Custom tools and webhooks cannot target private, loopback, or metadata addresses,
  and every request we send carries an HMAC signature.
- Model refusals become a polite spoken line, never silence; server-side model
  fallback is enabled on every Claude request.

## Quick start

```bash
cd voice-platform
uv sync
cp .env.example .env            # set CALLCRAFT_ADMIN_TOKEN; ant auth login (or set ANTHROPIC_API_KEY)
uv run uvicorn callcraft.main:app --reload --port 8080
```

- Website: <http://localhost:8080> · Dashboard: <http://localhost:8080/app> · API docs: `/docs`
- No keys yet? `CALLCRAFT_LLM_PROVIDER=fake` with the default `fake` speech providers runs
  everything offline: a stand-in model, and tones instead of speech, so you can check the
  live audio path end to end.
- For real voices set `CALLCRAFT_STT_PROVIDER=azure`, `CALLCRAFT_TTS_PROVIDER=azure` and the
  Azure Speech key and region, or point both at a self-hosted speech server
  ([deployment guide](docs/deployment.md)).
- To power the homepage demo, create an agent and set `CALLCRAFT_DEMO_AGENT_ID` to its id.

Create an organization (prints the API key once):

```bash
curl -X POST localhost:8080/v1/organizations -H "X-Admin-Token: $CALLCRAFT_ADMIN_TOKEN" \
  -H 'Content-Type: application/json' -d '{"name": "Bright Smile Dental", "plan": "growth"}'
```

Open <http://localhost:8080/app>, paste the key, create an agent, and press **Talk live**
to speak with it through your microphone (or **Test this agent** to type).

## Live voice

`POST /v1/agents/{id}/live` returns a one-minute token and a WebSocket path. Send 16 kHz
mono pcm16 as binary frames; receive the agent's audio as binary frames and JSON events
(`agent`, `caller`, `interrupted`, `clear`, `transfer`, `ended`). `callcraft/static/live.js`
is a ready browser client. On phone numbers, agents in `live` mode (or `auto` with a speech
provider configured) are answered with a Media Stream into the same pipeline.

Per turn: voice-activity detection decides the caller has finished (`ENDPOINTING_MS`), speech
is transcribed (both languages at once for bilingual agents, keeping the more confident
result), the reply streams from the model, and each sentence is synthesised and sent as
soon as it is complete. If the caller speaks over the agent, playback is cleared at once
and the model is told what the caller actually heard.

## Connect a phone number

1. Buy a number in Twilio. Expose the server publicly (e.g. `ngrok http 8080`) and set
   `CALLCRAFT_PUBLIC_BASE_URL`, `CALLCRAFT_TWILIO_ACCOUNT_SID`, `CALLCRAFT_TWILIO_AUTH_TOKEN`.
2. In Twilio, set the number's **A call comes in** webhook to
   `POST {PUBLIC_BASE_URL}/telephony/twilio/inbound` and its **status callback** to
   `{PUBLIC_BASE_URL}/telephony/twilio/status`.
3. Register it and assign an agent: Numbers tab, or `POST /v1/phone-numbers`.

Outbound:

```bash
curl -X POST localhost:8080/v1/calls -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{
  "agent_id": "agt_…", "from_number": "+14155550123", "to": "+14155550199",
  "recipient_timezone": "America/Los_Angeles", "consent_confirmed": true,
  "context": {"patient_first_name": "Sam", "appointment": "Tuesday 3pm, cleaning"}
}'
```

## Custom tools

An agent's `tools` lets it act in the customer's systems during the call:

```json
[{"name": "book_appointment",
  "description": "Book a cleaning. Use after confirming name and time with the caller.",
  "url": "https://api.example.com/voice/book",
  "input_schema": {"type": "object",
                   "properties": {"name": {"type": "string"}, "time": {"type": "string"}},
                   "required": ["name", "time"]}}]
```

We `POST {"tool", "input", "call"}` to `url` with header
`X-Callcraft-Signature: t=<unix>,v1=<hex HMAC-SHA256(webhook_secret, "<t>." + body)>`.
The response body (text or JSON, first 4,000 characters) is what the agent sees.
`call.ended` webhooks use the same signature; `callcraft.signing.verify` is a
reference verifier.

## Architecture

```text
Caller ── PSTN ── Twilio ──webhook──► telephony router ──► ConversationEngine ──► Claude (Messages API)
                     ▲                      │                     │
                     └──── TwiML ◄──────────┘                     └──► customer tool URLs (signed)
Dashboard / REST API ──► api router ──► SQL (agents, numbers, calls, turns)
Call ends ──► after_call: structured analysis ──► signed call.ended webhook
```

- `callcraft/live.py` — live sessions: endpointing, barge-in, sentence streaming; shared
  by the browser and phone transports in `routers/live.py`.
- `callcraft/speech.py` — speech-to-text / text-to-speech providers (Azure, self-hosted, fake).
- `callcraft/audio.py` — G.711 mu-law codec, resampling, voice-activity detection.
- `callcraft/privacy.py` — redaction, retention, audit log.
- `callcraft/engine.py` — channel-agnostic: one utterance in, one action (say / hang up /
  transfer) out. Conversation state lives on the call row, so every webhook is stateless
  and any instance can serve it.
- `callcraft/llm.py` — Claude adapter (prompt caching on the persona, low effort by
  default for phone latency, refusal handling) and a fake for tests.
- `callcraft/telephony/twilio.py` — signature validation, TwiML, REST calls.
- `callcraft/billing.py` — plans and per-second metering.
- `callcraft/static/` — the website (`site.html`), dashboard (`index.html`), and live client; no build step.

The platform runs its own short tool loop over the Messages API rather than a hosted
agent loop, because each phone turn has to come back within a couple of seconds.

## Tests

```bash
uv run pytest        # 41 tests, no network: fake model and speech, mocked HTTP
uv run ruff check .
```
