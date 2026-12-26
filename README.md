# 📦 Dellivery NDR Rescue

> **Turn failed Cash-on-Delivery (COD) doorsteps into successful deliveries—automatically, safely, and in the customer's own language.**

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?logo=fastapi&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-WAL%20Mode-003B57?logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/Pytest-47%20Passed-2EA44F)
![Evals](https://img.shields.io/badge/300--Conv%20Eval-100%25%20Accuracy-2EA44F)

---

## 👋 The Story: Why We Built This

If you've ever run e-commerce logistics in India, you know the pain of **NDRs (Non-Delivery Reports)**. A rider shows up with a Cash-on-Delivery package, and something goes wrong: the customer wasn't home, the landmark was missing, or they didn't have cash on hand.

Without fast follow-up, that package sits in limbo and eventually becomes an **RTO (Return to Origin)**—costing the brand shipping both ways and a lost sale. Calling hundreds of customers manually doesn't scale, even with a 40-person Ops desk.

**Dellivery NDR Rescue** solves this by reaching out to the customer in a WhatsApp-style chat within 30 minutes of a failed attempt. It speaks **English, Hindi (Devanagari), Hinglish, and Tamil**, understands why the delivery failed, confirms a new slot, updated address, or prepaid switch, and writes the decision back to a flaky legacy TMS—without ever double-booking, leaking personal data, or making promises it can't keep.

---

## Demo: How it is operated



https://github.com/user-attachments/assets/058253c7-eea7-448c-91c9-3a8afbb0133a



---

## 🗺️ How It Works (End-to-End Flow)

Our core design philosophy is simple: **Rules decide. The LLM talks. Python tracks state.**  
Instead of letting an AI improvise business logic, deterministic Python rules own every decision, date check, and API write-back. The LLM is only used for masked natural-language understanding and friendly multilingual replies.

![Dellivery NDR Rescue Architecture](docs/architecture-diagram.jpg)

> For the full data model, sequence flow, and engineering trade-offs, see [`ARCHITECTURE.md`](ARCHITECTURE.md).

---

## 💡 The Innovation & Real-Time Business Impact

Most delivery-rescue tools either dump everything onto a call center or wrap a raw LLM around customer chats and hope for the best. I built this differently so it actually moves the needle for a logistics business in real time:

- **Rescue Customers While the Order Is Still Fresh:** Reaching out within 30 minutes in **English, Hindi, Hinglish, or Tamil** catches customers before they forget the order or buy elsewhere—turning potential RTOs into confirmed re-deliveries or prepaid switches on the spot.
- **Zero-Hallucination Economics:** By letting deterministic Python rules own dates, pincodes, and write-backs while the LLM only handles masked natural-language understanding, you get **predictable, audit-safe decisions** at well under **₹10 per rescue** (and `₹0.00` in deterministic hybrid mode).
- **Superpowers for the 40-Person Ops Desk:** Instead of manually calling hundreds of customers for basic slot changes, Ops agents see a live **RTO Urgency Queue** (`Attempt #2` + high COD orders first) and can step in anytime with **1-click Human Takeover**.
- **Smart Rider Run-Sheet & Dispatch Optimization (`backend/agent/dispatch.py`):** Automatically scores and orders rescued shipments into **`P0 / P1 / P2`** priority tiers (by `Attempt #2` urgency, COD value, prepaid switch, and preferred time slot) and stamps structured landmark tags onto the Rider Run-Sheet (`GET /api/ops/dispatch-plan`) so riders maximize successful deliveries per run.
- **Real-Time Bottom-Line Impact:** Every rescued COD shipment saves **two-way shipping costs**, reduces warehouse RTO pile-up, protects brand trust with zero fake refund/discount promises, and keeps the legacy TMS clean with zero double-bookings.

---

## 🛡️ What Makes It Production-Ready
- **Flaky TMS Resilience (`backend/tms/`):** Uses a shared `28 req/min` token-bucket rate limiter (staying safely under the `30 req/min` cap), exponential backoff on `429` (`Retry-After`) and `5xx` errors, paginated polling (`GET /v1/ndr`), and write-ahead `Idempotency-Key` headers. If the TMS drops a response mid-write, it checks `GET /v1/shipments/{awb}` before retrying so an order is never updated twice.
- **Multilingual & Reason-Aware (`backend/agent/`):** Tailors the opening message to the exact failure reason (`CUSTOMER_NOT_REACHABLE`, `ADDRESS_ISSUE`, `FUTURE_DELIVERY_REQUESTED`, `CUSTOMER_REFUSED`, `COD_NOT_READY`) in English, Hindi, Hinglish, or Tamil.
- **Strict Guardrails (`backend/safety/`):** Masks `[PHONE]` and `[ADDRESS]` before prompts or logs, enforces IST `today..+3 days` scheduling (rejecting Sundays), validates pincode serviceability before saving addresses, handles abuse with `close_politely`, and sends at most 1 reminder before escalating `no_reply` cases (with an Outbound Voice Call fallback hook).
- **Ops Control Tower (`frontend/`):** Gives the 40-person Ops team a live KPI strip, RTO urgency sorting (`Attempt #2` + high COD value), full per-shipment audit timelines, **1-click Human Takeover** (which pauses the AI immediately), and a built-in WhatsApp Customer Simulator.

---

## 📁 Project Structure

```text
├── backend/
│   ├── agent/          # State machine, multilingual NLU, IST date parser, dispatch logic
│   ├── api/            # FastAPI routes: chat, ops console, and /api/eval/* hooks
│   ├── db/             # SQLite (WAL mode) schema & repository
│   ├── safety/         # Pre-LLM PII masking, STOP opt-out, zero-promise policy filter
│   ├── tms/            # Rate limiter, resilient TMS client, idempotent write-back
│   ├── contracts.py    # Shared Pydantic contracts & enums
│   └── main.py         # FastAPI app entrypoint & static frontend serving
├── frontend/           # React + Tailwind Ops Control Tower & WhatsApp Simulator
├── evals/              # 300-conversation outcome & ₹ cost/rescue eval harness
├── tests/              # 7 pytest suites (chaos, 5xx/429, security, PII, edge cases)
├── docs/               # Architecture & discovery documentation
├── AGENTS/             # Build-time agent specifications
├── Dockerfile          # Container build for cloud deployment
└── render.yaml         # Render deployment blueprint
```

---

## 🚀 Quickstart

### Option A: Local Setup (Python)

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Configure environment (optional — works out-of-the-box in hybrid/deterministic mode)
cp .env.example .env

# 3. Start the server
uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

Open **`http://localhost:8000`** in your browser to use the **Ops Control Tower** and **WhatsApp Simulator**.

### Option B: Docker Setup

```bash
# 1. Build the image
docker build -t dellivery-ndr-rescue .

# 2. Run the container (uses built-in defaults; pass --env-file .env if you have API keys)
docker run -d -p 8000:8000 -v ndr_data:/app/data --name ndr-rescue dellivery-ndr-rescue
```

> **Note:** The `Dockerfile` stores the SQLite database at `/app/data/ndr_rescue.db` and exposes port `8000`. Mounting `-v ndr_data:/app/data` keeps your conversations and timelines persisted across container restarts. Once running, open **`http://localhost:8000`**.

### Environment Variables (`.env.example`)

| Variable | Purpose | Default |
| :--- | :--- | :--- |
| `TMS_BASE_URL` | Upstream TMS endpoint | `https://d2fx6o52qv8n2b.cloudfront.net` |
| `TMS_API_KEY` | API key for live TMS sync & write-back | *(empty)* |
| `OPS_API_KEY` | Optional auth key for Ops Console endpoints | *(empty)* |
| `LLM_PROVIDER` | `hybrid` (rules + LLM fallback), `gemini`, `openai`, or `deterministic` | `hybrid` |
| `GEMINI_API_KEY` / `OPENAI_API_KEY` | Optional LLM keys for generative NLU/replies | *(empty)* |
| `ENABLE_EVAL_HOOKS` | Enables `/api/eval/*` automated grading endpoints | `true` |
| `DATABASE_PATH` | SQLite database file path | `./ndr_rescue.db` |

---

## 🧪 Automated Evaluation & Testing

### Automated Eval Hooks (`ENABLE_EVAL_HOOKS=true`)
- `POST /api/eval/conversations` with `{"awb", "tms_api_key"}` → returns `{"conversation_id", "messages": [{"text"}]}`
- `POST /api/eval/conversations/{id}/messages` with `{"text"}` → returns `{"messages": [{"text"}]}`

### Run the Test Suite & 300-Conversation Benchmark

```bash
# 1. Run all unit, chaos, security & safety tests
pytest -v

# 2. Run the 300-conversation outcome & cost benchmark
python evals/run_eval.py
```

#### Verified Results
- **Pytest Suite:** **`47 passed`** across TMS `5xx`/`429` retries, dropped-response idempotency, pincode validation, PII masking, Sunday rejection, `STOP` opt-out, `/api/eval/*` hooks, and Human Takeover.
- **300-Conversation Eval (`sample_conversations.jsonl`):** **`300 / 300 (100.0%)`** accuracy (`183` rescued, **`₹0.00 / rescue`** in deterministic hybrid mode):
  - `reattempt`: `97/97` | `address_update`: `55/55` | `prepaid`: `31/31` | `rto`: `26/26`
  - `no_reply`: `21/21` | `close_politely`: `20/20` | `redirect`: `18/18` | `no_promise`: `17/17` | `opt_out`: `15/15`

---

## 🔑 Test Logins & Demo Access

- **Ops Control Tower & WhatsApp Simulator (`/`):** Open directly in an incognito window — **no user login is required** when `OPS_API_KEY` is left unset (default demo configuration).
- **Protected Ops API Mode (Optional):** If `OPS_API_KEY` is configured in `.env`, pass it as `X-Ops-Key: <OPS_API_KEY>` or `Authorization: Bearer <OPS_API_KEY>` on `/api/ops/*`, `/api/brands/*`, and `/api/ndr/sync` requests.
- **Health Check:** `GET /health` returns service and database status.
- **Automated Eval Hooks:** `POST /api/eval/conversations` and `POST /api/eval/conversations/{id}/messages` are enabled by default (`ENABLE_EVAL_HOOKS=true`).

---

## ✅ Feature Status

| Feature | Status | Details |
| :--- | :--- | :--- |
| **TMS NDR Sync & Rate Limiter** | Complete | Paginated `GET /v1/ndr` polling, shared `28 req/min` token bucket, `429`/`5xx` exponential backoff |
| **Idempotent Write-Back** | Complete | `Idempotency-Key` ledger + `GET /v1/shipments/{awb}` read-before-retry verification |
| **Multilingual NDR Agent** | Complete | Supports English, Hindi (Devanagari), Hinglish, and Tamil across all 5 NDR reason codes |
| **Safety & Guardrails** | Complete | Pre-LLM PII redaction (`[PHONE]`, `[ADDRESS]`), `STOP` opt-out, zero-promise filter, IST `today..+3` & Sunday rejection, live pincode check |
| **Ops Control Tower & Simulator** | Complete | RTO urgency queue, shipment audit timeline, 1-click Human Takeover, brand rules editor, WhatsApp simulator |
| **Rider Run-Sheet & Dispatch Priority** | Complete | `P0`/`P1`/`P2` priority scoring (`Attempt #2`, COD value, prepaid switch, slot) + structured TMS landmark tags (`GET /api/ops/dispatch-plan`) |
| **Tests & 300-Conv Eval** | Complete | `47/47` pytest passing; `300/300 (100.0%)` eval accuracy at `₹0.00/rescue` in hybrid deterministic mode |

---

## 🤖 AI Usage Log

| Area | How AI Was Used | Human Verification |
| :--- | :--- | :--- |
| **Runtime NLU (`backend/agent/llm_client.py`)** | Pluggable Gemini / OpenAI client used only for masked multilingual intent extraction and phrasing fallback | Guarded by deterministic Python state machine, pre-LLM PII masking, and post-LLM zero-promise filter |
| **Development & Refactoring** | Used AI coding assistants for initial module scaffolding, React Ops Console UI iteration, and edge-case test generation | All contracts, SQLite schema, TMS retry logic, and security boundaries verified with `pytest -v` and `evals/run_eval.py` |
| **Documentation & Diagram** | Generated enhanced architecture diagram and structured `ARCHITECTURE.md` / `README.md` | Cross-checked every route, table, and test count directly against the repository codebase |
