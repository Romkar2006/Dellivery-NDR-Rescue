"""End-to-end API tests for /api/eval/* hooks, Human Takeover, and Timeline (M4 + M5)."""

from __future__ import annotations

from backend.agent.date_parser import valid_delivery_dates_ist
from fastapi.testclient import TestClient

from backend.main import create_app


def test_eval_hooks_and_human_takeover(monkeypatch, tmp_path):
    db_file = str(tmp_path / "test_eval.db")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")

    async def fake_get_ndr(self, awb: str):
        return {
            "awb": awb,
            "brand": "Plum",
            "reason_code": "COD_NOT_READY",
            "attempt_no": 2,
            "cod_amount": 599,
            "payment_mode": "COD",
            "customer": {"name": "Meera", "phone": "9811122233", "preferred_language": "en"},
            "address": {"line1": "22 Park St", "city": "Mumbai", "pincode": "400001"},
            "items": [{"name": "Serum", "qty": 1}],
        }

    async def fake_write(self, awb: str, action, payload: dict):
        return {"status": "written", "idempotency_key": f"k-{awb}"}

    monkeypatch.setattr("backend.tms.client.TMSClient.get_ndr_by_awb", fake_get_ndr)
    monkeypatch.setattr("backend.tms.writeback.WriteBackService.execute_write", fake_write)

    app = create_app(db_path=db_file)
    client = TestClient(app)

    assert client.get("/health").status_code == 200

    # 1. Start eval conversation
    r1 = client.post("/api/eval/conversations", json={"awb": "DLVTEST1", "tms_api_key": "k_test"})
    assert r1.status_code == 200
    body1 = r1.json()
    conv_id = body1["conversation_id"]
    assert len(body1["messages"]) == 1

    # 2. Customer switches to online prepaid -> asks confirmation
    r2 = client.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Can I pay online?"})
    assert r2.status_code == 200
    assert "prepaid" in r2.json()["messages"][0]["text"].lower()

    # 3. Human takeover pauses AI
    r_take = client.post(f"/api/ops/conversations/{conv_id}/takeover?active=true")
    assert r_take.status_code == 200

    r_after_take = client.post(f"/api/eval/conversations/{conv_id}/messages", json={"text": "Yes, correct"})
    assert r_after_take.status_code == 200
    assert r_after_take.json()["messages"] == []

    # 4. Timeline & metrics recorded
    detail = client.get(f"/api/ops/conversations/{conv_id}").json()
    event_types = [e["event_type"] for e in detail["timeline"]]
    assert "NDR_FETCHED" in event_types
    assert "HUMAN_TAKEOVER" in event_types


def test_ops_resolve_populates_dispatch_runsheet(monkeypatch, tmp_path):
    db_file = str(tmp_path / "test_ops_resolve.db")
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")

    async def fake_get_ndr(self, awb: str):
        return {
            "awb": awb,
            "brand": "Wakefit",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "attempt_no": 2,
            "cod_amount": 899,
            "payment_mode": "COD",
            "customer": {"name": "Asha", "phone": "9811100099", "preferred_language": "en"},
            "address": {"line1": "14 MG Road", "city": "Bengaluru", "pincode": "560001"},
            "items": [{"name": "Pillow", "qty": 1}],
        }

    monkeypatch.setattr("backend.tms.client.TMSClient.get_ndr_by_awb", fake_get_ndr)

    app = create_app(db_path=db_file)
    client = TestClient(app)

    r1 = client.post("/api/eval/conversations", json={"awb": "DLVOPS1", "tms_api_key": "k_test"})
    assert r1.status_code == 200
    conv_id = r1.json()["conversation_id"]

    writes = []
    async def fake_write(self, awb, action, payload, **kwargs):
        writes.append((awb, action, payload))
        return {"status": "written"}
    monkeypatch.setattr("backend.tms.writeback.WriteBackService.execute_write", fake_write)

    # Take over as Ops, then resolve into Rider Run-Sheet
    assert client.post(f"/api/ops/conversations/{conv_id}/takeover?active=true").status_code == 200
    assert client.get("/api/ops/dispatch-plan").json()["summary"]["total_rescued"] == 0

    bad = client.post(f"/api/ops/conversations/{conv_id}/resolve", json={"action": "rto", "slot": "morning"})
    assert bad.status_code == 400

    request = {"action": "reattempt", "slot": "evening", "confirmed": True,
               "date_str": valid_delivery_dates_ist()[0].isoformat()}
    res = client.post(f"/api/ops/conversations/{conv_id}/resolve", json=request)
    assert len(writes) == 1
    assert client.post(f"/api/ops/conversations/{conv_id}/resolve", json=request).status_code == 200
    assert len(writes) == 1
    assert res.status_code == 200
    assert res.json()["status"] == "resolved"

    plan = client.get("/api/ops/dispatch-plan").json()
    assert plan["summary"]["total_rescued"] == 1
    assert plan["items"][0]["awb"] == "DLVOPS1"
    assert plan["items"][0]["slot"] == "evening"


def test_simulator_no_reply_hands_off_silently(tmp_path):
    db_file = str(tmp_path / "sim_voice.db")
    app = create_app(db_path=db_file)
    client = TestClient(app)

    start = client.post("/api/chat/start", json={"reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en"})
    assert start.status_code == 200
    cid = start.json()["conversation_id"]
    client.headers["X-Chat-Token"] = start.json()["chat_token"]

    r1 = client.post(f"/api/chat/{cid}/simulate-no-reply")
    assert r1.status_code == 200
    assert r1.json()["state"] == "REMINDER_SENT"

    r2 = client.post(f"/api/chat/{cid}/simulate-no-reply")
    assert r2.status_code == 200
    assert r2.json()["state"] == "HANDED_TO_OPS"

    detail = client.get(f"/api/ops/conversations/{cid}").json()
    events = [e["event_type"] for e in detail["timeline"]]
    assert "OUTBOUND_VOICE_CALL" not in events
    assert "OPS_HANDOFF" in events
    assert r2.json()["messages"] == []
