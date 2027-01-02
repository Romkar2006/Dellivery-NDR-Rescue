"""Ops console, customer handoff and NDR ingestion."""
import hashlib
import hmac
import json
import os
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from backend.agent.date_parser import IST, has_house_number, valid_delivery_dates_ist
from backend.agent.orchestrator import NDROrchestrator
from backend.api.workflow import (
    BASE_URL, Turn, case, client_for, commit_action, event, open_case, safe_message, tenant_scope,
)
from backend.contracts import AgentTurnResult, BrandConfig, ConvState, ExtractedOutcome, GoldAction, Language, Slot
from backend.db.repository import NDRRepository
from backend.safety.policy import contains_banned_promise
from backend.tms.client import TMSClient, TMSClientError, normalize_tms_ndr


def session_signature(key: str, expiry: str) -> str:
    return hmac.new(key.encode(), f"ops-session:{expiry}".encode(), hashlib.sha256).hexdigest()


def require_ops_auth(request: Request) -> None:
    key = os.getenv("OPS_API_KEY", "").strip()
    if not key:
        return
    token = request.headers.get("X-Ops-Key") or request.headers.get("Authorization", "").removeprefix("Bearer ")
    if hmac.compare_digest(token.encode(), key.encode()):
        return
    expiry, _, signature = request.cookies.get("ops_session", "").partition(".")
    if (expiry.isascii() and expiry.isdigit() and len(expiry) <= 12 and int(expiry) > time.time()
            and hmac.compare_digest(signature.encode(), session_signature(key, expiry).encode())):
        return
    raise HTTPException(401, "Unauthorized Ops access")


router = APIRouter(prefix="/api", tags=["ops"])
protected = APIRouter(dependencies=[Depends(require_ops_auth)])


class SessionRequest(BaseModel):
    key: str = Field(min_length=1, max_length=256)


@router.post("/ops/session")
async def login(req: SessionRequest, request: Request, response: Response):
    key = os.getenv("OPS_API_KEY", "").strip()
    if not key or not hmac.compare_digest(req.key.encode(), key.encode()):
        raise HTTPException(401, "Invalid Ops key")
    expiry = str(int(time.time()) + 3600)
    response.set_cookie("ops_session", f"{expiry}.{session_signature(key, expiry)}", max_age=3600,
                        httponly=True, samesite="strict", secure=request.url.scheme == "https")
    return {"status": "ok"}


def get_repo() -> NDRRepository:
    raise RuntimeError("Repository dependency not configured")


class HumanReplyRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class OpsResolveRequest(BaseModel):
    action: GoldAction
    confirmed: bool = False
    date_str: date | None = None
    slot: Slot | None = None
    line1: str | None = Field(None, max_length=250)
    landmark: str | None = Field(None, max_length=150)
    city: str | None = Field(None, max_length=100)
    pincode: str | None = Field(None, pattern=r"^[1-9][0-9]{5}$")


@protected.get("/ops/conversations")
async def list_ops_conversations(
    status: str | None = None, reason_code: str | None = None, language: str | None = None,
    brand: str | None = None, awb: str | None = None, sort: str = Query("urgency", pattern="^(urgency|recent)$"),
    offset: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=200), repo: NDRRepository = Depends(get_repo),
):
    items = repo.list_conversations(status, reason_code, language, brand, awb, limit + 1, offset, sort=sort)
    return {"items": items[:limit], "next_offset": offset + limit if len(items) > limit else None}


@protected.get("/ops/conversations/{conv_id}")
async def get_ops_conversation_detail(conv_id: str, repo: NDRRepository = Depends(get_repo)):
    conv, ndr = case(repo, conv_id)
    scope = conv.pop("scope")
    for field in ("tms_api_key_ref", "snapshot", "chat_token_hash", "write_key"):
        conv.pop(field, None)
    if repo.is_opted_out(ndr.awb, ndr.customer.phone, scope):
        conv["state"] = "OPTED_OUT"
    ndr.customer.phone = ""
    conv["language"] = conv["last_language"] or conv["language"]
    return {"conversation": conv, "messages": repo.get_messages(conv_id),
            "timeline": repo.get_timeline(ndr.awb, scope), "ndr": ndr}


