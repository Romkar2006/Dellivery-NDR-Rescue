"""Adversarial chaos & resilience tests for the TMS Gateway (M2 + M4)."""

from __future__ import annotations

import asyncio
import json
import sqlite3

import httpx
import pytest

from backend.contracts import GoldAction
from backend.db.database import init_db
from backend.db.repository import NDRRepository
from backend.tms.client import TMSClient, TMSClientError
from backend.tms.rate_limiter import TokenBucketRateLimiter
from backend.tms.writeback import WriteBackService, make_idempotency_key


@pytest.mark.asyncio
async def test_tms_retries_5xx_and_429_and_never_retries_4xx():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(500, json={"error": "flaky"})
        if calls["count"] == 2:
            return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": "rate"})
        return httpx.Response(200, json={"awb": "DLV123", "status": "open"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        client = TMSClient("https://tms.local", "key-1", http_client=http_client, base_backoff=0.01)
        data = await client.get_shipment("DLV123")
        assert data["awb"] == "DLV123"
        assert calls["count"] == 3

    def bad_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "bad request"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_handler)) as http_client:
        client = TMSClient("https://tms.local", "key-1", http_client=http_client, base_backoff=0.01)
        with pytest.raises(TMSClientError) as exc:
            await client.get_shipment("DLV123")
        assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_dropped_write_response_verifies_via_read_without_double_booking():
    write_attempts = {"post": 0, "keys": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/reattempt"):
            write_attempts["post"] += 1
            write_attempts["keys"].append(request.headers.get("Idempotency-Key"))
            raise httpx.ReadTimeout("Dropped response after TMS committed write")
        if request.method == "GET" and request.url.path == "/v1/shipments/DLV999":
            return httpx.Response(200, json={"awb": "DLV999", "reattempt_date": "2026-12-26", "reattempt_slot": "morning"})
        return httpx.Response(404)

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    repo = NDRRepository(conn)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = TMSClient("https://tms.local", "key-1", http_client=http_client, base_backoff=0.01)
        wb = WriteBackService(client, repo=repo)
        res = await wb.execute_write(
            "DLV999",
            GoldAction.REATTEMPT,
            {"date": "2026-12-26", "slot": "morning", "note": "test"},
        )
        assert res["status"] == "written"
        assert write_attempts["post"] == 1  # Never resent after read verified it landed!

        # Second identical call is deduped locally by write-ahead idempotency record
        res2 = await wb.execute_write(
            "DLV999",
            GoldAction.REATTEMPT,
            {"date": "2026-12-26", "slot": "morning", "note": "test"},
        )
        assert res2["status"] == "deduped"
        assert write_attempts["post"] == 1


@pytest.mark.asyncio
async def test_address_write_rejects_unserviceable_pincode():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/pincodes/999999":
            return httpx.Response(200, json={"pincode": "999999", "serviceable": False})
        raise AssertionError("Address POST must not be called for unserviceable pincode!")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = TMSClient("https://tms.local", "key-1", http_client=http_client, base_backoff=0.01)
        wb = WriteBackService(client)
        with pytest.raises(TMSClientError) as exc:
            await wb.execute_write(
                "DLV555",
                GoldAction.ADDRESS_UPDATE,
                {"line1": "Flat 1", "landmark": "Park", "city": "Delhi", "pincode": "999999"},
            )
        assert exc.value.status_code == 422


def test_deterministic_idempotency_key():
    k1 = make_idempotency_key("AWB1", "reattempt", {"slot": "morning", "date": "2026-12-26"})
    k2 = make_idempotency_key("AWB1", "reattempt", {"date": "2026-12-26", "slot": "morning"})
    assert k1 == k2


@pytest.mark.asyncio
async def test_get_ndr_by_awb_filters_matching_awb():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/ndr":
            page = request.url.params.get("page", "1")
            if page == "1":
                return httpx.Response(
                    200,
                    json={
                        "items": [{"awb": "WRONG_FIRST_AWB"}, {"awb": "OTHER_AWB"}],
                        "next_page": 2,
                    },
                )
            return httpx.Response(200, json={"items": [{"awb": "TARGET_AWB", "status": "open"}]})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = TMSClient("https://tms.local", "key-1", http_client=http_client, base_backoff=0.01)
        item = await client.get_ndr_by_awb("TARGET_AWB")
        assert item is not None
        assert item["awb"] == "TARGET_AWB"


@pytest.fixture
def ledger():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    yield NDRRepository(conn)
    conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("shipment", [
    {"next_attempt": {"date": "2026-12-26", "slot": "morning"}},
    {"reattempt_date": "2026-12-26"},
    {"next_attempt": {"date": "2026-12-26"}},
])
async def test_ambiguous_write_requires_matching_date_and_slot(ledger, shipment):
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method == "POST":
            return httpx.Response(500)
        return httpx.Response(200, json=shipment)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        wb = WriteBackService(TMSClient("https://tms.local", "key", http_client=client), ledger)
        payload = {"date": "2026-12-26", "slot": "evening"}
        key = wb.idempotency_key_for("CASE1", GoldAction.REATTEMPT, payload)
        with pytest.raises(TMSClientError) as error:
            await wb.execute_write("CASE1", GoldAction.REATTEMPT, payload)
        assert error.value.uncertain
        assert ledger.get_idempotency_record(key)["status"] == "pending"
        assert calls == ["POST", "GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["line1", "landmark", "city", "pincode"])
async def test_address_readback_requires_all_fields(field):
    address = {"line1": "Flat 1", "landmark": "Park", "city": "Delhi", "pincode": "560038"}

    def handler(request):
        if "/pincodes/" in request.url.path:
            return httpx.Response(200, json={"serviceable": True})
        if request.method == "POST":
            raise httpx.ReadTimeout("Response lost")
        return httpx.Response(200, json={"address": {**address, field: "different"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        wb = WriteBackService(TMSClient("https://tms.local", "key", http_client=client))
        with pytest.raises(TMSClientError, match="did not confirm"):
            await wb.execute_write("CASE1", GoldAction.ADDRESS_UPDATE, address)


@pytest.mark.asyncio
async def test_500_read_before_retry_uses_original_key_and_shared_cooldown(monkeypatch):
    calls = []
    now = [0.0]
    limiter = TokenBucketRateLimiter(clock=lambda: now[0])

    async def advance(seconds):
        now[0] += seconds

    monkeypatch.setattr("backend.tms.rate_limiter.asyncio.sleep", advance)

    def handler(request):
        calls.append((request.method, request.headers.get("Idempotency-Key"), now[0]))
        if len(calls) == 1:
            return httpx.Response(500)
        if len(calls) == 2:
            return httpx.Response(200, json={"next_attempt": None})
        if len(calls) == 3:
            return httpx.Response(429, headers={"Retry-After": "45"})
        return httpx.Response(200, json={"status": "ok"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tms = TMSClient("https://tms.local", "key", http_client=client, rate_limiter=limiter)
        await WriteBackService(tms).execute_write(
            "CASE1", GoldAction.REATTEMPT, {"date": "2026-12-26", "slot": "evening"}
        )
    assert [method for method, _, _ in calls] == ["POST", "GET", "POST", "POST"]
    assert calls[0][1] == calls[2][1] == calls[3][1]
    assert calls[3][2] - calls[2][2] == pytest.approx(45)


@pytest.mark.asyncio
async def test_concurrent_claim_is_single_and_isolated_by_tenant_and_proposal(ledger):
    keys = []

    async def handler(request):
        keys.append(request.headers["Idempotency-Key"])
        assert ledger.get_idempotency_record(keys[-1])["status"] == "pending"
        await asyncio.sleep(0)
        return httpx.Response(200, json={"status": "ok", "private": "sensitive data"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        a = WriteBackService(TMSClient("https://tms.local", "a", http_client=client), ledger)
        b = WriteBackService(TMSClient("https://tms.local", "b", http_client=client), ledger)
        args = ("CASE1", GoldAction.REATTEMPT, {"date": "2026-12-26", "slot": "evening"})
        results = await asyncio.gather(*(a.execute_write(*args, operation_id="p1") for _ in range(8)))
        assert len(keys) == 1
        assert [r["status"] for r in results].count("written") == 1
        assert "sensitive" not in ledger.get_idempotency_record(keys[0])["response_json"]
        with pytest.raises(TMSClientError, match="different payload"):
            await a.execute_write(*args[:2], {**args[2], "slot": "morning"}, operation_id="p1")
        await b.execute_write(*args, operation_id="p1")
        await a.execute_write(*args, operation_id="p2")
        assert len(keys) == len(set(keys)) == 3


@pytest.mark.asyncio
async def test_restart_recovers_pending_by_read_only(ledger):
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(200, json={"next_attempt": {"date": "2026-12-26", "slot": "evening"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tms = TMSClient("https://tms.local", "key", http_client=client)
        payload = {"date": "2026-12-26", "slot": "evening"}
        key = WriteBackService(tms, ledger).idempotency_key_for("CASE1", GoldAction.REATTEMPT, payload)
        ledger.save_idempotency_record(key, "CASE1", "reattempt", json.dumps(payload, sort_keys=True))
        service = WriteBackService(tms, ledger)
        result = await service.recover_pending(key)
        assert result["tms_response"]["status"] == "verified_via_read"
        assert (await service.recover_pending(key))["status"] == "deduped"
        assert calls == ["GET"]


@pytest.mark.asyncio
async def test_rejected_write_is_not_retried_or_logged_with_remote_error_body(ledger):
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(422, json={"error": "sensitive detail"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        wb = WriteBackService(TMSClient("https://tms.local", "key", http_client=client), ledger)
        for _ in range(2):
            with pytest.raises(TMSClientError) as error:
                await wb.execute_write("CASE1", GoldAction.PREPAID, {})
            assert error.value.status_code == 422
            assert "sensitive" not in str(error.value)
        assert calls == ["POST"]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    {},
    {"status": "pending"},
    {"status": "ok", "next_attempt": {"date": "2026-12-26", "slot": "morning"}},
    {"status": "ok", "awb": "ANOTHER_SHIPMENT"},
])
async def test_unconfirmed_receipt_stays_pending(ledger, body):
    def handler(request):
        assert request.method == "POST"
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        wb = WriteBackService(TMSClient("https://tms.local", "key", http_client=client), ledger)
        args = ("CASE1", GoldAction.REATTEMPT, {"date": "2026-12-26", "slot": "evening"})
        with pytest.raises(TMSClientError) as error:
            await wb.execute_write(*args)
        assert error.value.uncertain
        assert ledger.get_idempotency_record(wb.idempotency_key_for(*args))["status"] == "pending"


@pytest.mark.asyncio
async def test_exhausted_429_defers_other_requests_on_the_same_key(monkeypatch):
    now = [0.0]
    limiter = TokenBucketRateLimiter(clock=lambda: now[0])

    async def advance(seconds):
        now[0] += seconds

    monkeypatch.setattr("backend.tms.rate_limiter.asyncio.sleep", advance)

    def handler(request):
        if not now[0]:
            return httpx.Response(429, headers={"Retry-After": "45"})
        return httpx.Response(200, json={"status": "open"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = TMSClient("https://tms.local", "key", rate_limiter=limiter, http_client=client, max_retries=0)
        second = TMSClient("https://tms.local", "key", rate_limiter=limiter, http_client=client)
        with pytest.raises(TMSClientError):
            await first.get_shipment("CASE1")
        await second.get_shipment("CASE2")
    assert now[0] == 45


@pytest.mark.asyncio
@pytest.mark.parametrize("ambiguous", [False, True])
async def test_stop_prevents_post_after_wait_or_before_retry(ledger, ambiguous):
    calls = []
    allowed = True

    class Limiter:
        async def acquire(self):
            nonlocal allowed
            await asyncio.sleep(0)
            if not ambiguous or len(calls) == 2:
                allowed = False

    def handler(request):
        calls.append(request.method)
        if request.method == "POST":
            return httpx.Response(503)
        return httpx.Response(200, json={"next_attempt": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        tms = TMSClient("https://tms.local", "key", rate_limiter=Limiter(), http_client=client)
        wb = WriteBackService(tms, ledger)
        args = ("CASE1", GoldAction.REATTEMPT, {"date": "2026-12-26", "slot": "evening"})
        with pytest.raises(TMSClientError) as error:
            await wb.execute_write(*args, before_send=lambda: allowed)
        assert error.value.status_code == 409
        assert error.value.uncertain == ambiguous
        assert calls == (["POST", "GET"] if ambiguous else [])
        record = ledger.get_idempotency_record(wb.idempotency_key_for(*args))
        assert record["status"] == ("pending" if ambiguous else "failed")
