"""Write-ahead TMS mutations with tenant isolation and read-only recovery."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
from collections.abc import Callable
from typing import Any, Optional, Protocol
from weakref import WeakValueDictionary

from backend.contracts import GoldAction
from backend.tms.client import TMSClient, TMSClientError, validate_awb, validate_pincode


class IdempotencyRepo(Protocol):
    def get_idempotency_record(self, key: str) -> Optional[dict[str, Any]]: ...
    def save_idempotency_record(self, key: str, awb: str, action: str, payload_json: str) -> bool: ...
    def mark_idempotency_done(self, key: str, response_json: str) -> None: ...
    def mark_idempotency_failed(self, key: str, status_code: int) -> None: ...


def make_idempotency_key(awb: str, action: str, payload: dict[str, Any]) -> str:
    """Create a deterministic key from a canonical mutation."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=True)
    digest = hashlib.sha256(f"{awb}:{action}:{canonical}".encode("utf-8")).hexdigest()
    return f"ndr-{awb}-{action}-{digest[:16]}"


_OPERATIONS: WeakValueDictionary[tuple[asyncio.AbstractEventLoop, str], asyncio.Lock] = WeakValueDictionary()
_LOCK = threading.Lock()


def _operation_lock(key: str) -> asyncio.Lock:
    """Coalesce simultaneous requests in a loop. SQLite arbitrates across workers."""
    ident = (asyncio.get_running_loop(), key)
    with _LOCK:
        lock = _OPERATIONS.get(ident)
        if lock is None:
            lock = asyncio.Lock()
            _OPERATIONS[ident] = lock
        return lock


_ENDPOINTS = {
    GoldAction.ADDRESS_UPDATE: "address",
    GoldAction.REATTEMPT: "reattempt",
    GoldAction.PREPAID: "payment-mode",
    GoldAction.RTO: "rto",
    GoldAction.OPT_OUT: "opt-out",
}


def _mutation(action: GoldAction, payload: dict[str, Any]) -> tuple[dict[str, Any], tuple[str, Any]]:
    if action == GoldAction.ADDRESS_UPDATE:
        fields = ("line1", "landmark", "city", "pincode")
        if any(not isinstance(payload.get(k), str) or not payload[k].strip() for k in fields):
            raise TMSClientError("Incomplete address", status_code=422)
        address = {k: payload[k].strip() for k in fields}
        validate_pincode(address["pincode"])
        return address, ("address", address)
    if action == GoldAction.REATTEMPT:
        if not payload.get("date") or payload.get("slot") not in ("morning", "afternoon", "evening"):
            raise TMSClientError("Missing date or invalid slot", status_code=422)
        schedule = dict(payload)
        return schedule, ("reattempt", schedule)
    if action == GoldAction.PREPAID:
        return {"mode": "prepaid"}, ("payment_mode", "prepaid")
    if action == GoldAction.RTO:
        return dict(payload), ("status", "rto")
    if action == GoldAction.OPT_OUT:
        return {}, ("opted_out", True)
    raise TMSClientError("Unsupported TMS action", status_code=422)


class WriteBackService:
    """Persist the exact instruction before its first POST and verify uncertain results."""

    def __init__(self, tms_client: TMSClient, repo: Optional[IdempotencyRepo] = None) -> None:
        self.tms_client = tms_client
        self.repo = repo
        tenant = json.dumps([tms_client.base_url, tms_client.api_key])
        self._prefix = "ndr-" + hashlib.sha256(tenant.encode()).hexdigest()[:24] + "-"

    async def is_pincode_serviceable(self, pincode: str) -> bool:
        res = await self.tms_client.check_pincode(pincode)
        if not isinstance(res.get("serviceable"), bool):
            raise TMSClientError("TMS serviceability unavailable", status_code=502)
        return res["serviceable"]

    def idempotency_key_for(
        self, awb: str, action: GoldAction, payload: dict[str, Any], *, scope: str = "", operation_id: str = "",
    ) -> str:
        normalized, _ = _mutation(action, payload)
        # A proposal ID identifies an immutable instruction. Legacy callers dedupe by payload.
        instruction = operation_id or make_idempotency_key(awb, action.value, normalized)
        identity = json.dumps([scope, validate_awb(awb), action.value, instruction])
        return self._prefix + hashlib.sha256(identity.encode()).hexdigest()

    async def execute_write(
        self,
        awb: str,
        action: GoldAction,
        payload: dict[str, Any],
        *,
        scope: str = "",
        operation_id: str = "",
        before_send: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        safe_awb = validate_awb(awb)
        if action not in _ENDPOINTS:
            return {"status": "no_write_required", "action": action.value}
        payload, marker = _mutation(action, payload)
        key = self.idempotency_key_for(safe_awb, action, payload, scope=scope, operation_id=operation_id)
        frozen = json.dumps(payload, sort_keys=True)
        async with _operation_lock(key):
            if self.repo:
                existing = self.repo.get_idempotency_record(key)
                if existing:
                    return await self._reconcile(existing, frozen)
            if action == GoldAction.ADDRESS_UPDATE and not await self.is_pincode_serviceable(payload["pincode"]):
                raise TMSClientError("Pincode is not serviceable", status_code=422)
            if self.repo and not self.repo.save_idempotency_record(key, safe_awb, action.value, frozen):
                return await self._reconcile(self.repo.get_idempotency_record(key), frozen)
            try:
                response = await self.tms_client.post_with_idempotency(
                    path=f"/v1/shipments/{safe_awb}/{_ENDPOINTS[action]}",
                    payload=payload, idempotency_key=key, awb=safe_awb, verify_marker=marker,
                    before_send=before_send,
                )
            except TMSClientError as exc:
                if self.repo and not exc.uncertain and exc.status_code and 400 <= exc.status_code < 500:
                    self.repo.mark_idempotency_failed(key, exc.status_code)
                raise
            return self._complete(key, response)

    async def recover_pending(self, key: str) -> dict[str, Any]:
        """Reconcile a previously claimed operation without sending another POST."""
        if self.repo is None or not key.startswith(self._prefix):
            raise TMSClientError("Unknown operation", status_code=404)
        async with _operation_lock(key):
            return await self._reconcile(self.repo.get_idempotency_record(key))

    async def _reconcile(self, record: Optional[dict[str, Any]], frozen: str | None = None) -> dict[str, Any]:
        if not record:
            raise TMSClientError("Unknown operation", status_code=404)
        key = record["idempotency_key"]
        if frozen is not None and record["payload_json"] != frozen:
            raise TMSClientError("Operation already has a different payload", status_code=409)
        if record["status"] == "done":
            return {"status": "deduped", "idempotency_key": key, "tms_response": json.loads(record["response_json"])}
        if record["status"] == "failed":
            code = json.loads(record["response_json"])["status_code"]
            raise TMSClientError("TMS previously rejected this operation", status_code=code)
        _, marker = _mutation(GoldAction(record["action"]), json.loads(record["payload_json"]))
        if not await self.tms_client.check_write_landed(record["awb"], marker):
            raise TMSClientError("Operation is pending verification", uncertain=True)
        return self._complete(key, {"status": "verified_via_read", "awb": record["awb"]})

    def _complete(self, key: str, response: dict[str, Any]) -> dict[str, Any]:
        if self.repo:
            # The remote response may include the entire customer record.
            status = "verified_via_read" if response.get("status") == "verified_via_read" else "acknowledged"
            self.repo.mark_idempotency_done(key, json.dumps({"status": status}))
        return {"status": "written", "idempotency_key": key, "tms_response": response}
