# 📦 Dellivery NDR Rescue

> **Turn failed Cash-on-Delivery (COD) doorsteps into successful deliveries—automatically, safely, and in the customer's own language.**

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688?logo=fastapi&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-WAL%20Mode-003B57?logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/Pytest-102%20Passed-2EA44F)
![Evals](https://img.shields.io/badge/300--Conv%20Eval-100%25%20Accuracy-2EA44F)

---

## 👋 The Story: Why We Built This

If you've ever run e-commerce logistics in India, you know the pain of **NDRs (Non-Delivery Reports)**. A rider shows up with a Cash-on-Delivery package, and something goes wrong: the customer wasn't home, the landmark was missing, or they didn't have cash on hand.

Without fast follow-up, that package sits in limbo and eventually becomes an **RTO (Return to Origin)**—costing the brand shipping both ways and a lost sale. Calling hundreds of customers manually doesn't scale, even with a 40-person Ops desk.

**Dellivery NDR Rescue** targets contact within 30 minutes of a failed attempt. The web chat supports English, Hindi, Hinglish and Tamil. Customers can confirm a delivery slot, correct an address, switch to prepaid or request a return. The TMS records the change and the desk can take over the conversation.

---

## Demo: How it is operated



https://github.com/user-attachments/assets/058253c7-eea7-448c-91c9-3a8afbb0133a



---

## 🗺️ How It Works (End-to-End Flow)

Our core design philosophy is simple: **Rules decide. The LLM talks. Python tracks state.**  
Instead of letting an AI improvise business logic, deterministic Python rules own every decision, date check, and API write-back. The optional model receives predefined cues and structured scheduling details. Approved templates control customer-facing commitments.

![Dellivery NDR Rescue Architecture](docs/architecture-diagram.jpg)

> For the full data model, sequence flow, and engineering trade-offs, see [`ARCHITECTURE.md`](ARCHITECTURE.md).

---

## Pilot workflow and outcome measurement

- The web inbox connects a customer to the same conversation the desk sees. A locally simulated case is labeled as such. To exercise a sandbox shipment, sync with a configured TMS key and open its AWB from the simulator.
- Chat, evaluation and desk actions share a write service. A confirmed proposal moves to `WRITING`. A verified result publishes the success message. Uncertain results remain available for read-back and operator review.
- The dispatch plan includes verified re-attempts and address changes. Payment-mode changes alone do not schedule a run.
- Pilot metrics exclude simulator, seed and evaluation cases. A verified change becomes a rescue only after a delivered status. The console uses an empty value for unavailable cost and savings figures. The pilot needs measured channel, infrastructure and desk costs to calculate a full cost per rescue.

## Reliability and safety
- **Flaky TMS Resilience (`backend/tms/`):** Uses a shared `28 req/min` rolling-window limiter (staying safely under the `30 req/min` cap), exponential backoff on `429` (`Retry-After`) and `5xx` errors, paginated polling (`GET /v1/ndr`), and write-ahead `Idempotency-Key` headers. If the TMS drops a response mid-write, it checks `GET /v1/shipments/{awb}` before retrying. It checks both date and slot for re-attempts and all four address fields for corrections.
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
├── frontend/           # HTML + Tailwind Ops Control Tower & WhatsApp Simulator
├── evals/              # 300-conversation outcome & ₹ cost/rescue eval harness
├── tests/              # pytest suites (chaos, 5xx/429, security, PII, edge cases)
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
| `ENABLE_EVAL_HOOKS` | Enables `/api/eval/*` automated grading endpoints | `false` |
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

# 3. Replay both eval endpoints against an isolated mock TMS
python evals/replay_fde.py
```

#### Verified local results

- **102 tests passed** with one Starlette TestClient deprecation warning.
- **300/300** in the original deterministic grader. Its 183 candidate rescue actions incurred ₹0 in model usage during this run.
- **300/300** in the stricter offline API replay, including 55 exact street, landmark and PIN matches, 97 correct dates and slots, 11 blocked malformed PINs and 224 keyed mock writes. All 21 silence cases produced one reminder and a silent handoff.

The replay uses a fixed IST clock, in-memory SQLite, a six-digit serviceability stub and successful mock write responses. Fault injection runs separately in pytest. Delivery outcomes and live costs require field data.

## 🔑 Test Logins & Demo Access

- **Ops Control Tower & WhatsApp Simulator (`/`):** Open directly in an incognito window — **no user login is required** when `OPS_API_KEY` is left unset (default demo configuration).
- **Protected Ops API Mode:** The web console uses a one-hour HTTP-only session. For direct API access, pass the configured key as `X-Ops-Key: <OPS_API_KEY>` or `Authorization: Bearer <OPS_API_KEY>` on `/api/ops/*`, `/api/brands/*`, and `/api/ndr/sync` requests.
- **Customer inbox:** The start route returns a `chat_token`. Pass it as `X-Chat-Token` to read messages, send a turn or simulate a timeout.
- **Health Check:** `GET /health` checks the database. `GET /ready` reports worker status and the revision.
- **Automated Eval Hooks:** `POST /api/eval/conversations` and `POST /api/eval/conversations/{id}/messages` require `ENABLE_EVAL_HOOKS=true`. The assessment deployment sets this explicitly.

---

## ✅ Feature Status

| Feature | Status | Details |
| :--- | :--- | :--- |
| **TMS NDR Sync & Rate Limiter** | Complete | Paginated `GET /v1/ndr` polling, shared `28 req/min` rolling window, `429`/`5xx` exponential backoff |
| **Idempotent Write-Back** | Complete | `Idempotency-Key` ledger + `GET /v1/shipments/{awb}` read-before-retry verification |
| **Multilingual NDR Agent** | Complete | Supports English, Hindi (Devanagari), Hinglish, and Tamil across all 5 NDR reason codes |
| **Safety & Guardrails** | Complete | Pre-LLM PII redaction (`[PHONE]`, `[ADDRESS]`), `STOP` opt-out, zero-promise filter, IST `today..+3` & Sunday rejection, live pincode check |
| **Ops Control Tower & Simulator** | Complete | RTO urgency queue, shipment audit timeline, 1-click Human Takeover, brand rules editor, WhatsApp simulator |
| **Rider Run-Sheet & Dispatch Priority** | Complete | `P0`/`P1`/`P2` priority scoring (`Attempt #2`, COD value, prepaid switch, slot) + structured TMS landmark tags (`GET /api/ops/dispatch-plan`) |
| **Tests & 300-Conv Eval** | Complete | 102 tests passed and both deterministic evaluations passed 300/300 |

---

## 🤖 AI Usage Log

| Area | How AI Was Used | Human Verification |
| :--- | :--- | :--- |
| **Runtime NLU (`backend/agent/llm_client.py`)** | Pluggable Gemini / OpenAI client used only for masked multilingual intent extraction and phrasing fallback | Guarded by deterministic Python state machine, pre-LLM PII masking, and post-LLM zero-promise filter |
| **Development & Refactoring** | Used AI coding assistants for initial module scaffolding, Ops Console UI iteration, and edge-case test generation | All contracts, SQLite schema, TMS retry logic, and security boundaries verified with `pytest -v` and `evals/run_eval.py` |
| **Documentation & Diagram** | Generated enhanced architecture diagram and structured `ARCHITECTURE.md` / `README.md` | Reviewed the documented workflow against the implementation and local test results |
