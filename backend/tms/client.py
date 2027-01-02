"""Resilient async TMS HTTP client with rate limiting, retries, and dropped-response recovery."""

from __future__ import annotations

import asyncio
import math
import random
import re
from collections.abc import Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional

import httpx

from backend.contracts import AddressInfo, CustomerInfo, ItemInfo, Language, NDREvent, ReasonCode
from backend.tms.rate_limiter import TokenBucketRateLimiter, get_shared_rate_limiter

_VALID_AWB_RE = re.compile(r"^[A-Za-z0-9_.-]{3,64}$")
_VALID_PINCODE_RE = re.compile(r"^\d{6}$")


def validate_awb(awb: str) -> str:
    """Validate AWB to prevent URL path traversal or query injection."""
    clean = awb.strip()
    if not clean or ".." in clean or not _VALID_AWB_RE.fullmatch(clean):
        raise TMSClientError("Invalid AWB format", status_code=400)
    return clean


def validate_pincode(pincode: str) -> str:
    """Validate Indian 6-digit pincode before interpolating into URL path."""
    clean = pincode.strip()
    if not _VALID_PINCODE_RE.fullmatch(clean):
        raise TMSClientError("Invalid pincode format", status_code=422)
    return clean


class TMSClientError(Exception):
    """Raised when a TMS request fails permanently (e.g. 4xx or exhausted retries)."""

    def __init__(self, message: str, status_code: Optional[int] = None, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.uncertain = uncertain


def _retry_after(value: str, fallback: float) -> float:
    try:
        delay = float(value)
    except ValueError:
        try:
            timestamp = parsedate_to_datetime(value)
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            delay = (timestamp - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            delay = fallback
    return max(0.01, delay) if math.isfinite(delay) else fallback


def _map_language(raw_lang: Optional[str]) -> Optional[Language]:
    if not raw_lang:
        return None
    val = raw_lang.strip().lower()
    for lang in Language:
        if lang.value == val:
            return lang
    return None


def normalize_tms_ndr(raw: dict[str, Any]) -> NDREvent:
    """Convert raw TMS/JSONL NDR payload into a normalized NDREvent contract."""
    cust_raw = raw.get("customer") or {}
    addr_raw = raw.get("address") or {}
    items_raw = raw.get("items") or []

    customer = CustomerInfo(
        name=str(cust_raw.get("name", "")),
        phone=str(cust_raw.get("phone", "")),
        language=_map_language(cust_raw.get("preferred_language") or cust_raw.get("language")),
    )
    address = AddressInfo(
        line1=str(addr_raw.get("line1", "")),
        line2=addr_raw.get("line2"),
        landmark=addr_raw.get("landmark"),
        city=str(addr_raw.get("city", "")),
        state=addr_raw.get("state"),
        pincode=str(addr_raw.get("pincode", "")),
    )
    try:
        rc = ReasonCode(str(raw.get("reason_code", "")).strip())
    except ValueError:
        rc = ReasonCode.CUSTOMER_NOT_REACHABLE

    def _safe_int(val: Any, default: int = 1) -> int:
        try:
            return int(val) if val is not None else default
        except (TypeError, ValueError):
            return default

    def _safe_float(val: Any, default: float = 0.0) -> float:
        try:
            return float(val) if val is not None else default
        except (TypeError, ValueError):
            return default

    items = [
        ItemInfo(
            name=str(it.get("name", "")),
            sku=it.get("sku"),
            quantity=_safe_int(it.get("quantity") or it.get("qty"), 1),
            price=_safe_float(it.get("price"), 0.0),
        )
        for it in items_raw
        if isinstance(it, dict)
    ]
    return NDREvent(
        ndr_id=raw.get("ndr_id"),
        awb=str(raw.get("awb", "")),
        brand=str(raw.get("brand", "")),
        reason_code=rc,
        attempt_number=_safe_int(raw.get("attempt_number") or raw.get("attempt_no"), 1),
        cod_amount=_safe_float(raw.get("cod_amount"), 0.0),
        is_cod=str(raw.get("payment_mode", "COD")).upper() == "COD" if "payment_mode" in raw else bool(raw.get("is_cod", True)),
        customer=customer,
        address=address,
        items=items,
        created_at=raw.get("created_at"),
        ndr_at=raw.get("ndr_at") or raw.get("attempted_at"),
        status=str(raw.get("status", "open")),
    )


class TMSClient:
    """Async client for Dellivery TMS API with shared rate-limit & retry/idempotency."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        rate_limiter: Optional[TokenBucketRateLimiter] = None,
        http_client: Optional[httpx.AsyncClient] = None,
        max_retries: int = 4,
        base_backoff: float = 0.4,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.rate_limiter = rate_limiter or get_shared_rate_limiter(api_key, max_per_minute=28)
        self._external_client = http_client
        self.max_retries = max_retries
        self.base_backoff = base_backoff

    def _headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        if extra:
            headers.update(extra)
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        extra_headers: Optional[dict[str, str]] = None,
        verify_awb_on_ambiguous: Optional[str] = None,
        verify_marker: Optional[tuple[str, Any]] = None,
        before_send: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"

        async def _execute_with_client(client: httpx.AsyncClient) -> dict[str, Any]:
            ambiguous = False
            is_write = bool(verify_awb_on_ambiguous)
            for attempt in range(self.max_retries + 1):
                await self.rate_limiter.acquire()
                if before_send is not None and not before_send():
                    raise TMSClientError("Write no longer authorized", status_code=409, uncertain=ambiguous)
                try:
                    resp = await client.request(
                        method, url, params=params, json=json_body,
                        headers=self._headers(extra_headers), timeout=12.0,
                    )
                except httpx.TransportError:
                    error = TMSClientError("TMS transport failure", uncertain=is_write)
                else:
                    code = resp.status_code
                    if code == 429:
                        delay = _retry_after(resp.headers.get("Retry-After", ""), self._jitter_backoff(attempt))
                        self.rate_limiter.defer(delay)
                        if attempt == self.max_retries:
                            raise TMSClientError("TMS rate limit exceeded", status_code=429, uncertain=ambiguous)
                        continue
                    if 400 <= code < 500:
                        raise TMSClientError(f"TMS 4xx ({code})", status_code=code, uncertain=ambiguous)
                    if 500 <= code < 600:
                        error = TMSClientError(f"TMS 5xx ({code})", status_code=code, uncertain=is_write)
                    else:
                        if not resp.is_success or code == 202:
                            raise TMSClientError("Unconfirmed TMS response", status_code=code, uncertain=is_write)
                        if not resp.content and code == 204:
                            return {"status": "ok"}
                        try:
                            data = resp.json()
                        except ValueError:
                            data = None
                        if not isinstance(data, dict) or data.get("error") or data.get("success") is False:
                            raise TMSClientError("Invalid TMS response", status_code=code, uncertain=is_write)
                        if verify_awb_on_ambiguous:
                            await self._validate_receipt(data, verify_awb_on_ambiguous, verify_marker)
                        return data

                ambiguous = is_write
                # A first-attempt 5xx can mean the write already committed.
                if verify_awb_on_ambiguous and await self.check_write_landed(verify_awb_on_ambiguous, verify_marker):
                    return {"status": "verified_via_read", "awb": verify_awb_on_ambiguous}
                if attempt == self.max_retries:
                    raise error
                await asyncio.sleep(self._jitter_backoff(attempt))
            raise TMSClientError("TMS retry budget exhausted")

        if self._external_client is not None:
            return await _execute_with_client(self._external_client)
        async with httpx.AsyncClient() as client:
            return await _execute_with_client(client)

    def _jitter_backoff(self, attempt: int) -> float:
        return self.base_backoff * (2**attempt) + random.uniform(0.05, 0.25)

    async def check_write_landed(self, awb: str, verify_marker: Optional[tuple[str, Any]]) -> bool:
        """Only a complete matching shipment can prove a write committed."""
        try:
            shipment = await self.get_shipment(awb)
        except TMSClientError as exc:
            raise TMSClientError("TMS read-back unavailable", uncertain=True) from exc
        return self._matches_shipment(shipment, awb, verify_marker)

    async def _validate_receipt(self, data: dict[str, Any], awb: str, marker: Optional[tuple[str, Any]]) -> None:
        if not data or data.get("status") in ("failed", "error", "pending") or data.get("awb", awb) != awb:
            raise TMSClientError("Unconfirmed TMS write", uncertain=True)
        if marker:
            field = marker[0]
            # Some TMS responses include shipment details. A contradictory receipt
            # must never be accepted just because the HTTP status was 200.
            contains_result = (field in data and field != "reattempt") or (
                field == "reattempt" and ("next_attempt" in data or "reattempt_date" in data)
            )
            if contains_result and (field != "status" or data["status"] == "rto"):
                if not self._matches_shipment(data, awb, marker):
                    raise TMSClientError("TMS receipt disagrees with the requested action", uncertain=True)
                return
        if data.get("status") in ("ok", "success", "written", "updated", "scheduled", "confirmed", "deduped") or (
            data.get("ok") is True or data.get("success") is True
        ):
            return
        if not await self.check_write_landed(awb, marker):
            raise TMSClientError("Unconfirmed TMS write", uncertain=True)

    def _matches_shipment(self, shipment: dict[str, Any], awb: str, verify_marker: Optional[tuple[str, Any]]) -> bool:
        if not verify_marker or shipment.get("awb", awb) != awb:
            raise TMSClientError("TMS read-back cannot verify this shipment", uncertain=True)
        field, expected = verify_marker
        if field == "reattempt":
            attempt = shipment.get("next_attempt")
            if attempt is None and shipment.get("reattempt_date"):
                attempt = {"date": shipment["reattempt_date"], "slot": shipment.get("reattempt_slot")}
            if attempt is None and ("next_attempt" in shipment or shipment.get("status") == "open"):
                return False
            if isinstance(attempt, dict) and all(
                expected.get(k) and attempt.get(k) == expected[k] for k in ("date", "slot")
            ):
                return True
            raise TMSClientError("TMS read-back did not confirm the requested date and slot", uncertain=True)
        if field == "address":
            address = shipment.get("address")
            if isinstance(address, dict) and all(
                expected.get(k) and address.get(k) is not None
                and self._normalized_field(address[k]) == self._normalized_field(expected[k])
                for k in ("line1", "landmark", "city", "pincode")
            ):
                return True
            raise TMSClientError("TMS read-back did not confirm the requested address", uncertain=True)
        if shipment.get(field) == expected:
            return True
        if field not in shipment:
            raise TMSClientError("TMS read-back lacks the requested field", uncertain=True)
        return False

    @staticmethod
    def _normalized_field(value: Any) -> str:
        return " ".join(str(value).split()).casefold()

    async def get_ndr_page(self, status: str = "open", page: int = 1, per_page: int = 50) -> dict[str, Any]:
        return await self._request("GET", "/v1/ndr", params={"status": status, "page": page, "per_page": per_page})

    async def poll_open_ndrs(self, max_pages: int = 50) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        page = 1
        while page <= max_pages:
            data = await self.get_ndr_page(status="open", page=page, per_page=50)
            items = data.get("items") or data.get("data") or data.get("ndrs") or []
            results.extend(items)
            if not data.get("next_page"):
                break
            page = int(data["next_page"]) if isinstance(data["next_page"], int) else page + 1
        return results

    async def get_ndr_by_awb(self, awb: str, max_pages: int = 10) -> Optional[dict[str, Any]]:
        safe_awb = validate_awb(awb)
        target = safe_awb.strip().upper()
        page = 1
        while page <= max_pages:
            params: dict[str, Any] = {"awb": safe_awb} if page == 1 else {"page": page, "per_page": 50}
            data = await self._request("GET", "/v1/ndr", params=params)
            if isinstance(data, dict) and "awb" in data and "items" not in data and "data" not in data and "ndrs" not in data:
                return data if str(data.get("awb", "")).strip().upper() == target else None
            items = data.get("items") or data.get("data") or data.get("ndrs") or []
            for item in items:
                if isinstance(item, dict) and str(item.get("awb", "")).strip().upper() == target:
                    return item
            if not data.get("next_page"):
                break
            page = int(data["next_page"]) if isinstance(data["next_page"], int) else page + 1

        try:
            shipment = await self.get_shipment(safe_awb)
            if isinstance(shipment, dict) and str(shipment.get("awb", "")).strip().upper() == target:
                return shipment
        except TMSClientError:
            pass
        return None

    async def get_shipment(self, awb: str) -> dict[str, Any]:
        safe_awb = validate_awb(awb)
        return await self._request("GET", f"/v1/shipments/{safe_awb}")

    async def check_pincode(self, pincode: str) -> dict[str, Any]:
        safe_pin = validate_pincode(pincode)
        return await self._request("GET", f"/v1/pincodes/{safe_pin}")

    async def post_with_idempotency(
        self,
        path: str,
        payload: dict[str, Any],
        idempotency_key: str,
        awb: str,
        verify_marker: Optional[tuple[str, Any]] = None,
        before_send: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        if path.endswith("/reattempt"):
            verify_marker = ("reattempt", payload)
        elif path.endswith("/address"):
            verify_marker = ("address", payload)
        return await self._request(
            "POST",
            path,
            json_body=payload,
            extra_headers={"Idempotency-Key": idempotency_key},
            verify_awb_on_ambiguous=awb,
            verify_marker=verify_marker,
            before_send=before_send,
        )