def ensure_contact(repo: NDRRepository, conv: dict, ndr) -> None:
    if repo.suppressed(conv, ndr):
        raise HTTPException(409, "Customer opted out")
    if repo.find_case(conv["scope"], ndr.awb)["id"] != conv["id"]:
        raise HTTPException(409, "A newer NDR exists")


@protected.post("/ops/conversations/{conv_id}/takeover")
async def takeover_conversation(conv_id: str, active: bool = True, repo: NDRRepository = Depends(get_repo)):
    conv, ndr = case(repo, conv_id)
    ensure_contact(repo, conv, ndr)
    if conv["state"] in ("RESOLVED", "CLOSED_POLITELY", "WRITING") or (not active and conv["write_key"]):
        raise HTTPException(409, "Case cannot change ownership")
    if active != bool(conv["human_takeover"]):
        resume = conv["previous_state"] if conv["previous_state"] in ("CONTACTED", "COLLECTING", "REMINDER_SENT") else "COLLECTING"
        if not active and conv["previous_state"] == "AWAITING_CONFIRM":
            repo.update_conversation_state(conv_id, ConvState.COLLECTING, collected=ExtractedOutcome())
        with repo.conn:
            repo.conn.execute(
                """UPDATE conversations SET human_takeover=?, previous_state=?,
                   state=?, handoff_reason=?, proposal_id=NULL,
                   detected_language=CASE WHEN ? THEN detected_language END,
                   handoff_summary=CASE WHEN ? THEN handoff_summary END WHERE id=?""",
                (int(active), conv["state"] if active else None, "HANDED_TO_OPS" if active else resume,
                 "manual_ops_takeover" if active else None, active, active, conv_id),
            )
        event(repo, conv, "HUMAN_TAKEOVER", f"Ops takeover set to {active}")
    return {"status": "ok", "human_takeover": active}


@protected.post("/ops/conversations/{conv_id}/reply")
async def human_ops_reply(conv_id: str, req: HumanReplyRequest, repo: NDRRepository = Depends(get_repo)):
    conv, ndr = case(repo, conv_id)
    ensure_contact(repo, conv, ndr)
    if not conv["human_takeover"]:
        raise HTTPException(409, "Take over before replying")
    if not req.text.strip() or contains_banned_promise(req.text):
        raise HTTPException(422, "Use a policy-compliant reply")
    masked = safe_message(req.text, ndr)
    if masked != req.text:
        raise HTTPException(422, "Remove customer contact or address details before sending")
    repo.add_message(conv_id, "ops_human", masked)
    event(repo, conv, "OPS_HUMAN_REPLY", "Desk reply added to customer inbox")
    return {"status": "sent"}


def desk_outcome(req: OpsResolveRequest) -> ExtractedOutcome:
    if not req.confirmed:
        raise HTTPException(400, "Record the customer's confirmation first")
    outcome = ExtractedOutcome(action=req.action)
    if req.action == GoldAction.REATTEMPT:
        if not req.slot or req.date_str not in valid_delivery_dates_ist():
            raise HTTPException(422, "Select a valid IST date and slot")
        outcome.date_str = req.date_str.isoformat()
        outcome.slot = req.slot
        outcome.day_offset = (req.date_str - datetime.now(IST).date()).days
    elif req.action == GoldAction.ADDRESS_UPDATE:
        if not all(field and field.strip() for field in (req.line1, req.landmark, req.city, req.pincode)):
            raise HTTPException(422, "Full address, landmark, city and PIN required")
        if not has_house_number(req.line1):
            raise HTTPException(422, "House or flat number required")
        outcome.line1 = req.line1.strip()
        outcome.landmark = req.landmark.strip()
        outcome.city = req.city.strip()
        outcome.pincode = req.pincode
    elif req.action == GoldAction.RTO:
        outcome.rto_reason = "Customer refused / cancelled"
    elif req.action != GoldAction.PREPAID:
        raise HTTPException(400, "Unsupported desk action")
    return outcome


