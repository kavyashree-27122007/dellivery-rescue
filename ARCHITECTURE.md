# Dellivery Rescue — System Architecture

Technical walkthrough reference for Dellivery's AI-powered COD NDR rescue system.

---

## 1. System Architecture Diagram

```text
  ┌────────────────────────────────┐
  │   Dellivery TMS API (Sandbox)  │
  │  GET /v1/ndr (50/page)         │
  │  GET /v1/shipments/{awb}       │
  │  GET /v1/pincodes/{pin}        │
  │  POST /reattempt /address      │
  │       /payment-mode /rto       │
  │       /opt-out                 │
  └──────────────┬─────────────────┘
                 │ Authorization: Bearer <tms_api_key>
                 │ Idempotency-Key: dlv-<awb>-<action>-<sha256[:24]>
                 ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ 1. Resilient TMS Client  (backend/tms_client.py)                    │
  │  • Multi-tenant: dynamic tms_api_key per call/instance              │
  │  • Per-key rate limiter: <= 25 RPM rolling window (under 30 RPM cap)│
  │  • Retry policy: Retry-After on 429; exp backoff + jitter on 5xx/TO │
  │  • Read-Before-Retry: re-reads GET /v1/shipments/{awb} before retry │
  │  • Full pagination across next_page until null                      │
  └──────────────┬──────────────────────────────────────────────────────┘
                 ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ 2. Safety & Compliance Layer  (backend/safety.py)                   │
  │  • Pre-LLM Opt-Out Gate: STOP / UNSUBSCRIBE / நிறுத்து / रुको       │
  │    -> immediate OPTED_OUT + TMS /opt-out (0 LLM calls)              │
  │  • Reversible PIIVault: masks names, +91 phones, emails, addresses  │
  │    into [NAME_1], [PHONE_1], [EMAIL_1], [ADDR_1] before LLM & logs  │
  │  • Post-LLM Policy Filter: blocks refund/discount/cashback/waiver/  │
  │    free-delivery promises (EN/HI/Hinglish/TA) -> safe fallback      │
  └──────────────┬──────────────────────────────────────────────────────┘
                 ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ 3. Deterministic State Machine + Gemini Flash  (backend/agent.py)   │
  │                                                                     │
  │   INIT ─► COLLECTING ─► CONFIRMING ─► WRITTEN (reattempt/addr/pay)  │
  │               │              │                                      │
  │               ├──► OPTED_OUT │ (pre-LLM deterministic gate)         │
  │               ├──► CLOSED_RTO (only after confirmation)             │
  │               └──► ESCALATED_HUMAN (abuse / reminder cap / error)   │
  │                                                                     │
  │  • Gemini structured JSON output (google-genai Interactions API,    │
  │    store=False, GEMINI_MODEL default: gemini-3.8-flash; override    │
  │    to gemini-2.5-flash via env var if desired)                      │
  │  • Native script reply matching (தமிழ், हिन्दी, Roman EN/Hinglish)  │
  │  • Pincode check: backend/pincode.py (regex + api.postalpincode.in  │
  │    + LRU cache + regex fallback) + TMS /v1/pincodes/{pin}           │
  │  • IST [today, today+3] non-Sunday slot validation                  │
  │  • Confirmation Gate: zero TMS writes until CONFIRMING + confirm    │
  └──────────────┬─────────────────────────────┬────────────────────────┘
                 │                             │
                 ▼                             ▼
  ┌──────────────────────────┐    ┌─────────────────────────────────────┐
  │ Persistence Layer        │    │ Unified FastAPI Service (main.py)   │
  │ (SQLAlchemy 2.x)         │    │  • /              React Ops Console │
  │  • brand_configs         │    │                   + WA Simulator    │
  │  • conversations         │    │  • /api/ops/*     Queue, Takeover,  │
  │  • messages              │    │                   Timeline, Metrics,│
  │  • timeline_events       │    │                   Brands, Sync NDR  │
  │ SQLite local / Postgres  │    │  • /api/eval/*    Synchronous hooks │
  │ via DATABASE_URL         │    │                   (ENABLE_EVAL_HOOKS│
  └──────────────────────────┘    │                   =true; else 403)  │
                                  │  • /health        {"status":"ok"}   │
                                  └─────────────────────────────────────┘
```

*Note on tenant key handling (`backend/session_keys.py`):* Raw `tms_api_key` values are never persisted in plaintext. Only a SHA-256 hash (`tenant_key_hash`) is stored for indexing, the live key is cached in a thread-safe per-process map, and it is optionally Fernet-encrypted into `tms_api_key_encrypted` when `SESSION_ENCRYPTION_KEY` is configured.

---

## 2. Data Model (`backend/models.py`)

Four normalized SQLAlchemy tables, compatible with both SQLite (local/WAL + FK enforcement) and PostgreSQL (`DATABASE_URL`).

