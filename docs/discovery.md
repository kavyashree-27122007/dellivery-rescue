# Dellivery Rescue — Discovery & Pilot Charter

**Prepared by:** Forward Deployed Engineering (5-Day Placement)  
**Source:** Client Brief (`Ritu Malhotra`) & Kick-off Call (`Ritu`, `Karan`, `Fatima`)  
**Dataset Baseline:** 2,000 COD NDR events across 10 D2C brands & 10 cities; 300 labeled multilingual conversations.

---

## 1. Users & Stakeholders

| Stakeholder | Role | Primary Need |
|---|---|---|
| **Ritu Malhotra** | Head of Last-Mile Ops (Sponsor) | Cut pilot RTO from 31% to <24%, prove <₹10 cost per rescued shipment, Friday live demo with rescue ROI. |
| **Fatima** | NDR Desk Lead (40-person Gurugram team) | Single console to monitor all chats, handle no-replies/escalations, and take over any conversation instantly. |
| **Karan** | TMS Engineer | Respect 30 RPM legacy rate limit, poll NDR feed (don't trust flaky webhooks), validate pincodes, send `Idempotency-Key` on all writes. |
| **D2C Brands (10 in pilot)** | Payers (e.g., Wakefit, boAt, Plum, Bewakoof, Snitch, Mamaearth) | Lower ₹150–₹200 RTO freight loss; zero unauthorized refunds, discounts, or free-delivery promises. |
| **End Customers** | COD Recipients (Tier-1/2 India) | Fast, polite chat resolution in English, Hindi, Hinglish, or Tamil; immediate `STOP` opt-out compliance. |
| **Legal & Compliance** | Risk Gatekeeper | Zero customer phone numbers/addresses in third-party LLM prompts or AI logs; strict opt-out enforcement. |

---

## 2. Today's Manual NDR Workflow & Bottlenecks

1. **Trigger:** ~18% of COD orders fail on first attempt (median COD value ₹899, range ₹199–₹1,649). In the 2,000-event sample, failure reasons break down as:
   - `CUSTOMER_NOT_REACHABLE`: 37.9% (757)
   - `ADDRESS_ISSUE`: 23.1% (462 — pincode mismatch 176, missing house no. 151, landmark 135)
   - `FUTURE_DELIVERY_REQUESTED`: 13.5% (270)
   - `CUSTOMER_REFUSED`: 13.3% (266 — refused at door 136, "not ordered" 130)
   - `COD_NOT_READY`: 12.3% (245)
2. **Manual Chase:** 40 ops agents in Gurugram dial customers from static spreadsheets.
3. **Bottlenecks:**
   - **Low reach (35%) & late contact:** Agents often reach buyers *after* the courier has already initiated RTO.
   - **Language friction:** `preferred_language` is missing on 30.7% (613/2,000) of events; buyers reply in Hinglish (~half of North India), native Tamil (TN), and Devanagari Hindi (UP/Bihar).
   - **Bad addresses & silent TMS failures:** Frequent wrong pincodes; legacy vendor retries without idempotency caused duplicate courier bookings last quarter (courier penalty).
   - **Brand billing risk:** Manual negotiation led to an unapproved 10% discount last year that the brand billed back to Dellivery.
   - **Compliance exposure:** Ad-hoc spreadsheets risk leaking phone numbers/addresses and re-messaging opted-out buyers.

---

## 3. Success Metrics & Unit Economics

| Metric | Current Baseline | 4-Week Pilot Target | Tracking Source |
|---|---|---|---|
| **RTO Rate (pilot brands)** | 31% | **< 24%** | TMS shipment final status |
| **Re-attempt Success Rate** | — | **> 70%** | TMS next-attempt outcome |
| **Median Time-to-Resolve** | Spreadsheet / >24h | **< 2 hours** (outreach < 30 min) | `attempted_at` -> `resolved_at` |
| **Unit Cost / Rescued Shipment** | Manual desk labor | **< ₹10** (vs. **₹150–₹200** RTO freight) | LLM tokens + messaging + infra vs. rescues |
| **Duplicate Re-attempts** | >0 (penalty incident) | **0** | Idempotency keys + read-before-retry audit |
| **Policy / PII / Opt-out Violations** | Unmonitored | **0** | Automated eval suite + audit timeline |

*Note on unit economics:* At Gemini 2.5 Flash pricing plus messaging, AI rescue targets well under ₹10 per rescued shipment—a 15×–20× return against ₹150–₹200 two-way RTO freight (exact token cost logged per message).

---

## 4. 5-Day Pilot Scope vs. Explicit Non-Scope

### In Scope (Days 1–5)
- **Resilient TMS Integration:** Polled paginated NDR feed (`GET /v1/ndr`), shipment lookup, pincode validation, and idempotent write-backs (`reattempt`, `address`, `payment-mode`, `rto`, `opt-out`) capped at 25 RPM per key.
- **Safety & Compliance Layer:** Reversible PII masking before LLM calls/logs, deterministic opt-out interceptor (`STOP` / `रुको` / `நிறுத்து` + phrases), post-LLM promise blocker (no refunds/discounts/free delivery).
- **Multilingual Rescue Agent:** Deterministic state machine (`INIT -> COLLECTING -> CONFIRMING -> WRITTEN | OPTED_OUT | CLOSED_RTO | ESCALATED_HUMAN`) covering English, Hindi, Hinglish, and Tamil; 1-reminder cap on no-reply; polite non-argumentative exit on abuse; Confirmation Gate before every TMS write.
- **Eval Hooks & Replay Harness:** Synchronous `/api/eval/conversations` hooks gated by `ENABLE_EVAL_HOOKS=true`, validated against the 300-conversation sample set.
- **Ops Console & Simulator:** React + Tailwind live view of NDRs, chat transcripts, shipment timelines, Human Takeover lock, and rescue ROI dashboard; WhatsApp-style customer chat simulator.

### Explicit Non-Scope (Post-Pilot)
- Live WhatsApp Business API / BSP onboarding, DLT templates, and outbound telephony/IVR.
- Payment gateway orchestration (TMS sends the prepaid link; we only switch `payment-mode`).
- Issuing refunds, brand discounts, coupons, or editing order SKUs/quantities.
- Real-time webhook-only ingestion (we poll as the source of truth because webhooks drop events).
- Multi-region HA deployment, SSO/RBAC, or courier mobile app changes (Postgres-ready schema is included for future rollout).

---

## 5. Top Risks & Architectural Mitigations

| Risk | Impact | Architectural Mitigation |
|---|---|---|
| **Duplicate TMS reschedules** on timeout/5xx | Courier penalty, angry customer | Deterministic `Idempotency-Key` header + **Read-Before-Retry**: re-fetch `GET /v1/shipments/{awb}` after any write timeout/5xx and abort retry if mutation already landed. |
| **TMS 429 throttling & 5xx flakiness** | Dropped rescues, eval timeouts | Per-API-key token bucket capped at **25 RPM** (buffer under 30 RPM limit), honoring `Retry-After`, plus exponential backoff with jitter on 429/5xx/timeouts. |
| **PII leakage to LLM / logs** | Legal breach | Mask names, phones, and street addresses into reversible local tokens before any Gemini call or log line; vault stays local for outbound unmasking/TMS write-back. |
| **Unauthorized promises or opt-out misses** | Brand bill-backs / legal penalty | Deterministic pre-LLM `STOP`/multilingual opt-out interceptor; post-LLM regex/policy filter blocking refund/discount/free-delivery commitments. |
| **Unserviceable pincode or invalid slot** | TMS 4xx write rejection, failed run | Validate Indian 6-digit format + call `GET /v1/pincodes/{pincode}` before address write; enforce IST `[today, today+3]` non-Sunday dates & `{morning, afternoon, evening}` slots. |
| **Abusive / off-topic / "never ordered" chats** | Brand damage, wasted turns | Mandatory Confirmation Gate before writes; polite zero-write close on abuse; off-topic redirect; confirm RTO cleanly without arguing on persistent "never ordered". |
| **Agent hijacking human-owned chats** | Double messaging, confusion | Persisted `human_takeover` lock on `conversations`; agent immediately stands down when enabled in Ops Console. |