@protected.post("/ops/conversations/{conv_id}/resolve")
async def resolve_ops_conversation(conv_id: str, req: OpsResolveRequest, repo: NDRRepository = Depends(get_repo)):
    async with repo.lock_for(conv_id):
        conv, ndr = case(repo, conv_id)
        ensure_contact(repo, conv, ndr)
        outcome = desk_outcome(req)
        if conv["verified_at"]:
            existing = ExtractedOutcome.model_validate_json(conv["collected_json"])
            fields = ("action", "slot", "date_str", "line1", "landmark", "city", "pincode")
            if any(getattr(existing, f) != getattr(outcome, f) for f in fields):
                raise HTTPException(409, "A different action was already confirmed")
        else:
            if not conv["human_takeover"] or conv["write_key"]:
                raise HTTPException(409, "Take over the case and reconcile any pending writes first")
            if req.action not in repo.get_brand_config(ndr.brand).allowed_actions:
                raise HTTPException(422, "Action disabled for this brand")
            tms = client_for(repo, conv)
            if not tms:
                raise HTTPException(409, "No TMS session for this case")
            if outcome.slot:
                booked = repo.count_slot_bookings(ndr.address.pincode, outcome.date_str, outcome.slot.value, conv["scope"])
                if booked >= int(os.getenv("MAX_SLOT_CAPACITY", "30")):
                    raise HTTPException(409, "Slot is full")
            payload = NDROrchestrator()._build_write_payload(ndr, outcome)
            result = AgentTurnResult(state=ConvState.RESOLVED, reply_text="", extracted=outcome,
                                     should_write_tms=True, write_payload=payload)
            turn = await commit_action(repo, conv, ndr, result, tms, Language(conv["language"]), desk=True)
            if turn.error or not turn.verified:
                raise HTTPException(turn.error or 409, "TMS update could not be confirmed")
            event(repo, conv, "OPS_RESOLVED", f"Verified {req.action.value}")
        return {"status": "resolved", "verified": True, "conversation_id": conv_id, "awb": ndr.awb,
                "action": req.action, "date": outcome.date_str, "slot": outcome.slot}


@protected.get("/ops/metrics")
async def get_ops_metrics(repo: NDRRepository = Depends(get_repo)) -> dict[str, Any]:
    return repo.get_metrics()


@protected.get("/ops/dispatch-plan")
async def get_ops_dispatch_plan(
    pincode: Optional[str] = None,
    slot: Optional[str] = None,
    repo: NDRRepository = Depends(get_repo),
) -> dict[str, Any]:
    key = os.getenv("TMS_API_KEY", "").strip()
    return repo.get_dispatch_plan(pincode=pincode, slot=slot, scope=tenant_scope(key, "tms") if key else None)


class VoiceCallbackRequest(BaseModel):
    awb: str = Field(min_length=3, max_length=64)
    call_status: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z_-]+$")
    dtmf_digit: Optional[str] = Field(default=None, max_length=1, pattern=r"^[0-9*#]$")


@protected.post("/ops/webhook/voice/status")
async def voice_status_callback(
    req: VoiceCallbackRequest,
    repo: NDRRepository = Depends(get_repo),
) -> dict[str, Any]:
    """Inbound telephony status callback (Twilio/Exotel) logging voice outcome to timeline."""
    from backend.tms.client import validate_awb

    try:
        safe_awb = validate_awb(req.awb)
    except TMSClientError as exc:
        raise HTTPException(400, "Invalid AWB") from exc
    detail = f"status={req.call_status}" + (f", dtmf={req.dtmf_digit}" if req.dtmf_digit else "")
    conv = repo.find_case(tenant_scope(os.getenv("TMS_API_KEY", "").strip(), "tms"), safe_awb)
    if not conv:
        raise HTTPException(404, "Unknown shipment")
    event(repo, conv, "VOICE_CALLBACK", detail)
    return {"status": "recorded", "awb": safe_awb, "detail": detail}


@protected.get("/brands/{brand}", response_model=BrandConfig)
async def get_brand_config(brand: str, repo: NDRRepository = Depends(get_repo)) -> BrandConfig:
    return repo.get_brand_config(brand)


@protected.put("/brands/{brand}", response_model=BrandConfig)
async def update_brand_config(
    brand: str, cfg: BrandConfig, repo: NDRRepository = Depends(get_repo)
) -> BrandConfig:
    cfg.brand = brand
    repo.upsert_brand_config(cfg)
    return cfg



