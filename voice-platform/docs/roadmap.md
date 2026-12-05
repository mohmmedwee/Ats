# Roadmap

## Phase 1 — MVP (done, this repository)

Multi-tenant API and dashboard, Claude conversation engine with tools, Twilio inbound and
outbound, post-call analysis, signed webhooks, metering, built-in disclosure and consent
guards. See the README.

## Phase 2 — Real-time voice

The current channel is turn-based: the carrier recognises speech, we reply with text it
speaks. It is simple and robust but adds roughly 1.5–3 s per turn and cannot be
interrupted. Phase 2 adds a streaming channel next to it:

- Twilio Media Streams (WebSocket, 8 kHz mu-law) into our own pipeline.
- Streaming speech-to-text with endpointing; streaming Claude responses; streaming
  text-to-speech, sentence by sentence.
- Barge-in: stop speaking when the caller talks.
- Target: under one second from end of caller speech to first agent audio.
- Reuses `ConversationEngine` unchanged; only the channel is new.

## Phase 3 — Business readiness

- Stripe subscriptions and metered usage from `billing.py`.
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

SSO, audit log export, data residency, HIPAA-ready workspace with BAAs, SOC 2,
white-label for agencies, SIP trunking for contact centres.

## Known limits of the MVP

- Post-call work runs in-process (FastAPI background tasks); a restart can drop it.
- The SSRF guard resolves DNS before the request; DNS rebinding between the check and
  the request is not prevented. Route tool traffic through an egress proxy in production.
- Tables are created at startup; there are no migrations yet.
- No per-organization rate limits or concurrency enforcement yet (plans define them).
