"""Exercise the live Dellivery sandbox with a fresh tenant and an in-memory local app.

Run from the repository root with python -u evals/sandbox_smoke.py --live.
The optional --feed flag also drains the tenant's NDR feed through the normal sync route.
Only synthetic requests are sent. No environment credentials, raw responses, or customer
details are printed. A successful write's response is dropped locally, after the server
acknowledges it, to test the application's recovery against the real shipment.
"""
import argparse
import asyncio
import os
import re
import secrets
import sys
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import httpx

SANDBOX = "https://d2fx6o52qv8n2b.cloudfront.net"
OPS_KEY = secrets.token_urlsafe(24)


def check(condition, label):
    if not condition:
        raise AssertionError(label)


class ObserveTransport(httpx.AsyncBaseTransport):
    """Record only endpoint names and status codes. Keep the actual requests private."""

    def __init__(self):
        self.network = httpx.AsyncHTTPTransport(retries=0)
        self.writes = Counter()
        self.dropped = set()
        self.reads_after_drop = set()
        self.responses = Counter()
        self.keys = {}
        self.accepted = Counter()

    async def handle_async_request(self, request):
        path = request.url.path
        action = path.rsplit("/", 1)[-1]
        mutation = request.method == "POST" and path.startswith("/v1/shipments/")
        if mutation:
            key = request.headers.get("Idempotency-Key")
            check(key and key == self.keys.setdefault(action, key), "Missing or changed write key")
            self.writes[action] += 1
        response = await self.network.handle_async_request(request)
        self.responses[response.status_code] += 1
        if mutation and response.is_success and response.status_code != 202:
            self.accepted[action] += 1
            if action in {"reattempt", "opt-out"} and action not in self.dropped:
                await response.aread()
                await response.aclose()
                self.dropped.add(action)
                raise httpx.ReadTimeout("Injected lost acknowledgement", request=request)
        if request.method == "GET" and path.startswith("/v1/shipments/") and response.is_success:
            self.reads_after_drop.update(self.dropped)
        return response

    async def aclose(self):
        await self.network.aclose()