@protected.post("/ndr/sync")
async def sync_ndrs(
    limit: int = Query(default=20, ge=1, le=200),
    repo: NDRRepository = Depends(get_repo),
) -> dict:
    """Resume the last page and process each event before advancing the durable cursor."""
    key = os.getenv("TMS_API_KEY", "").strip()
    scope = tenant_scope(key, "tms")
    source = "tms" if key else "seed"
    started = synced = 0
    async with repo.sync_lock:
        page, offset = repo.cursor(scope)
        tms = TMSClient(os.getenv("TMS_BASE_URL", BASE_URL), key) if key else None
        while synced < limit:
            if tms:
                try:
                    data = await tms.get_ndr_page(status="open", page=page, per_page=50)
                except TMSClientError as exc:
                    raise HTTPException(502, "NDR feed unavailable") from exc
                items = data.get("items") or data.get("data") or data.get("ndrs") or []
                next_page = data.get("next_page")
            else:
                path = Path("ndr_events.jsonl")
                if not path.exists():
                    break
                from itertools import islice
                with path.open(encoding="utf8") as file:
                    lines = list(islice(file, (page - 1) * 50, page * 50 + 1))
                items = [json.loads(line) for line in lines[:50]]
                next_page = page + 1 if len(lines) > 50 else None
            for raw in items[offset:]:
                ndr = normalize_tms_ndr(raw)
                _, _, opened = await open_case(repo, ndr, source, scope)
                started += opened
                synced += 1
                offset += 1
                if synced == limit:
                    break
            if offset < len(items):
                repo.set_cursor(scope, page, offset)
                break
            if not next_page:
                repo.set_cursor(scope, 1, 0)
                break
            if int(next_page) <= page:
                raise HTTPException(502, "Invalid NDR page sequence")
            page, offset = int(next_page), 0
            repo.set_cursor(scope, page, offset)
    return {"source": "tms_sandbox" if key else "local_seed", "synced": synced, "conversations_started": started}


async def advance_timeout(repo: NDRRepository, cid: str, *, simulate: bool = False,
                          expected_state: str | None = None) -> Turn:
    async with repo.lock_for(cid):
        conv, ndr = case(repo, cid)
        if repo.suppressed(conv, ndr):
            return Turn(ConvState.OPTED_OUT)
        state = ConvState(conv["state"])
        if (conv["human_takeover"] or state not in (ConvState.CONTACTED, ConvState.REMINDER_SENT)
                or expected_state and state != expected_state):
            return Turn(state)
        result = await NDROrchestrator().handle_no_reply_timeout(
            ndr, state, brand_config=repo.get_brand_config(ndr.brand)
        )
        latest = repo.get_conversation(cid)
        if repo.suppressed(latest, ndr):
            return Turn(ConvState.OPTED_OUT)
        if latest["human_takeover"] or latest["state"] != state.value:
            return Turn(ConvState(latest["state"]))
        repo.update_conversation_state(cid, result.state, handoff_reason=result.handoff_reason,
                                       handoff_summary=result.handoff_summary)
        if result.state == ConvState.REMINDER_SENT:
            repo.add_message(cid, "agent", result.reply_text)
            event(repo, conv, "REMINDER_SENT", "One reminder sent")
            return Turn(result.state, result.reply_text)
        event(repo, conv, "OPS_HANDOFF", "No response after one reminder")
        url = os.getenv("VOICE_WEBHOOK_URL", "").strip()
        if not simulate and url and conv["source"] == "tms" and not repo.suppressed(conv, ndr):
            try:
                async with httpx.AsyncClient(timeout=5) as client:
                    response = await client.post(url, json={"awb": ndr.awb, "brand": ndr.brand,
                                                           "language": conv["language"]})
                    response.raise_for_status()
                event(repo, conv, "VOICE_REQUEST_ACCEPTED", f"HTTP {response.status_code}")
            except httpx.HTTPError:
                event(repo, conv, "VOICE_REQUEST_FAILED", "Provider unavailable")
        return Turn(result.state)


async def sweep_no_reply_timeouts(repo: NDRRepository, timeout_minutes: int = 15) -> dict[str, int]:
    reminded = escalated = 0
    for conv in repo.list_stale_no_reply_conversations(timeout_minutes):
        if conv["source"] == "eval":
            continue
        result = await advance_timeout(repo, conv["id"], expected_state=conv["state"])
        reminded += result.state == ConvState.REMINDER_SENT and bool(result.reply)
        escalated += result.state == ConvState.HANDED_TO_OPS and conv["state"] == "REMINDER_SENT"
    return {"reminded": reminded, "escalated": escalated}


router.include_router(protected)