| Table | Primary Key | Key Columns & Purpose |
|---|---|---|
| `brand_configs` | `id` (int) | `brand_name` (unique, indexed), `tone`, `default_language`, `max_reminders` (default `1`), `allow_prepaid_switch`, `allow_address_update`, `allow_reattempt_days` (default `3`), `allow_sunday_delivery` (default `false`), `blocked_promises_json`, `ops_contact_info`, `extra_rules` (stores `supported_languages`), `active`, `created_at`, `updated_at`. Seeded for all 10 pilot brands via `backend/seed.py`. |
| `conversations` | `id` (UUID str) | `awb` (indexed), `ndr_id`, `tenant_key_hash` (SHA-256), `tms_api_key_encrypted` (optional Fernet), `brand_name` + FK `brand_config_id`, `reason_code`, `courier_remark`, `attempt_no`, `attempted_at`, `payment_mode`, `cod_amount`, `language`, `script`, `state` (FSM enum), `control_mode` (`AI`\|`HUMAN`), `human_takeover`, `human_agent_name`, `opted_out`, `reminder_sent`, `reminder_count`, `proposed_action_json`, `resolved_action`, `tms_write_status`, `tms_idempotency_key` (unique), `pii_vault_json` (local-only reversible token map), `customer_name_masked`, `city`, `pincode`, `items_json`, `estimated_cost_inr`, `created_at`, `updated_at`, `resolved_at`. |
| `messages` | `id` (int) | FK `conversation_id` (`ON DELETE CASCADE`), `role` (`customer`\|`agent`\|`human_ops`\|`system`), `content_masked` (safe for LLM prompts & logs), `content_display` (unmasked for customer/Ops Console), `language`, `blocked_by_policy`, `policy_flags_json`, `token_usage_json`, `created_at`. |
| `timeline_events` | `id` (int) | Nullable FK `conversation_id` (`ON DELETE CASCADE`), `awb` (indexed), `event_type` (`NDR_RECEIVED`, `MESSAGE_SENT`, `CUSTOMER_REPLIED`, `PINCODE_CHECKED`, `CONFIRMATION_REQUESTED`, `TMS_WRITE_SUCCESS`, `TMS_WRITE_DEDUPED`, `TMS_WRITE_FAILED`, `OPTED_OUT`, `POLICY_GUARDRAIL_TRIGGERED`, `HUMAN_TAKEOVER`, `AI_RESUMED`, `HUMAN_REPLY_SENT`, `REMINDER_SENT`, `ESCALATED_HUMAN`), `actor` (`agent`\|`customer`\|`tms`\|`human_ops`\|`safety_filter`\|`system`), `detail` (strictly PII-safe), `metadata_json`, `created_at`. |

**Entity relationships:**
- `brand_configs` `1 ── *` `conversations` (`SET NULL` on delete so ad-hoc brands still work)
- `conversations` `1 ── *` `messages` (`CASCADE` on delete)
- `conversations` `1 ── *` `timeline_events` (`CASCADE` on delete; nullable FK also supports shipment-level events)

---

## 3. Key Engineering Trade-offs

| Decision | Trade-off Chosen | Rationale & Alternative Rejected |
|---|---|---|
| **Mandatory Confirmation Gate** | Extra turn (`COLLECTING → CONFIRMING → WRITTEN`) before every TMS write (except `OPTED_OUT`). | Prevents hallucinated dates, misread Hinglish/Tamil slots, or wrong pincodes from triggering penalized courier runs. Slightly higher turn count (usually +1 `"Yes"` / `"Haan sahi hai"`) is worth zero bad bookings. |
| **Read-Before-Retry Idempotency** | Deterministic `Idempotency-Key` **plus** `GET /v1/shipments/{awb}` check after any write timeout/5xx before retrying `POST`. | Adds 1 extra `GET` on rare ambiguous failures, but guarantees zero duplicate reschedules even if a backend proxy drops a response *after* committing. Also aborts conservatively instead of blind-retrying when state cannot be verified. |
| **Per-Key 25 RPM Rate Limiter** | Thread-safe rolling-window bucket keyed by `sha256(tms_api_key)` capped at **25 RPM** (below TMS's 30 RPM limit). | Gives 5 RPM headroom for retries/multi-instance jitter and isolates tenants during parallel automated evaluations. Avoids starving other tenants behind a single global limiter. |
| **SQLite Local / Postgres-Ready** | Single `DATABASE_URL` SQLAlchemy 2.x schema using SQLite (FK + WAL) locally and Postgres in production. | Zero local infra friction for reviewers and CI while avoiding vendor lock-in. Trade-off: Render free-tier ephemeral disk resets SQLite on restarts until `DATABASE_URL` points to managed Postgres. |
| **WhatsApp Web Simulator vs. Meta WABA** | Built-in React WhatsApp-style simulator backed directly by `/api/ops/conversations/*` instead of live Meta WhatsApp Business API onboarding. | Fits the 5-day pilot scope: lets evaluators immediately test English, Hindi, Hinglish, Tamil, and Human Takeover live with zero BSP approval/DLT template delays. Swapping in a Meta WABA webhook adapter later only touches the transport boundary around `RescueAgent`. |
| **Dual Polling vs. Webhooks** | Poll `GET /v1/ndr` (50/page) as source of truth instead of relying solely on `POST /v1/webhooks`. | Kick-off transcript explicitly flagged dropped webhook events; polling guarantees complete NDR coverage with idempotent AWB dedupe. |
| **Pre-LLM PII Vault + `store=False`** | Mask locally with reversible regex/entity tokens before Gemini calls and disable server-side interaction storage (`store=False`). | Slight regex complexity (verified 55/55 across `address_update` samples with 0 misses) in exchange for strict legal compliance: zero raw phone numbers, emails, or street addresses in third-party AI logs. |
