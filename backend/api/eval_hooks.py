"""Exact assessment contract. Evaluation credentials live only in the process key cache."""
import os

from fastapi import APIRouter, Depends, HTTPException

from backend.api.workflow import BASE_URL, case, client_for, open_case, receive, reconcile, tenant_scope
from backend.contracts import (
    EvalCreateRequest, EvalCreateResponse, EvalMessageItem, EvalMessageRequest, EvalMessageResponse,
)
from backend.db.repository import NDRRepository
from backend.tms.client import TMSClient, TMSClientError, normalize_tms_ndr, validate_awb

router = APIRouter(prefix="/api/eval", tags=["eval-hooks"])


def _ensure_enabled() -> None:
    if os.getenv("ENABLE_EVAL_HOOKS", "false").lower() != "true":
        raise HTTPException(404, "Eval hooks disabled")


def get_repo() -> NDRRepository:
    raise RuntimeError("Repository dependency not configured")


@router.post("/conversations", response_model=EvalCreateResponse)
async def create_eval_conversation(req: EvalCreateRequest, repo: NDRRepository = Depends(get_repo)):
    _ensure_enabled()
    try:
        awb = validate_awb(req.awb)
    except TMSClientError as exc:
        raise HTTPException(400, "Invalid AWB") from exc
    key = req.tms_api_key.strip()
    if not key:
        raise HTTPException(400, "Missing sandbox key")
    tms = TMSClient(base_url=os.getenv("TMS_BASE_URL", BASE_URL), api_key=key)
    try:
        raw = await tms.get_ndr_by_awb(awb)
    except TMSClientError as exc:
        raise HTTPException(502, "TMS lookup failed") from exc
    if not raw or str(raw.get("awb", "")).upper() != awb.upper():
        raise HTTPException(404, "NDR not found")
    scope = tenant_scope(key, "eval")
    if not repo.eval_key(scope):
        await reconcile(repo, scope, tms)
    repo.remember_key(scope, key)
    cid, reply, _ = await open_case(repo, normalize_tms_ndr(raw), "eval", scope)
    if not cid:
        raise HTTPException(409, "Contact opted out")
    return EvalCreateResponse(conversation_id=cid, messages=[EvalMessageItem(text=reply)] if reply else [])


@router.post("/conversations/{conv_id}/messages", response_model=EvalMessageResponse)
async def post_eval_message(conv_id: str, req: EvalMessageRequest, repo: NDRRepository = Depends(get_repo)):
    _ensure_enabled()
    conv, _ = case(repo, conv_id)
    if conv["source"] != "eval":
        raise HTTPException(404, "Conversation not found")
    turn = await receive(repo, conv_id, req.text, client_for(repo, conv, TMSClient))
    return EvalMessageResponse(messages=[EvalMessageItem(text=turn.reply)] if turn.reply else [])
