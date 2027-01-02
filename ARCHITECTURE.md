# System Architecture — Dellivery NDR Rescue

## 1. How We Landed on This Architecture

When there is a Cash-on-Delivery (COD) and the delivery is failed due to customer problems and a Non-Delivery Reports (NDRs) fail for predictable operational reasons: the customer wasn't home, the landmark was missing, cash wasn't ready, or they wanted a future slot. Left untouched, those shipments turn into costly Return-to-Origin (RTO) losses.

When designing an automated rescue system for a **40-person Ops desk** sitting in front of a **flaky legacy TMS**, four real-world constraints shaped every architectural decision:

1. **Unreliable Upstream TMS:** The legacy TMS enforces a strict **30 req/min** rate limit, drops webhooks, returns intermittent `5xx` / `429` errors, and can time out mid-write—meaning blind retries risk double-booking a reattempt or corrupting shipment state.
2. **Zero Tolerance for Hallucinated Promises:** A generic LLM chatbot cannot be trusted to invent delivery dates, promise refunds/discounts, accept unserviceable pincodes, or accidentally book a Sunday delivery.
3. **Multilingual Reality at < ₹10/Rescue:** Indian COD customers reply in **English, Hindi (Devanagari), Hinglish, and Tamil**, often with mixed scripts, emojis, or short confirmations (`"Haan sahi hai"`, `"Ok"`, `"STOP"`). Running a heavy multi-agent LLM loop on every turn would blow past unit-economics targets.
4. **Seamless Human-in-the-Loop:** Ops agents need an urgency-sorted queue (`Attempt #2` + high COD orders first) and **1-click Human Takeover** that immediately silences automation.

**Core Design Principle:** *Deterministic Python owns state, dates, pincodes, policy gates, and TMS write-backs. The LLM is strictly scoped to masked natural-language understanding (NLU) and multilingual phrasing.*

---

## 2. Tech Stack

| Layer | Technology | Rationale |
| :--- | :--- | :--- |
| **Backend & API** | **Python 3.11+ / FastAPI** | Async I/O (`httpx`) for rate-limited TMS calls, Pydantic v2 contract validation, and unified serving of APIs, eval hooks, and static frontend assets. |
| **State & Audit Store** | **SQLite (`WAL` Mode)** | Zero-ops single-file persistence with `busy_timeout=5000`, foreign keys, and atomic transactions for idempotency keys, timelines, and token cost ledgers. |
| **Conversation & NLU** | **Hybrid State Machine + Pluggable LLM (Gemini / OpenAI)** | Deterministic fast-paths handle `STOP`, confirmations, abuse, IST dates, and pincodes at `₹0`; compact masked LLM calls handle ambiguous multilingual turns. |
| **Ops Console & Simulator** | **React + Vite + Tailwind CSS** | Single-URL Ops Control Tower (urgency queue, timeline, 1-click takeover) paired with a live WhatsApp-style customer simulator. |
| **Verification & Evals** | **Pytest + 300-Conversation Harness** | Chaos unit tests (`5xx`/`429`, dropped responses, PII leaks) plus a deterministic 300-conversation outcome and `₹/rescue` benchmark. |

---

## 3. System Architecture

![Dellivery NDR Rescue Architecture](docs/architecture-diagram.jpg)

### Component Responsibilities

- **Entry Points (`backend/main.py`, `backend/api/ops_routes.py`, `backend/api/chat_routes.py`, `backend/api/eval_hooks.py`):**
  - `ops_routes.py`: Serves the Ops Control Tower queue, live KPI metrics, dispatch priority plan, 1-click Human Takeover, manual Ops replies, brand configs, and TMS sync triggers.
  - `chat_routes.py` & `eval_hooks.py`: Handle customer turns from the WhatsApp simulator/webhook and automated `/api/eval/conversations` grading hooks.
- **Agent Core (`backend/agent/`):**
  - `orchestrator.py`: Deterministic state machine governing conversation states, reason-aware openers, confirmation loops, max-1 reminder on `no_reply`, and escalation.
  - `llm_client.py`: Pluggable Gemini/OpenAI NLU & reply generator with automatic deterministic fallback.
  - `date_parser.py`: IST (`Asia/Kolkata`) date/slot parser enforcing `today .. +3 days` and rejecting Sundays, plus structured address/pincode extraction.
  - `dispatch.py`: Computes RTO urgency priority (`Attempt #2` + COD value) for the Ops queue.
- **Guardrails (`backend/safety/`):**
  - `pii.py`: Redacts phone numbers (`[PHONE]`) and street addresses (`[ADDRESS]`) **before** any text reaches an LLM prompt or database message log.
  - `policy.py`: Language detection (`en`, `hi`, `hinglish`, `ta`), `STOP` opt-out detection, abuse handling (`close_politely`), and post-LLM zero-promise filtering (blocks unauthorized refund/discount claims).
- **TMS Write-Back (`backend/tms/`):**
  - `rate_limiter.py`: Thread-safe shared token-bucket limiter (`28 req/min` ceiling under the `30 req/min` TMS limit).
  - `client.py`: Exponential backoff on `429` (`Retry-After`) and `5xx`, paginated NDR polling, and read-before-retry verification.
  - `writeback.py`: Executes confirmed `reattempt`, `address_update`, `prepaid`, `rto`, and `opt_out` mutations with deterministic `Idempotency-Key` headers.
- **State (`backend/db/`):**
  - `database.py` & `repository.py`: SQLite WAL connection management, schema initialization, conversation/timeline persistence, and per-conversation `₹` cost tracking.
- **Evaluation (`evals/run_eval.py`):**
  - Replays 300 labeled multilingual conversations end-to-end and reports per-outcome accuracy and average INR cost per rescue.

