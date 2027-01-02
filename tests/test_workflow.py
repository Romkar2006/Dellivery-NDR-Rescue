"""Regression tests for the shared API workflow, using synthetic shipments only."""
import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.api import ops_routes
from backend.api.workflow import open_case, receive, reconcile, tenant_scope
from backend.contracts import ConvState, ExtractedOutcome, GoldAction, NDREvent
from backend.db.database import get_connection, init_db
from backend.db.repository import NDRRepository
from backend.main import create_app
from backend.tms.client import TMSClient, TMSClientError
from backend.tms.writeback import WriteBackService


def shipment(awb="CASE001", phone="9000000001"):
    return NDREvent(awb=awb, reason_code="ADDRESS_ISSUE", brand="Example",
                    customer={"phone": phone, "language": "en"}, address={"city": "Delhi"})


def new_repo(path=":memory:"):
    conn = get_connection(path)
    init_db(conn)
    return NDRRepository(conn)


@pytest.mark.asyncio
async def test_stop_during_preflight_blocks_address_post():
    repo = new_repo()
    scope = tenant_scope("tenant", "tms")
    cid, _, _ = await open_case(repo, shipment(), "tms", scope)
    paused = asyncio.Event()
    resume = asyncio.Event()
    posts = []
    checks = 0

    async def mock(request):
        nonlocal checks
        if request.method == "GET":
            checks += 1
            if checks == 2:
                paused.set()
                await resume.wait()
            return httpx.Response(200, json={"serviceable": True})
        posts.append(request.url.path)
        return httpx.Response(200, json={"status": "ok"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as client:
        tms = TMSClient("https://tms.invalid", "tenant", http_client=client)
        proposal = await receive(repo, cid, "Flat 7, Red Road, near Park, pincode 110001", tms)
        assert proposal.state == ConvState.AWAITING_CONFIRM
        task = asyncio.create_task(receive(repo, cid, "Yes", tms))
        await asyncio.wait_for(paused.wait(), timeout=2)
        assert (await receive(repo, cid, "STOP", tms)).state == ConvState.OPTED_OUT
        resume.set()
        assert not (await task).reply
        assert posts == ["/v1/shipments/CASE001/opt-out"]
        assert not (await receive(repo, cid, "STOP", tms)).reply
        assert repo.get_conversation(cid)["state"] == "OPTED_OUT"
        assert repo.get_dispatch_plan()["items"] == []


@pytest.mark.asyncio
async def test_restart_reconciles_without_post(tmp_path):
    path = str(tmp_path / "pilot.db")
    repo = new_repo(path)
    scope = tenant_scope("recovery", "tms")
    ndr = shipment()
    cid, _, _ = await open_case(repo, ndr, "tms", scope)
    outcome = ExtractedOutcome(action=GoldAction.PREPAID)
    tms = TMSClient("https://tms.invalid", "recovery")
    service = WriteBackService(tms, repo)
    payload = {"mode": "prepaid"}
    key = service.idempotency_key_for(ndr.awb, outcome.action, payload, scope=scope, operation_id="op")
    assert repo.begin_write(repo.get_conversation(cid), outcome, key, "op")
    repo.save_idempotency_record(key, ndr.awb, "prepaid", json.dumps(payload))
    repo.conn.close()
    repo = new_repo(path)
    tms.get_shipment = AsyncMock(return_value={"awb": ndr.awb, "payment_mode": "prepaid"})
    tms.post_with_idempotency = AsyncMock()
    await reconcile(repo, scope, tms)
    await reconcile(repo, scope, tms)
    tms.get_shipment.assert_awaited_once()
    tms.post_with_idempotency.assert_not_called()
    assert repo.get_conversation(cid)["verified_at"]
    assert repo.get_metrics()["rescued"] == 0
    repo.record_delivery(repo.get_conversation(cid), "delivered")
    assert repo.get_metrics()["rescued"] == 1
    assert repo.get_dispatch_plan()["items"] == []


def test_stop_during_takeover_survives_restart_and_blocks_desk(tmp_path, monkeypatch):
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    path = str(tmp_path / "consent.db")

    async def lookup(self, awb):
        return shipment(awb).model_dump(mode="json")
    monkeypatch.setattr(TMSClient, "get_ndr_by_awb", lookup)
    write = AsyncMock(return_value={"status": "written"})
    monkeypatch.setattr(WriteBackService, "execute_write", write)
    with TestClient(create_app(path)) as client:
        def start(awb, key):
            return client.post("/api/eval/conversations", json={"awb": awb, "tms_api_key": key})
        cid = start("CASE001", "tenant-a").json()["conversation_id"]
        other = start("CASE002", "tenant-a").json()["conversation_id"]
        isolated = start("CASE001", "tenant-b").json()["conversation_id"]
        assert cid != isolated
        base = f"/api/ops/conversations/{cid}"
        assert client.post(base + "/takeover").status_code == 200
        assert client.post(base + "/resolve", json={"action": "address_update", "confirmed": True}).status_code == 422
        assert client.post(base + "/reply", json={"text": "Shipping is on us"}).status_code == 422
        endpoint = f"/api/eval/conversations/{cid}/messages"
        assert len(client.post(endpoint, json={"text": "STOP"}).json()["messages"]) == 1
        assert client.post(endpoint, json={"text": "STOP"}).json()["messages"] == []
        assert client.post(base + "/reply", json={"text": "Hello"}).status_code == 409
        assert client.post(base + "/resolve", json={"action": "prepaid", "confirmed": True}).status_code == 409
        assert client.get(f"/api/ops/conversations/{other}").json()["conversation"]["state"] == "OPTED_OUT"
        assert client.get(f"/api/ops/conversations/{isolated}").json()["conversation"]["state"] == "CONTACTED"
        assert start("CASE003", "tenant-a").status_code == 409
        write.assert_awaited_once()
    with TestClient(create_app(path)) as client:
        assert client.post(endpoint, json={"text": "Hello"}).json()["messages"] == []
        assert client.post(base + "/takeover").status_code == 409
        assert "tenant-a" not in client.get(base).text
        assert b"tenant-a" not in (tmp_path / "consent.db").read_bytes()


@pytest.mark.asyncio
async def test_feed_drains_and_resumes_after_page_failure(tmp_path, monkeypatch):
    path = str(tmp_path / "feed.db")
    monkeypatch.setenv("TMS_API_KEY", "feed")
    pages = []

    async def page(self, status, page, per_page):
        pages.append(page)
        if page == 17 and pages.count(17) == 1:
            raise TMSClientError("Down")
        items = [{"awb": f"CASE{i:04}", "ndr_id": str(i), "reason_code": "COD_NOT_READY"}
                 for i in range((page - 1) * 50, page * 50)]
        return {"items": items, "next_page": page + 1 if page < 40 else None}
    monkeypatch.setattr(TMSClient, "get_ndr_page", page)
    repo = new_repo(path)
    for _ in range(4):
        await ops_routes.sync_ndrs(limit=200, repo=repo)
    with pytest.raises(ops_routes.HTTPException):
        await ops_routes.sync_ndrs(limit=200, repo=repo)
    repo.conn.close()
    repo = new_repo(path)
    for _ in range(6):
        await ops_routes.sync_ndrs(limit=200, repo=repo)
    assert pages == list(range(1, 18)) + list(range(17, 41))
    assert repo.get_metrics()["enrolled"] == 2000
    assert len(repo.list_conversations(offset=1900)) == 100
    assert (await ops_routes.sync_ndrs(limit=50, repo=repo))["conversations_started"] == 0
    assert repo.conn.execute("SELECT count(*) FROM messages").fetchone()[0] == 2000


def test_session_and_customer_inbox_are_scoped(monkeypatch):
    monkeypatch.setenv("OPS_API_KEY", "operator")
    with TestClient(create_app(":memory:")) as client:
        start = client.post("/api/chat/start", json={}).json()
        cid = start["conversation_id"]
        inbox = f"/api/chat/{cid}/messages"
        assert client.get(inbox).status_code == 403
        assert client.post("/api/ops/session", json={"key": "operator"}).status_code == 200
        assert client.post(f"/api/ops/conversations/{cid}/takeover").status_code == 200
        assert client.post(f"/api/ops/conversations/{cid}/reply", json={"text": "Desk reply"}).status_code == 200
        headers = {"X-Chat-Token": start["chat_token"]}
        assert client.get(inbox, headers=headers).json()["messages"][-1]["text"] == "Desk reply"
        assert client.post(f"/api/chat/{cid}/message", headers=headers, json={"text": "STOP"}).status_code == 200
        assert client.post(f"/api/chat/{cid}/simulate-no-reply", headers=headers).json()["messages"] == []
        assert client.post("/api/chat/start", json={"awb": start["awb"]}).status_code == 409


def test_address_proposal_is_visible_only_to_customer_and_stale_consent_fails():
    with TestClient(create_app(":memory:")) as client:
        start = client.post("/api/chat/start", json={"reason_code": "ADDRESS_ISSUE"}).json()
        cid = start["conversation_id"]
        headers = {"X-Chat-Token": start["chat_token"]}
        path = f"/api/chat/{cid}"
        first = "Flat 7, Red Road, near Park, pincode 110001"
        assert client.post(path + "/message", json={"text": first}, headers=headers).status_code == 200
        proposal = client.get(path + "/messages", headers=headers).json()
        assert proposal["address_proposal"]["line1"] == "Flat 7, Red Road"
        assert "Red Road" not in str(proposal["messages"])
        assert client.get(path + "/messages").status_code == 403
        second = "Flat 8, Red Road, near Park, pincode 110001"
        client.post(path + "/message", json={"text": second}, headers=headers)
        old = {"text": "yes", "proposal_id": proposal["proposal_id"]}
        assert client.post(path + "/message", json=old, headers=headers).status_code == 409
        current = client.get(path + "/messages", headers=headers).json()
        assert current["address_proposal"]["line1"] == "Flat 8, Red Road"
        result = client.post(path + "/message", headers=headers,
                             json={"text": "yes", "proposal_id": current["proposal_id"]}).json()
        assert result["state"] == "RESOLVED" and not result["verified"]
        assert client.get(path + "/messages", headers=headers).json()["address_proposal"] is None


def test_ops_conversations_sort_recent_surfaces_latest_activity():
    with TestClient(create_app(":memory:")) as client:
        first = client.post("/api/chat/start", json={}).json()
        second = client.post("/api/chat/start", json={}).json()
        cid_first, cid_second = first["conversation_id"], second["conversation_id"]
        assert client.post(f"/api/ops/conversations/{cid_first}/takeover?active=true").status_code == 200
        assert client.post(
            f"/api/chat/{cid_second}/message",
            headers={"X-Chat-Token": second["chat_token"]},
            json={"text": "parso subah"},
        ).status_code == 200
        urgency_ids = [c["id"] for c in client.get("/api/ops/conversations?sort=urgency").json()["items"]]
        recent_ids = [c["id"] for c in client.get("/api/ops/conversations?sort=recent").json()["items"]]
        assert urgency_ids[0] == cid_first
        assert recent_ids[0] == cid_second

