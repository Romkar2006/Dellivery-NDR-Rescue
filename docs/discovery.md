# Discovery Note — Dellivery NDR Rescue Pilot

**Author:** Forward Deployed Engineer  
**Stakeholders:** Ritu Malhotra (Head of Last-Mile Ops), Karan (TMS Engineering), Fatima (NDR Desk Lead)  
**Pilot Scope:** 5-day FDE build for Dellivery COD NDR rescue across 2,000 D2C brands  

---

## 1. Users & Stakeholders

| Stakeholder | Who They Are | Core Needs & Pain Points |
| :--- | :--- | :--- |
| **End Customer** | COD shoppers across India (EN, HI, Hinglish, TA) | Missed calls, unclear landmarks, or no cash on hand. Needs fast, polite resolution in their own language without spam or false promises. |
| **NDR Ops Agent** | 40-person Gurugram NDR desk (led by Fatima) | Dials from spreadsheets hours later (~35% reach). Needs an urgency-sorted console, full shipment timelines, and **1-click Human Takeover**. |
| **Ops Head / Finance** | Ritu Malhotra & D2C brand partners | Needs RTO rate **< 24%**, re-attempt success **> 70%**, median resolution **< 2h**, and unit cost **< ₹10 / rescue**. |
| **TMS Engineering** | Karan & legacy TMS platform | Legacy API enforces **30 req/min**, drops webhooks, returns `429`/`5xx`, and double-books if writes lack idempotency. |

---

## 2. Today's Process vs. Target (AI-Native) Workflow

- **Today (Manual & Reactive):** Rider logs NDR → Ops exports spreadsheets hours later → 40 agents manually dial in FIFO order → only **~35% reached** before dispatch cutoffs, `Attempt #2` orders sit behind `Attempt #1`, and missed rescues become **RTOs (₹150–₹200 two-way freight loss)**.
- **Target (AI-Native & Outcome-Driven):** Rate-limited TMS sync triggers a multilingual WhatsApp-style chat within **30 minutes**. Deterministic Python owns state, dates, pincodes, and policy gates while a scoped LLM handles masked NLU/phrasing—resolving routine cases automatically, escalating exceptions to Ops, and ranking rescued orders for riders.
- **Business Impact:** Catching customers while intent is fresh lifts re-attempt success (**~35% → > 70%**) and cuts RTOs (**31% → < 24%**); Ops agents focus strictly on escalations; and riders receive priority-ranked run-sheets that maximize first-attempt delivery.

---

## 3. Success Metrics (4-Week Pilot Targets)

| Metric | Baseline | 4-Week Target | How Measured |
| :--- | :---: | :---: | :--- |
| **Pilot RTO Rate** | 31% | **< 24%** | % of pilot NDRs ending in RTO vs. rescued |
| **Re-attempt Success** | ~35% reach | **> 70%** | % of rescheduled/updated NDRs delivered on next run |
| **Median Time to Resolve** | > 4 hours | **< 2 hours** | Elapsed time from `NDR_FETCHED` to TMS write-back |
| **Cost per Rescue** | Manual labor | **< ₹10 / rescue** | Total LLM + messaging ledger cost ÷ rescued shipments |
| **Safety & Compliance** | Ad-hoc | **0 violations** | 0 PII leaks, 0 promise violations, 100% `STOP` opt-out |

---

## 4. Scope & Non-Scope

### In Scope (Technical Capabilities)
- **Resilient TMS Sync & Write-Back (`backend/tms/`):** Paginated `GET /v1/ndr` polling (`per_page=50`), shared `28 req/min` token bucket, exponential backoff on `429`/`5xx`, deterministic `Idempotency-Key` (`sha256(awb:action:payload)`), and `GET /v1/shipments/{awb}` read-before-retry verification.
- **Multilingual Agent (`backend/agent/`):** Reason-aware openers for all 5 NDR codes in **EN, HI, Hinglish, and TA**; collects slot, address (with live `GET /v1/pincodes/{pincode}` check + landmark), prepaid switch, or RTO; confirms before write-back; sends max 1 reminder on `no_reply` (+ outbound voice fallback); closes politely on abuse/refusal.
- **Safety Guardrails (`backend/safety/`):** Pre-LLM `[PHONE]`/`[ADDRESS]`/`[EMAIL]` redaction in prompts and logs, zero-promise filter (blocks refund/discount claims), instant `STOP` opt-out, and IST `today..+3` validation (rejecting Sundays).
- **Ops Console & Eval Hooks (`backend/api/`, `frontend/dist/`):** Filtered live queue, per-shipment audit timeline, **1-click Human Takeover**, brand config editor (G2), live KPI strip, `/api/eval/*` grading hooks, and 300-conversation eval harness (G1).
- **Innovation — Rider Priority Ranking (`backend/agent/dispatch.py`, `GET /api/ops/dispatch-plan`):** Scores rescued shipments into **`P0 / P1 / P2`** tiers (`Attempt #2` +100, prepaid +15, COD +5..+30, Morning/Afternoon/Evening +20/+10/+5) and stamps structured tags (e.g., `[P0 | Attempt#2 | Morning | Near Metro]`) onto TMS notes so riders prioritize at-risk orders.

### Out of Scope (5-Day Pilot)
- Direct Meta WhatsApp WABA onboarding (simulated via web chat, webhook, and `/api/eval/*` hooks).
- Hosted payment gateway checkout (uses TMS `payment-mode` prepaid switch) and rider mobile app UI / WMS changes.
- Production PSTN telephony billing (voice fallback fires via configurable webhook + timeline event).

---

## 5. Key Risks & Mitigations

| Risk | Impact | Mitigation |
| :--- | :--- | :--- |
| **Dropped TMS responses / `5xx`** | Double-booked courier runs | Write-ahead SQLite `idempotency_records` + `GET /v1/shipments/{awb}` read-before-retry. |
| **PII leakage to external LLM** | Privacy & legal breach | Regex + entity redaction (`pii.py`) runs *before* any LLM call or DB log. |
| **Hallucinated discounts/refunds** | Brand disputes & penalty | System prompt constraints + deterministic post-generation regex filter (`policy.py`). |
| **Invalid pincodes / Sunday slots** | Repeat field failures | Hard-coded IST `today..+3` Sunday check + live `GET /v1/pincodes/{pincode}` verification. |
| **Runaway LLM cost (> ₹10/rescue)** | Negative pilot ROI | Deterministic fast-paths handle `STOP`, abuse, confirmations, and dates at `₹0`. |