---

## 4. End-to-End Flow

```mermaid
sequenceDiagram
    autonumber
    participant TMS as Legacy TMS
    participant Sync as TMS Client & Rate Limiter
    participant Orch as Conversation Orchestrator
    participant Safe as PII & Policy Guardrails
    participant LLM as Pluggable LLM
    participant DB as SQLite WAL

    Sync->>TMS: GET /v1/ndr?status=open (<=28 req/min)
    TMS-->>Sync: Open NDRs (AWB, reason_code, attempt, COD)
    Sync->>DB: Upsert ndr_events & log shipment_events
    Orch->>DB: Create conversation + reason-aware opener
    Note over Orch: Customer replies in EN / HI / Hinglish / TA
    Orch->>Safe: Redact PII ([PHONE], [ADDRESS])
    Safe-->>Orch: Masked text + fast-path check (STOP / abuse / confirm)
    alt Needs NLU extraction
        Orch->>LLM: Predefined cues and structured scheduling fields
        LLM-->>Orch: Structured slot suggestion or approved template choice
    end
    Orch->>Safe: Zero-promise filter + IST date/Sunday/pincode check
    Orch-->>DB: Save masked message & wait for explicit confirmation
    Note over Orch: Customer confirms outcome
    Orch->>Sync: Claim WRITING and send tenant-scoped proposal key
    alt TMS drops response or returns 5xx
        Sync->>TMS: GET /v1/shipments/{awb} (read-before-retry)
    end
    Sync-->>DB: Record sanitized receipt and shipment event
    alt Verified
        Orch->>DB: Commit success reply and verified outcome together
    else Uncertain or rejected
        Orch->>DB: Hand off for review and retain pending operation when uncertain
    end
```

---

## 5. Data Model (SQLite WAL)

All state is persisted across 10 tables initialized in [backend/db/database.py](backend/db/database.py):

```mermaid
erDiagram
    ndr_events ||--o{ conversations : "awb"
    ndr_events ||--o{ shipment_events : "awb"
    ndr_events ||--o{ idempotency_records : "awb"
    ndr_events ||--o| opt_outs : "awb"
    conversations ||--o{ messages : "conversation_id"
    conversations ||--o{ llm_usage_costs : "conversation_id"
    brand_configs ||--o{ conversations : "brand"
```

| Table | Primary Key | Purpose |
| :--- | :--- | :--- |
| `ndr_events` | `awb` | Latest synced NDR snapshot (`brand`, `reason_code`, `attempt_number`, `cod_amount`, `is_cod`, `preferred_language`, `status`, `payload_json`). |
| `conversations` | `id` | State-machine record (`awb`, `language`, `state`, `human_takeover`, `turn_count`, `collected_json`, `outcome_action`, `handoff_reason`). |
| `messages` | `id` | Full chat transcript storing **masked** text (`text_masked`), `sender`, and timestamps. |
| `shipment_events` | `id` | Append-only per-AWB audit timeline (NDR synced, reminder sent, voice fallback, Ops takeover, TMS write-back). |
| `idempotency_records` | `idempotency_key` | Write-ahead ledger (`awb`, `action`, `payload_json`, `status`, `response_json`) preventing duplicate TMS mutations. |
| `opt_outs` | `awb` | Legacy opt-outs retained for existing local databases. |
| `suppressions` | `scope, awb` | Durable opt-out by tenant, shipment and normalized contact hash. |
| `feed_cursor` | `scope` | Resume an interrupted page or batch. |
| `brand_configs` | `brand` | Per-brand tone, allowed resolution actions, and supported languages. |
| `llm_usage_costs` | `id` | Token and INR cost ledger (`prompt_tokens`, `completion_tokens`, `cost_inr`) per conversation. |

---

## 6. Key Engineering Trade-Offs

1. **Deterministic State Machine + Scoped LLM vs. Autonomous Tool-Calling Agent**
   - *Choice:* Python state machine owns transitions, date/pincode validation, and write-backs; the model only receives predefined cues and suggests scheduling fields or a template.
   - *Trade-off:* Slightly less conversational free-styling, in exchange for **100% deterministic guardrail enforcement**, zero unauthorized promises, and `₹0.00–₹1.50` cost per rescue.
2. **SQLite (WAL Mode) vs. PostgreSQL + Redis**
   - *Choice:* Single-file SQLite with `WAL` journal mode and `busy_timeout=5000`.
   - *Trade-off:* Single-node write concurrency, which is more than sufficient for a 40-person Ops desk and eliminates external database provisioning so the app deploys cleanly anywhere with zero extra infrastructure.
3. **Rate-Limited Polling + Optional Webhook vs. Webhook-Only Ingestion**
   - *Choice:* Paginated polling (`GET /v1/ndr`) behind a shared `28 req/min` token bucket, alongside an optional webhook endpoint.
   - *Trade-off:* Small polling delay compared to push-only webhooks, but guarantees zero missed NDRs when upstream TMS webhooks drop events.
4. **Read-Before-Retry Idempotency vs. Blind Exponential Backoff**
   - *Choice:* Persist `idempotency_records` before calling the TMS and query `GET /v1/shipments/{awb}` after dropped responses or `5xx` errors before retrying.
   - *Trade-off:* One extra `GET` on ambiguous failures, completely eliminating duplicate reattempt bookings or conflicting COD-to-prepaid updates.
5. **Pre-LLM PII Redaction vs. Post-Hoc Log Scrubbing**
   - *Choice:* Mask phone numbers and street addresses in `pii.py` *before* constructing LLM prompts or writing `messages`.
   - *Trade-off:* The restricted shipment snapshot and write ledger hold data needed by the TMS. The model receives only approved cues and scheduling fields.
