"""Customer simulator and inbound messaging channel."""
import hashlib
import hmac
import os
import uuid

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from backend.api.workflow import BASE_URL, case, client_for, event, open_case, receive, tenant_scope
from backend.contracts import ExtractedOutcome, GoldAction, Language, NDREvent, ReasonCode
from backend.db.repository import NDRRepository
from backend.tms.client import TMSClient, TMSClientError, normalize_tms_ndr, validate_awb

router = APIRouter(prefix="/api/chat", tags=["chat-simulator"])


def get_repo() -> NDRRepository:
    raise RuntimeError("Repository dependency not configured")


class ChatStartRequest(BaseModel):
    awb: str | None = None
    reason_code: ReasonCode = ReasonCode.CUSTOMER_NOT_REACHABLE
    language: Language | None = Language.EN
    brand: str = "Wakefit"
    customer_name: str = "Customer"


class ChatMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    proposal_id: str | None = None


def check_token(conv: dict, token: str | None) -> None:
    if conv["source"] == "eval" or not token or not hmac.compare_digest(
        conv["chat_token_hash"] or "", hashlib.sha256(token.encode()).hexdigest()
    ):
        raise HTTPException(403, "Invalid customer session")


@router.post("/start")
async def start_chat(req: ChatStartRequest, request: Request, repo: NDRRepository = Depends(get_repo)):
    if req.awb:
        from backend.api.ops_routes import require_ops_auth
        require_ops_auth(request)
        try:
            awb = validate_awb(req.awb)
        except TMSClientError as exc:
            raise HTTPException(400, "Invalid AWB") from exc
        key = os.getenv("TMS_API_KEY", "").strip()
        scope = tenant_scope(key, "tms")
        existing = repo.find_case(scope, awb)
        if existing:
            ndr = repo.snapshot(existing)
            source = existing["source"]
        elif key:
            try:
                raw = await TMSClient(os.getenv("TMS_BASE_URL", BASE_URL), key).get_ndr_by_awb(awb)
            except TMSClientError as exc:
                raise HTTPException(502, "TMS lookup failed") from exc
            if not raw or raw.get("awb") != awb:
                raise HTTPException(404, "Shipment not found")
            ndr = normalize_tms_ndr(raw)
            source = "tms"
        else:
            raise HTTPException(404, "Shipment not found")
    else:
        source, scope = "demo", "local"
        ndr = NDREvent(
            awb=f"DLVDEMO{uuid.uuid4().hex[:10].upper()}", brand=req.brand, reason_code=req.reason_code,
            cod_amount=799, customer={"name": req.customer_name, "language": req.language},
            address={"line1": "108 Civil Lines", "city": "Bengaluru", "pincode": "560038"},
        )
    cid, reply, _ = await open_case(repo, ndr, source, scope)
    if not cid:
        raise HTTPException(409, "Contact opted out")
    return {"conversation_id": cid, "awb": ndr.awb, "chat_token": repo.issue_chat_token(cid),
            "state": repo.get_conversation(cid)["state"], "source": source,
            "messages": [{"sender": "agent", "text": reply}] if reply else []}


@router.get("/{conv_id}/messages")
async def read_messages(conv_id: str, after: int = 0, x_chat_token: str | None = Header(None),
                        repo: NDRRepository = Depends(get_repo)):
    conv, ndr = case(repo, conv_id)
    check_token(conv, x_chat_token)
    messages = [{"id": m["id"], "sender": m["sender"], "text": m["text_masked"]}
                for m in repo.get_messages(conv_id, after)]
    if messages:
        repo.mark_inbox_read(conv_id)
    state = "OPTED_OUT" if repo.suppressed(conv, ndr) else conv["state"]
    proposal = None
    if state == "AWAITING_CONFIRM":
        outcome = ExtractedOutcome.model_validate_json(conv["collected_json"])
        if outcome.action == GoldAction.ADDRESS_UPDATE:
            # Only the authenticated customer inbox can display the current proposed address.
            proposal = outcome.model_dump(include={"line1", "city", "landmark", "pincode"})
    return {"state": state, "messages": messages, "address_proposal": proposal,
            "proposal_id": conv["proposal_id"] if state == "AWAITING_CONFIRM" else None}


@router.post("/{conv_id}/message")
async def send_chat_message(conv_id: str, req: ChatMessageRequest, x_chat_token: str | None = Header(None),
                            repo: NDRRepository = Depends(get_repo)):
    conv, _ = case(repo, conv_id)
    check_token(conv, x_chat_token)
    turn = await receive(repo, conv_id, req.text, client_for(repo, conv), req.proposal_id)
    return {"state": turn.state.value, "verified": turn.verified,
            "messages": [{"sender": "agent", "text": turn.reply}] if turn.reply else []}


@router.post("/{conv_id}/simulate-no-reply")
async def simulate_no_reply(conv_id: str, x_chat_token: str | None = Header(None),
                            repo: NDRRepository = Depends(get_repo)):
    from backend.api.ops_routes import advance_timeout
    conv, _ = case(repo, conv_id)
    check_token(conv, x_chat_token)
    if conv["source"] not in ("demo", "seed"):
        raise HTTPException(403, "Simulation restricted to demo cases")
    turn = await advance_timeout(repo, conv_id, simulate=True)
    return {"state": turn.state.value, "messages": [{"sender": "agent", "text": turn.reply}] if turn.reply else []}


class WhatsAppWebhookRequest(BaseModel):
    awb: str = Field(min_length=3, max_length=64)
    text: str = Field(min_length=1, max_length=2000)
    proposal_id: str | None = None


@router.post("/webhook/whatsapp")
async def whatsapp_inbound_webhook(req: WhatsAppWebhookRequest, authorization: str | None = Header(None),
                                   repo: NDRRepository = Depends(get_repo)):
    key = os.getenv("TMS_API_KEY", "").strip()
    token = os.getenv("WHATSAPP_API_TOKEN", "").strip()
    if (key or token) and (not token or not hmac.compare_digest(authorization or "", f"Bearer {token}")):
        raise HTTPException(401, "Unauthorized webhook")
    try:
        awb = validate_awb(req.awb)
    except TMSClientError as exc:
        raise HTTPException(400, "Invalid AWB") from exc
    conv = repo.find_case(tenant_scope(key, "tms"), awb)
    if not conv:
        raise HTTPException(404, "Conversation not found")
    turn = await receive(repo, conv["id"], req.text, client_for(repo, conv))
    url = os.getenv("WHATSAPP_SEND_WEBHOOK_URL", "").strip()
    if url and turn.reply and (turn.state == ConvState.OPTED_OUT or not repo.suppressed(conv, repo.snapshot(conv))):
        try:
            async with httpx.AsyncClient(timeout=5.0) as hc:
                response = await hc.post(url, json={"awb": awb, "text": turn.reply},
                                         headers={"Authorization": f"Bearer {token}"} if token else {})
                response.raise_for_status()
            event(repo, conv, "WHATSAPP_OUTBOUND_ACCEPTED", f"HTTP {response.status_code}")
        except httpx.HTTPError:
            event(repo, conv, "WHATSAPP_OUTBOUND_FAILED", "Channel unavailable")
    return {"state": turn.state.value, "messages": [{"sender": "agent", "text": turn.reply}] if turn.reply else []}
