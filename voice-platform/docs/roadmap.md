# Roadmap

## Phase 1 — MVP (done, this repository)

Multi-tenant API and dashboard, Claude conversation engine with tools, Twilio inbound and
outbound, post-call analysis, signed webhooks, metering, built-in disclosure and consent
guards. See the README.

## Phase 2 — Real-time voice, Arabic, website, sovereignty (done)

Live streaming voice with barge-in for browser and phone; Arabic dialects with bilingual
switching; bilingual public website with live demo; self-hosted model and speech
providers; redaction, retention, API keys, audit log.

Next in this area:
- Streaming speech recognition (partial results) and a neural VAD, to shorten each turn
  and handle noisy lines.
- Measure end-of-speech to first-audio latency per provider and publish the numbers.
- Pronunciation dictionaries per agent (brand names, Arabic names, places).

## Phase 2b — Speech platform (done)

Standalone speech-to-text (batch of any length with word timestamps, realtime with
partial results over WebSockets) and text-to-speech (file or streamed) APIs; dialect
detection on every transcript and dialect-following live agents; prepaid SAR credit
ledger shared by every product; no-signup website playground; Python and JavaScript
SDKs; developer section on the website.

Next in this area:
- Native streaming recognition per provider (replaces re-recognition for partials).
- Speaker diarization for batch and realtime transcripts.
- Voice cloning for brand voices: only with recorded consent from the speaker, an
  account, and a review step; never from a playground upload.
- A trained dialect classifier, evaluated on labelled calls per dialect.
- Bot protection (Turnstile/reCAPTCHA) on the playground before launch.
- A Go SDK.

## Phase 3 — Business readiness

- Payment-gateway checkout (mada, cards, Apple Pay) calling the top-up endpoint;
  low-balance alerts, auto top-up, invoices with VAT.
- Self-serve signup, team members and roles, key rotation in the UI.
- Postgres + Alembic migrations, a job queue for post-call work, per-org rate limits and
  concurrency caps per plan.
- Outbound: national and internal DNC scrubbing, opt-out registry, campaign scheduling.
- Number provisioning from the dashboard.

## Phase 4 — Vertical depth

- Templates: dental receptionist, home-services dispatcher, restaurant reservations,
  property leasing.
- Native integrations: Google/Microsoft calendars, practice-management and
  field-service scheduling, HubSpot/Salesforce.
- Knowledge from documents and websites with retrieval, instead of one text field.
- Outcome analytics: bookings, transfers, missed-intent reports, call review queue.

## Phase 5 — Enterprise

SSO (SAML/OIDC), team members and roles, audit log export, SIP trunking to local carriers,
HIPAA-ready workspace with BAAs, SOC 2 / local certifications, white-label for agencies.

## Known limits of the MVP

- Post-call work runs in-process (FastAPI background tasks); a restart can drop it.
- The SSRF guard resolves DNS before the request; DNS rebinding between the check and
  the request is not prevented. Route tool traffic through an egress proxy in production.
- Tables are created at startup; there are no migrations yet.
- No per-organization rate limits or concurrency enforcement yet (plans define them).
- Live sessions, realtime transcription sockets and the demo/playground rate limits
  live in process memory: run one worker, or use sticky routing.
- Concurrent-call limits per plan are defined but not enforced yet.
- Realtime partial results re-recognise the utterance so far (about once a second),
  which costs more provider calls than native streaming recognition.
- The energy-based VAD is tuned for clean lines; noisy environments need a neural VAD.
- Speech vendor adapters are written against their documented REST APIs but have not yet
  been exercised against live accounts.
