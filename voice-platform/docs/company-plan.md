# Callcraft — company plan

*Working name. Draft v0.2, December 2026. Market figures and vendor prices below are
assumptions to verify before they go in front of investors; they are labelled as such.*

## 1. One line

Arabic-first AI voice agents, for phone and web, that speak the way customers in the Gulf
and wider Arab world actually talk, and that can run entirely inside the customer's own
country or data centre.

## 2. The problem

Service businesses lose revenue on the phone. Calls arrive while staff are with
customers, after hours, and in bursts. Each missed call is a missed booking, and front-desk
staff are expensive and hard to retain. Existing options are poor:

- **Voicemail and IVR menus**: callers hang up, and nothing gets booked.
- **Answering services**: per-call or per-minute human cost, scripted, little system access.
- **Developer voice-AI platforms**: powerful, but they assume an engineering team to wire
  up telephony, prompts, tools, and compliance.

## 3. The product

A platform with two faces over one engine:

1. **For businesses (no-code).** Pick a template (dental receptionist, home-services
   dispatcher, restaurant reservations, property leasing), edit what the agent knows,
   test it in the browser, attach a number. Every call produces a transcript, summary,
   sentiment, and the fields that matter (name, requested time, issue), sent to their
   calendar, CRM, or inbox.
2. **For developers (API).** The same agents over REST: create agents, place outbound
   calls with per-call context, receive signed webhooks, give agents tools that call
   your endpoints mid-conversation.

What is built today is in the [README](../README.md); what comes next is in the
[roadmap](roadmap.md).

### Why customers will trust it

Trust is the product. Built into the platform rather than left to configuration:

- The agent always says it is an AI, and admits it when asked.
- It answers only from the business's own knowledge; when it doesn't know, it says so
  and offers a transfer.
- Recording is announced; outbound calling requires consent attestation and respects
  calling hours.
- Caller speech can never rewrite the agent's rules.

## 4. Market focus: Arabic-first, GCC first

Most voice-AI platforms are built English-first; Arabic support is usually formal Modern
Standard Arabic with a single voice. Callers in Riyadh, Dubai or Cairo speak dialect, switch
to English mid-sentence, and expect local courtesy. Large buyers in the region (government,
banks, healthcare, telecoms) also increasingly require data to stay in-country.

Our wedge is the combination: dialect-native agents (Saudi, Gulf, Egyptian, Levantine,
Moroccan), live interruptible conversation, and a deployment that can be fully sovereign.

**Beachhead: Saudi Arabia, then the UAE and the rest of the GCC.**

| Segment | Why first | First use case |
|---|---|---|
| Private clinics and hospital groups | High call volume, clear booking outcome | Appointments, reminders, after-hours |
| Real estate developers and brokers | Lead volume, bilingual callers | Lead qualification, viewings |
| Banks and fintechs | Large contact centres, residency requirements | FAQs, application status, routing (on-prem) |
| Government entities and service centres | Scale, Arabic-first mandate | Service information, appointment booking |
| Retail and delivery | Repetitive status calls | Order status, delivery windows |

Go-to-market adds regional system integrators and telecom operators as channels, since
they own enterprise relationships and can host sovereign deployments.

## 4b. Secondary market (original plan)

**Beachhead: appointment-driven local services in the US**, starting with dental and
medical-adjacent clinics (non-clinical scheduling only), then home services (HVAC,
plumbing, electrical).

Why: high call volume, a clear "booked appointment" outcome to measure, a known
per-appointment value (hundreds of dollars), and standard scheduling systems to
integrate with.

| Segment | Calls / month (assumed) | Value of a booked call (assumed) | First integration |
|---|---|---|---|
| Dental practice (1–3 chairs) | 600–1,500 | $150–$1,000+ patient value | practice-management calendars |
| Home services (5–30 techs) | 800–3,000 | $200–$2,000 job | field-service scheduling tools |
| Property management | 500–2,000 | leasing lead | leasing CRMs |

Expansion: multi-location groups and franchises, then agencies and BPOs who resell
under their own brand (white-label tier).

## 5. Pricing

Usage-based with platform tiers, billed per second (implemented in `callcraft/billing.py`):

| Plan | Monthly | Included minutes | Overage / min | Concurrent calls |
|---|---|---|---|---|
| Starter | $0 | — | $0.14 | 5 |
| Growth | $499 | 5,000 | $0.11 | 25 |
| Scale | $1,999 | 25,000 | $0.09 | 100 |
| Enterprise | custom | custom | from $0.07 | 500+ |

Add-ons later: HIPAA-ready workspace, premium voices, white-label, dedicated numbers.

Framing for the buyer: a 2,000-minute month on Starter is about $280, against a
part-time receptionist or an answering service charging per call. Sell on booked
appointments, not minutes.

## 6. Unit economics (assumptions to verify)

Cost per connected minute, current turn-based telephony channel:

| Component | Assumed cost / min | Notes |
|---|---|---|
| Telephony (carrier minutes + number) | $0.010–0.020 | inbound vs outbound, US |
| Speech recognition (carrier speech gather) | $0.02–0.05 | largest variable; verify current rates |
| Text-to-speech (carrier neural voices) | $0.005–0.015 | |
| Language model | $0.015–0.03 | ~4 turns/min on Claude Opus 5.5 at low effort, persona cached |
| Infrastructure, support, payment fees | $0.005–0.01 | |
| **Total COGS** | **~$0.055–0.125** | |

At $0.11–0.14 list that is a thin-to-moderate gross margin on the turn-based channel.
The streaming channel (own STT/TTS contracts, roadmap phase 2) is the main margin lever,
targeting COGS of $0.04–0.06/min and 55–65% gross margin. Prompt caching and per-agent
effort tuning are the model-side levers; model choice per agent is already configurable.

## 7. Competition

The category is crowded at the developer layer (API-first voice-agent platforms such as
Vapi, Retell AI, Bland AI) and growing at the no-code layer (e.g. Synthflow), with
vertical players in dental and home services, plus legacy answering services and contact
centre vendors adding AI.

In the GCC, expect competition from national AI champions building Arabic models and
voice products (for example HUMAIN in Saudi Arabia), from telecom operators, and from
contact-centre vendors localising their products. We have not verified their current
voice-agent offerings; research them before positioning against them. Partnering (for
example, running on a national Arabic model in sovereign deployments) may beat competing.

Where we intend to win:

1. **Vertical templates that work on day one**, with the integrations a dental office or
   plumber already uses, rather than a blank prompt box.
2. **Trust by default**: disclosure, consent, grounded answers, and auditable
   transcripts are platform guarantees, which matters to regulated and reputation-sensitive
   buyers.
3. **Outcome reporting**: bookings and revenue recovered, not minutes used.

## 8. Go to market

1. **Founder-led sales to 20 design-partner clinics** in one metro: free setup, 60 days at
   cost, weekly call reviews. Goal: a reference case with a measured booking lift.
2. **Vertical partnerships**: practice-management and field-service software vendors,
   dental consultants, marketing agencies already selling to these businesses.
3. **Self-serve funnel**: "call our demo agent" on the homepage, templates, a free test
   console; credit card for Starter.
4. **Agency / white-label channel** once the product is stable.

## 9. Compliance and risk

| Area | Position |
|---|---|
| Saudi data protection (PDPL) and sector rules | Personal data in call recordings and transcripts falls under the PDPL; government and regulated-sector buyers add their own cloud and residency controls. The on-premises and in-region deployments, redaction and retention exist for this. Get Saudi counsel to confirm obligations per sector before launch. |
| Telecom rules in the GCC | Outbound and automated calling rules differ by country and carrier; launch inbound first and confirm outbound rules with local counsel and carrier partners. |
| Outbound AI calls (US TCPA) | The FCC has ruled AI-generated voices count as "artificial" voices, so prior express consent is required. We require consent attestation per call, enforce calling hours, and will add DNC scrubbing and an opt-out registry before scaling outbound. |
| Call recording | Several US states require all-party consent. Recording is off by default and always announced when on. |
| AI disclosure | Always disclosed in the greeting and on request; a growing number of jurisdictions require it. |
| Health data | Clinics start with scheduling only. A HIPAA-ready tier needs BAAs with every subprocessor (carrier, model provider, hosting) before any PHI flows. |
| Model errors | Agents answer from customer-supplied knowledge only; transcripts are reviewable; humans are one transfer away. |
| Abuse (spam, scams) | Outbound is gated by plan, consent attestation, verified numbers, and per-org rate limits; we review high-volume accounts. |

Get a telecom/privacy lawyer to review the outbound flow before launch.

## 10. Team and hiring

First 18 months, in order:

1. Founding engineer, real-time audio and telephony (streaming channel, latency).
2. Founding engineer, product and integrations (templates, calendars, CRMs).
3. Founding go-to-market lead with vertical experience (dental or home services).
4. Customer success / solutions, who also writes and tunes templates.

## 11. Milestones

| When | Milestone |
|---|---|
| Month 0–2 | Platform (this repo) in production with live Arabic voice; 5 Saudi design partners live on inbound |
| Month 3–4 | Latency and dialect quality measured on real calls; calendar integrations; first sovereign pilot with an enterprise or government entity |
| Month 5–6 | Stripe billing, self-serve signup, templates; outbound reminders with DNC scrubbing |
| Month 7–12 | Home-services vertical; SOC 2 Type I; HIPAA-ready tier; $50k MRR target |

## 12. What we need to raise

A pre-seed sized to reach the month-12 milestones with four to five people, and
compute and carrier spend for design partners. Final number depends on verified COGS
and the design-partner results; set it after month 2.
