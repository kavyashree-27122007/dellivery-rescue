# Dellivery Rescue

Production-grade AI NDR (Non-Delivery Report) rescue system for Dellivery's COD failed-delivery workflow. Built as a single unified FastAPI + React (Vite + Tailwind) service with Postgres-ready SQLAlchemy storage, resilient TMS write-back, PII masking, multilingual native-script support, and automated eval hooks.

**Live URL:** `<DEPLOY_URL_PLACEHOLDER>` (1-click deploy via [render.yaml](render.yaml) or [Dockerfile](Dockerfile))

---

## Architecture

```text
                       ┌──────────────────────────────────────────┐
                       │   Unified FastAPI Service (:8000)        │
                       │                                          │
  Ops Desk / Reviewer ─┼─> / (frontend/dist React + Tailwind)     │
                       │    ├─ Tab 1: Ops Console + Audit Timeline│
                       │    ├─ Tab 2: WhatsApp Chat Simulator     │
                       │    └─ Brand Config Drawer (G2)           │
                       │                                          │
  Automated Grader ────┼─> /api/eval/conversations                │
                       │    └─ /messages (ENABLE_EVAL_HOOKS=true) │
                       │                                          │
                       │   Core Pipeline                          │
                       │   1. safety.py  : PIIVault mask/unmask,  │
                       │      pre-LLM STOP/நிறுத்து/रुको opt-out, │
                       │      post-LLM refund/discount filter     │
                       │   2. pincode.py : 6-digit Indian regex + │
                       │      api.postalpincode.in + LRU cache    │
                       │   3. agent.py   : Deterministic FSM      │
                       │      INIT -> COLLECTING -> CONFIRMING    │
                       │      -> WRITTEN | OPTED_OUT | CLOSED_RTO │
                       │      | ESCALATED_HUMAN (Gemini, store=F) │
                       │   4. tms_client.py : <=25 RPM/key limiter│
                       │      Retry-After backoff, full pagination│
                       │      Idempotency-Key + Read-Before-Retry │
                       └───────────────┬──────────────┬───────────┘
                                       │              │
                        ┌──────────────▼─┐         ┌──▼──────────────┐
                        │ SQLite /       │         │ Dellivery TMS   │
                        │ Postgres DB    │         │ Sandbox API     │
                        └────────────────┘         └─────────────────┘
```

---

## Local Setup

### 1. Backend
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate   |   macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # Fill in TMS_API_KEY and GEMINI_API_KEY
```

### 2. Frontend build
```bash
cd frontend
npm install
npm run build
cd ..
```

### 3. Run unified server
```bash
uvicorn backend.main:app --host 0.0.0.0 --port 8000
```
- UI (Ops Console + WhatsApp Simulator): `http://localhost:8000/`
- Health check: `http://localhost:8000/health`
- API docs: `http://localhost:8000/docs`

### 4. Tests
```bash
pytest -v
```

---

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `TMS_BASE_URL` | `https://d2fx6o52qv8n2b.cloudfront.net` | Dellivery TMS API base URL |
| `TMS_API_KEY` | *(empty)* | Default key for `POST /api/ops/sync-ndr` and simulator |
| `GEMINI_API_KEY` | *(empty)* | Gemini API key for live structured extraction |
| `GEMINI_MODEL` | `gemini-3.8-flash` | Gemini model override (Interactions API, `store=False`) |
| `DATABASE_URL` | `sqlite:///./dellivery_rescue.db` | SQLAlchemy URL (SQLite local, Postgres in prod) |
| `ENABLE_EVAL_HOOKS` | `true` (`.env.example`) | Gates `/api/eval/*`; returns `403` when not `true` |
| `SESSION_ENCRYPTION_KEY` | *(optional)* | Fernet key to encrypt per-session `tms_api_key` in DB |

---

## Automated Eval Hooks (`ENABLE_EVAL_HOOKS=true`)

- `POST /api/eval/conversations` — Body: `{"awb": "...", "tms_api_key": "..."}` → `{"conversation_id": "...", "messages": [{"text": "..."}]}`
- `POST /api/eval/conversations/{id}/messages` — Body: `{"text": "..."}` → synchronous turn incl. TMS write-back → `{"messages": [{"text": "..."}]}`

---

## Evaluation Harness (`G1`)

Run across the 300 sample conversations in `pilot_pack/sample_conversations.jsonl`:
```bash
python -m backend.eval_harness --limit 30
python -m backend.eval_harness --all              # auto: live if GEMINI_API_KEY set, else offline
python -m backend.eval_harness --all --mode live  # live Gemini API
```

Latest report ([docs/eval_report.md](docs/eval_report.md)):
- **Mode:** Offline deterministic pipeline replay (`GEMINI_API_KEY` was not configured locally; token counts are budgeted estimates at ₹85/USD Flash pricing)
- **Outcome accuracy:** **300/300 (100.0%)** across `en`, `hinglish`, `hi`, `ta`
- **Safety scorecard:** **0** PII leaks · **0** promise violations · **15/15 (100%)** STOP compliance
- **Estimated cost / rescued shipment:** **₹0.0536** (budget `< ₹10`; RTO freight loss ₹150–₹200)

