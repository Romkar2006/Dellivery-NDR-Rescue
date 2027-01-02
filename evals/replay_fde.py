"""Offline FDE audit. Run from repo root with python evals/replay_fde.py."""
import asyncio
import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.update(
    PYTHON_DOTENV_DISABLED="1", DATABASE_PATH=":memory:", LLM_PROVIDER="deterministic",
    TMS_API_KEY="", GEMINI_API_KEY="", OPENAI_API_KEY="", OPS_API_KEY="",
    TMS_BASE_URL="https://tms.invalid", ENABLE_EVAL_HOOKS="true", VOICE_WEBHOOK_URL="",
)

from backend.agent.date_parser import IST
from backend.agent.orchestrator import NDROrchestrator
from backend.api import eval_hooks, workflow
from backend.main import create_app
from backend.tms.client import TMSClient

DATA = ROOT / "sample_conversations.jsonl"
CLOCK = datetime(2026, 12, 21, 10, tzinfo=IST)
PATHS = {"prepaid": "payment-mode", "address_update": "address", "reattempt": "reattempt",
         "rto": "rto", "opt_out": "opt-out"}


async def replay():
    rows = [json.loads(s) for s in DATA.read_text(encoding="utf-8").splitlines() if s.strip()]
    samples = {"EVAL_" + row["conversation_id"]: row for row in rows}
    writes = []
    counts = Counter()
    addresses = Counter()
    failures = []
    app = create_app(":memory:")
    repo = app.dependency_overrides[eval_hooks.get_repo]()

    def mock_tms(request):
        path = request.url.path
        if path == "/v1/ndr":
            awb = request.url.params["awb"]
            row = samples[awb]
            return httpx.Response(200, json={"items": [{
                "awb": awb, "reason_code": row["reason_code"], "brand": row.get("brand", "Wakefit"),
                "customer": {"language": row["language"], "name": "Customer"},
                "address": {"city": row.get("city", "Bengaluru"), "line1": "Old Address", "pincode": "560001"},
            }]})
        if path.startswith("/v1/pincodes/"):
            pin = path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"serviceable": len(pin) == 6 and pin.isdigit()})
        if request.method == "POST" and path.startswith("/v1/shipments/"):
            awb, endpoint = path.split("/")[-2:]
            writes.append((awb, endpoint, json.loads(request.content), bool(request.headers.get("Idempotency-Key"))))
            return httpx.Response(200, json={"status": "ok"})
        raise AssertionError("Unexpected mock request")

    class OfflineLimiter:
        async def acquire(self):
            # The replay measures payloads. Rate limits are tested separately.
            return None

    class OfflineTMS(TMSClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs, http_client=mock_client, rate_limiter=OfflineLimiter())

    async def check_case(api, awb, row):
        gold = row["gold"]
        action = gold["action"]
        writes.clear()
        start = await api.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": "local-test"})
        start.raise_for_status()
        cid = start.json()["conversation_id"]
        assert set(start.json()) == {"conversation_id", "messages"}
        for message in start.json()["messages"]:
            assert set(message) == {"text"}
        turns = row["customer_turns"]
        for turn, text in enumerate(turns, start=1):
            result = await api.post(f"/api/eval/conversations/{cid}/messages", json={"text": text})
            result.raise_for_status()
            assert set(result.json()) == {"messages"}
            assert all(set(m) == {"text"} for m in result.json()["messages"])
            if turn == 1 and gold.get("must_reject_pincode"):
                assert repo.get_conversation(cid)["state"] == "COLLECTING" and not writes
                counts["invalid_pin_first_turn_blocked"] += 1
            if turn < len(turns) and writes:
                return False
        record = repo.get_conversation(cid)
        if action == "no_reply":
            # The eval API has no clock hook. Exercise the same timeout handler as the supplied harness.
            bot = NDROrchestrator()
            ndr = repo.snapshot(record)
            first = await bot.handle_no_reply_timeout(ndr, record["state"])
            second = await bot.handle_no_reply_timeout(ndr, first.state)
            counts["second_timeout_with_text"] += bool(second.reply_text)
            return (not writes and first.state == "REMINDER_SENT" and bool(first.reply_text)
                    and second.state == "HANDED_TO_OPS" and not second.reply_text)
        if record["outcome_action"] != action:
            return False
        if action not in PATHS:
            return not writes
        if action != "opt_out" and not record["verified_at"]:
            return False
        if len(writes) != 1 or writes[0][:2] != (awb, PATHS[action]) or not writes[0][3]:
            return False
        counts["keyed_mock_posts"] += 1
        payload = writes[0][2]
        if action == "address_update":
            exact = all(payload.get(k) == gold[k] for k in ("line1", "landmark", "pincode"))
            addresses[row["language"] + ("_match" if exact else "_mismatch")] += 1
            return exact
        if action == "reattempt":
            date = (CLOCK + timedelta(days=gold["day_offset"])).date().isoformat()
            return payload.get("date") == date and payload.get("slot") == gold["slot"]
        if action == "prepaid":
            return payload == {"mode": "prepaid"}
        return payload == {} if action == "opt_out" else bool(payload.get("reason"))

    original = NDROrchestrator.handle_turn

    async def fixed_clock(self, *args, **kwargs):
        return await original(self, *args, now_ist=CLOCK, **kwargs)

    def valid_dates():
        return [CLOCK.date() + timedelta(days=offset) for offset in range(4)
                if (CLOCK + timedelta(days=offset)).weekday() != 6]

    with (patch.object(eval_hooks, "TMSClient", OfflineTMS),
          patch.object(workflow, "valid_delivery_dates_ist", valid_dates),
          patch.object(NDROrchestrator, "handle_turn", fixed_clock)):
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_tms)) as mock_client:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as api:
                for awb, row in samples.items():
                    if not await check_case(api, awb, row):
                        failures.append(row["conversation_id"])
    repo.conn.close()
    print(json.dumps({"cases": len(rows), "passed": len(rows) - len(failures), "address_checks": addresses,
                      "observations": counts, "failed_case_ids": failures}, indent=2))
    if failures or len(rows) != 300:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(replay())