async def run(feed):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.update(
        PYTHON_DOTENV_DISABLED="1", DATABASE_PATH=":memory:", LLM_PROVIDER="deterministic",
        TMS_API_KEY="", OPENAI_API_KEY="", GEMINI_API_KEY="", OPS_API_KEY=OPS_KEY,
        TMS_BASE_URL=SANDBOX, ENABLE_EVAL_HOOKS="true", VOICE_WEBHOOK_URL="",
        WHATSAPP_SEND_WEBHOOK_URL="", WHATSAPP_API_TOKEN="",
    )
    from backend.agent.date_parser import valid_delivery_dates_ist
    from backend.api import eval_hooks
    from backend.main import create_app
    from backend.tms.client import TMSClient

    transport = ObserveTransport()
    app = create_app(":memory:")
    repo = app.dependency_overrides[eval_hooks.get_repo]()
    failed = []
    stage = "tenant creation"
    try:
        async with (httpx.AsyncClient(transport=transport, timeout=20, trust_env=False) as remote,
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://local.test") as api):
            tenant = await remote.post(SANDBOX + "/v1/sandbox/tenants",
                                       json={"name": "fde-smoke-" + secrets.token_hex(6)})
            check(tenant.is_success, f"Tenant creation HTTP {tenant.status_code}")
            data = tenant.json()
            key = data.get("api_key") or data.get("key") or data.get("tms_api_key")
            check(isinstance(key, str) and key.strip(), "Missing tenant credential")
            print("Fresh sandbox tenant created", flush=True)
            os.environ["TMS_API_KEY"] = key
            original_init = TMSClient.__init__

            def attach_transport(self, *args, **kwargs):
                kwargs["http_client"] = remote
                original_init(self, *args, **kwargs)

            async def call(method, path, body=None, expected=200, headers=None):
                response = await api.request(method, path, json=body, headers=headers)
                check(response.status_code == expected, f"Local {method} expected {expected}, got {response.status_code}")
                return response.json()

            async def fresh(reason, language):
                await tms.rate_limiter.acquire()
                response = await remote.post(SANDBOX + "/v1/sandbox/ndr", headers=tms._headers(), json={
                    "reason_code": reason, "language": language, "customer_name": "Demo " + secrets.token_hex(5),
                })
                check(response.is_success, f"NDR creation HTTP {response.status_code}")
                body = response.json()
                awb = body.get("awb") or body.get("ndr", {}).get("awb") or body.get("shipment", {}).get("awb")
                check(isinstance(awb, str) and awb, "NDR creation missing AWB")
                return awb

            async def start_eval(reason, language):
                awb = await fresh(reason, language)
                result = await call("POST", "/api/eval/conversations", {"awb": awb, "tms_api_key": key})
                check(set(result) == {"conversation_id", "messages"} and result["messages"], "Eval opener")
                return awb, result["conversation_id"]

            async def message(cid, text):
                result = await call("POST", f"/api/eval/conversations/{cid}/messages", {"text": text})
                check(set(result) == {"messages"} and all(set(m) == {"text"} for m in result["messages"]),
                      "Eval message shape")
                return " ".join(m["text"] for m in result["messages"])

            async def verify(awb, cid, action, marker):
                shipment = await tms.get_shipment(awb)
                check(shipment.get("awb") == awb, "Mismatched shipment")
                check(tms._matches_shipment(shipment, awb, marker), "Remote state differs from confirmed action")
                check(transport.accepted[action] == 1, "Expected exactly one accepted POST")
                record = repo.get_conversation(cid)
                if action != "opt-out":
                    check(record["verified_at"] and record["state"] == "RESOLVED", "Missing verified resolution")
                events = repo.get_timeline(awb, record["scope"])
                if action in {"reattempt", "opt-out"}:
                    check(action in transport.dropped and action in transport.reads_after_drop, "No recovery read")
                    check(transport.writes[action] == 1, "Repeated POST after lost response")
                if action == "reattempt":
                    check(any(e["detail"] == "verified_via_read" for e in events), "Missing read-back receipt")
                if action == "opt-out":
                    check(any(e["event_type"] == "TMS_WRITE_OPT_OUT" for e in events), "Missing opt-out receipt")

            async def reschedule():
                awb, cid = await start_eval("FUTURE_DELIVERY_REQUESTED", "hi")
                day = valid_delivery_dates_ist()[0].isoformat()
                await message(cid, "रविवार सुबह")
                check(not transport.writes["reattempt"], "Sunday write")
                proposal = await message(cid, f"{day} शाम")
                check(day in proposal and "शाम" in proposal, "Hindi proposal")
                check(not transport.writes["reattempt"], "Write before consent")
                check(await message(cid, "हाँ"), "No confirmation reply")
                await verify(awb, cid, "reattempt", ("reattempt", {"date": day, "slot": "evening"}))
                await message(cid, "हाँ")
                check(transport.writes["reattempt"] == 1, "Repeat confirmation wrote twice")

            async def address():
                awb, cid = await start_eval("ADDRESS_ISSUE", "en")
                ndr = repo.snapshot(repo.get_conversation(cid))
                pin = ndr.address.pincode or "560001"
                check((await tms.check_pincode(pin)).get("serviceable") is True, "Seed PIN unavailable")
                await message(cid, "Flat 17, Example Road, near Demo Park, pincode 12345")
                check(repo.get_conversation(cid)["state"] == "COLLECTING", "Malformed PIN accepted")
                if (await tms.check_pincode("999999")).get("serviceable") is False:
                    await message(cid, "Pincode 999999")
                    check(repo.get_conversation(cid)["state"] == "COLLECTING", "Unserviceable PIN accepted")
                    print("Unserviceable PIN rejected", flush=True)
                await message(cid, f"Flat 17, Example Road, near Demo Park, pincode {pin}")
                check(repo.get_conversation(cid)["state"] == "AWAITING_CONFIRM", "Address proposal missing")
                check(not transport.writes["address"], "Address written before consent")
                await message(cid, "Yes")
                await verify(awb, cid, "address", ("address", {
                    "line1": "Flat 17, Example Road", "landmark": "Demo Park",
                    "pincode": pin, "city": ndr.address.city,
                }))

            async def prepaid():
                awb, cid = await start_eval("COD_NOT_READY", "hinglish")
                await message(cid, "Online prepaid kar do")
                check(repo.get_conversation(cid)["state"] == "AWAITING_CONFIRM", "Prepaid proposal missing")
                await message(cid, "Haan")
                await verify(awb, cid, "payment-mode", ("payment_mode", "prepaid"))

            async def refusal():
                awb, cid = await start_eval("CUSTOMER_REFUSED", "ta")
                proposal = await message(cid, "ஆர்டர் செய்யவில்லை")
                check(re.search(r"[\u0B80-\u0BFF]", proposal), "Tamil reply missing")
                await message(cid, "ஆம்")
                await verify(awb, cid, "rto", ("status", "rto"))

            async def stop():
                awb = await fresh("CUSTOMER_NOT_REACHABLE", "en")
                start = await call("POST", "/api/chat/start", {"awb": awb})
                cid = start["conversation_id"]
                headers = {"X-Chat-Token": start["chat_token"]}
                chat = f"/api/chat/{cid}"
                desk = f"/api/ops/conversations/{cid}"
                await call("POST", desk + "/takeover")
                await call("POST", desk + "/reply", {"text": "I can help with your delivery."})
                inbox = await call("GET", chat + "/messages", headers=headers)
                check(inbox["messages"][-1]["sender"] == "ops_human", "Desk message missing from inbox")
                result = await call("POST", chat + "/message", {"text": "STOP"}, headers=headers)
                check(result["state"] == "OPTED_OUT" and len(result["messages"]) == 1, "Opt-out acknowledgement")
                for text in ("STOP", "Tomorrow morning"):
                    result = await call("POST", chat + "/message", {"text": text}, headers=headers)
                    check(not result["messages"], "Reply after STOP")
                await call("POST", desk + "/reply", {"text": "Hello"}, expected=409)
                await call("POST", chat + "/start", {"awb": awb}, expected=404)
                await call("POST", "/api/chat/start", {"awb": awb}, expected=409)
                await verify(awb, cid, "opt-out", ("opted_out", True))

            async def sync():
                total = 0
                for _ in range(12):
                    result = await call("POST", "/api/ndr/sync?limit=200")
                    total += result["synced"]
                    if result["synced"] < 200:
                        break
                check(1990 <= total <= 2010, "Unexpected feed count")
                print(f"Live feed rows processed: {total}", flush=True)

            with patch.object(TMSClient, "__init__", attach_transport):
                tms = TMSClient(SANDBOX, key)
                stage = "desk login"
                await call("POST", "/api/ops/session", {"key": OPS_KEY})
                scenarios = [reschedule, stop, address, prepaid, refusal]
                if feed:
                    scenarios.append(sync)
                for scenario in scenarios:
                    stage = scenario.__name__
                    try:
                        await scenario()
                        print(f"PASS {stage}", flush=True)
                    except Exception as exc:
                        failed.append(stage)
                        detail = str(exc) if isinstance(exc, AssertionError) else type(exc).__name__
                        print(f"FAIL {stage}: {detail}", flush=True)
    except Exception as exc:
        failed.append(stage)
        detail = str(exc) if isinstance(exc, AssertionError) else type(exc).__name__
        print(f"FAIL {stage}: {detail}", flush=True)
    finally:
        repo.conn.close()
        os.environ.pop("TMS_API_KEY", None)
        print("Mutation POSTs:", dict(transport.writes), "accepted:", dict(transport.accepted))
        print("Dropped acknowledgements:", sorted(transport.dropped), "HTTP status counts:", dict(transport.responses))
    return int(bool(failed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="Create a new sandbox tenant and mutate synthetic shipments")
    parser.add_argument("--feed", action="store_true", help="Also scan the full tenant feed")
    args = parser.parse_args()
    sys.exit(asyncio.run(run(args.feed)))