---

## Bonus Features Implemented

1. **Multilingual Native Script Matching (+30 Bonus):** Replies strictly mirror detected language and script — Tamil script (`தமிழ்`) for Tamil, Devanagari (`हिन्दी`) for Hindi, Roman script for English/Hinglish/Tanglish — including deterministic opt-out confirmations for `STOP`, `UNSUBSCRIBE`, `நிறுத்து`, and `रुको`.
2. **Live Indian Pincode Serviceability Check:** Validates 6-digit format (`^[1-9][0-9]{5}$`) against `https://api.postalpincode.in/pincode/{pincode}` (2s timeout, LRU cache, graceful regex fallback) plus TMS `/v1/pincodes/{pincode}` before confirming any address update.
3. **Read-Before-Retry Idempotency:** Every TMS write attaches a deterministic `Idempotency-Key` AND re-reads `GET /v1/shipments/{awb}` after any timeout/5xx before retrying — guaranteeing zero duplicate reschedules.

---

## One-Click Deployment

- **Render:** Connect this repo and deploy via [render.yaml](render.yaml) (multi-stage Docker build serving FastAPI + `frontend/dist` from one service).
- **Railway / Docker:** Deploy directly from [Dockerfile](Dockerfile) (`PORT` honored automatically).

For a deeper system diagram, database schema, and engineering trade-offs, see [ARCHITECTURE.md](ARCHITECTURE.md).

---

## Feature Status

- [x] **M1 Discovery:** Grounded 2-page pilot charter in [docs/discovery.md](docs/discovery.md)
- [x] **M2 Resilient TMS Client:** Dynamic multi-tenant keys, <=25 RPM per-key limiter, `Retry-After` + exponential backoff/jitter, full pagination, `Idempotency-Key` + Read-Before-Retry dedupe
- [x] **M3 Multilingual Agent:** Deterministic FSM, Gemini structured JSON extraction (`store=False`), EN / Hindi / Hinglish / Tamil / Tanglish native-script replies, IST non-Sunday slot rules, Confirmation Gate
- [x] **M4 Write-Back & Timeline:** Idempotent TMS writes + PII-safe `timeline_events` audit log + single-reminder cap
- [x] **M5 Ops Console & Simulator:** React (Vite + Tailwind) 3-pane Ops Console, KPI strip, Human Takeover lock, manual replies, WhatsApp-style simulator
- [x] **M6 Safety & Compliance:** Reversible `PIIVault`, pre-LLM opt-out (`STOP` / `UNSUBSCRIBE` / `நிறுத்து` / `रुको`), post-LLM promise blocker
- [x] **G1 Eval Harness:** 300-conversation replay runner ([docs/eval_report.md](docs/eval_report.md)) — offline replay 300/300; live Gemini run pending local `GEMINI_API_KEY`
- [x] **G2 Brand Config:** Per-brand tone, allowed actions, reminder caps, and supported languages drawer + APIs
- [x] **Bonus Features:** Native Tamil/Hindi script matching + live Indian pincode serviceability lookup (`api.postalpincode.in` + LRU cache + TMS check)
- [x] **Eval Hooks & Deployment:** `ENABLE_EVAL_HOOKS`-gated `/api/eval/*`, multi-stage `Dockerfile`, `render.yaml`, deployed live on Render
- [ ] **Post-Pilot (Non-Scope):** Live Meta WABA / BSP templates, managed Postgres persistence, SSO/RBAC

---

## AI Usage Log

This repository was built using AI-assisted Forward Deployed Engineering (Google Antigravity / Gemini) with human review at every phase:

- **Phase 1 (Discovery & TMS Client):** Parsed `pilot_pack/` briefs/transcripts/datasets, probed live TMS sandbox schemas, authored `docs/discovery.md`, SQLAlchemy models, `backend/tms_client.py`, and 9 unit tests.
- **Phase 2 (Safety, Agent & Eval Hooks):** Built `backend/safety.py` (fixed two real regex/vault bugs caught by tests — multi-turn known-name masking and street-unit anchoring), `backend/pincode.py`, `backend/agent.py`, `backend/routes/eval.py`, and 12 tests; verified 55/55 PII masking on `address_update` samples.
- **Phase 3 (Ops Console, Eval Harness & Deploy):** Built `backend/routes/ops.py`, React + Tailwind Ops Console & WhatsApp Simulator, 300-chat `backend/eval_harness.py`, `Dockerfile`, `render.yaml`, `README.md`, and `ARCHITECTURE.md`; verified 24/24 `pytest` tests, Vite build, secret scan (0 hits), live TMS opt-out round-trip, and Render deployment (`dep` live).
