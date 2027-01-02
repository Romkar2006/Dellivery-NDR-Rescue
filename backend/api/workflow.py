"""Shared workflow for evaluation, customer chat and the desk."""
from __future__ import annotations

import hashlib
import os
import uuid
from dataclasses import dataclass

from fastapi import HTTPException

from backend.agent.date_parser import extract_address_fields, has_house_number, valid_delivery_dates_ist
from backend.agent.orchestrator import NDROrchestrator, _msg
from backend.contracts import AgentTurnResult, ConvState, ExtractedOutcome, GoldAction, Language, NDREvent
from backend.db.repository import NDRRepository
from backend.safety.pii import mask_pii
from backend.safety.policy import detect_language, is_confirmation, is_stop_opt_out
from backend.tms.client import TMSClient, TMSClientError
from backend.tms.writeback import WriteBackService

BASE_URL = "https://d2fx6o52qv8n2b.cloudfront.net"


def tenant_scope(key: str, source: str) -> str:
    return f"{source}:{hashlib.sha256(key.encode()).hexdigest()}" if key else "local"


def client_for(repo: NDRRepository, conv: dict, factory=TMSClient) -> TMSClient | None:
    if conv["source"] == "eval":
        key = repo.eval_key(conv["scope"])
    elif conv["source"] == "tms":
        key = os.getenv("TMS_API_KEY", "").strip()
    else:
        return None
    if not key or tenant_scope(key, conv["source"]) != conv["scope"]:
        return None
    return factory(base_url=os.getenv("TMS_BASE_URL", BASE_URL), api_key=key)


def case(repo: NDRRepository, conv_id: str) -> tuple[dict, NDREvent]:
    conv = repo.get_conversation(conv_id)
    ndr = repo.snapshot(conv) if conv else None
    if not ndr:
        raise HTTPException(404, "Conversation not found")
    return conv, ndr


async def open_case(repo: NDRRepository, ndr: NDREvent, source: str, scope: str) -> tuple[str, str, bool]:
    event_id = ndr.ndr_id or str(ndr.attempt_number)
    if repo.is_opted_out(ndr.awb, ndr.customer.phone, scope):
        return "", "", False
    existing = repo.find_case(scope, ndr.awb, event_id)
    if existing:
        if existing["state"] != "CONTACTED" or existing["human_takeover"]:
            return existing["id"], "", False
        messages = repo.get_messages(existing["id"])
        return existing["id"], messages[0]["text_masked"] if messages else "", False
    turn = await NDROrchestrator().start_conversation(ndr, brand_config=repo.get_brand_config(ndr.brand))
    if repo.is_opted_out(ndr.awb, ndr.customer.phone, scope):
        return "", "", False
    previous = repo.find_case(scope, ndr.awb)
    if previous and previous["state"] in ("CONTACTED", "REMINDER_SENT", "COLLECTING", "AWAITING_CONFIRM"):
        repo.update_conversation_state(previous["id"], ConvState.HANDED_TO_OPS, handoff_reason="superseded_ndr")
        event(repo, previous, "NDR_SUPERSEDED", "New attempt received")
    if scope == "local":
        repo.upsert_ndr(ndr)
    cid = repo.create_conversation(ndr, turn.state, source=source, scope=scope, event_id=event_id)
    repo.add_shipment_event(ndr.awb, "NDR_FETCHED", f"Reason: {ndr.reason_code.value}, Attempt: {ndr.attempt_number}", scope)
    repo.add_message(cid, "agent", mask_pii(turn.reply_text, phone=ndr.customer.phone, address=ndr.address.line1)[0])
    repo.add_shipment_event(ndr.awb, "CHAT_STARTED", f"Conversation {cid} opened", scope)
    return cid, turn.reply_text, True


def safe_message(text: str, ndr: NDREvent, outcome: ExtractedOutcome | None = None) -> str:
    # Preserve only redacted text in the transcript. The shipment snapshot is the restricted record.
    address = extract_address_fields(text)
    if has_house_number(address.get("line1") or "") or address.get("landmark") or address.get("pincode"):
        return "[ADDRESS]"
    if outcome and outcome.line1 and outcome.line1.lower() in text.lower():
        return "[ADDRESS]"
    if outcome and outcome.landmark and outcome.landmark.lower() in text.lower():
        return "[ADDRESS]"
    return mask_pii(text, phone=ndr.customer.phone, address=ndr.address.line1)[0]


def event(repo: NDRRepository, conv: dict, kind: str, detail: str) -> None:
    repo.add_shipment_event(conv["awb"], kind, detail, conv["scope"])


def language_for(conv: dict, text: str) -> Language:
    return detect_language(text, default=Language(conv["last_language"] or conv["language"]))


def failure_reply(lang: Language) -> str:
    return _msg(
        lang, "We could not confirm the update. Our team will check your delivery.",
        "अपडेट की पुष्टि नहीं हो सकी। हमारी टीम आपकी डिलीवरी की जाँच करेगी।",
        "Update confirm nahi hua. Hamari team aapki delivery check karegi.",
        "மாற்றத்தை உறுதிப்படுத்த முடியவில்லை. எங்கள் குழு உங்கள் விநியோகத்தைச் சரிபார்க்கும்.",
    )


def simulation_reply(lang: Language) -> str:
    return _msg(
        lang, "Simulation only. Your request was recorded locally.",
        "यह केवल अभ्यास है। आपका अनुरोध स्थानीय रूप से दर्ज किया गया है।",
        "Yeh sirf simulation hai. Aapki request locally record hui hai.",
        "இது ஒரு சோதனை மட்டுமே. உங்கள் கோரிக்கை உள்ளூரில் பதிவு செய்யப்பட்டது.",
    )


@dataclass
class Turn:
    state: ConvState
    reply: str = ""
    verified: bool = False
    error: int | None = None


async def commit_action(repo: NDRRepository, conv: dict, ndr: NDREvent, result: AgentTurnResult,
                        tms: TMSClient | None, lang: Language, *, desk: bool = False) -> Turn:
    outcome = result.extracted
    action = outcome.action
    payload = result.write_payload or {}
    count = conv["turn_count"] + int(not desk)
    operation = conv["proposal_id"] if not desk else None
    operation = operation or uuid.uuid4().hex
    service = WriteBackService(tms_client=tms, repo=repo) if tms else None
    if not service and conv["source"] not in ("demo", "seed"):
        repo.update_conversation_state(conv["id"], ConvState.HANDED_TO_OPS, handoff_reason="tms_unavailable")
        reply = failure_reply(lang) if not desk else ""
        if reply:
            repo.add_message(conv["id"], "agent", reply)
        event(repo, conv, "OPS_HANDOFF", "TMS session unavailable")
        return Turn(ConvState.HANDED_TO_OPS, reply, error=502)
    try:
        key = service.idempotency_key_for(ndr.awb, action, payload, scope=conv["scope"],
                                         operation_id=operation) if service else ""
    except TMSClientError:
        return Turn(ConvState(conv["state"]), failure_reply(lang), error=422)
    if repo.suppressed(conv, ndr):
        return Turn(ConvState.OPTED_OUT)

    def can_send() -> bool:
        current = repo.find_case(conv["scope"], ndr.awb)
        if action == GoldAction.REATTEMPT and outcome.date_str not in {d.isoformat() for d in valid_delivery_dates_ist()}:
            return False
        return bool(current and current["id"] == conv["id"] and current["state"] == "WRITING"
                    and action in repo.get_brand_config(ndr.brand).allowed_actions
                    and not repo.suppressed(current, ndr))

    if repo.find_case(conv["scope"], ndr.awb)["id"] != conv["id"]:
        return Turn(ConvState.HANDED_TO_OPS, error=409)
    if not repo.begin_write(conv, outcome, key, operation):
        return Turn(ConvState.HANDED_TO_OPS, error=409)
    event(repo, conv, "ACTION_CONFIRMED", f"{action.value} by {'desk' if desk else 'customer'} · {operation}")
    try:
        if service:
            receipt = await service.execute_write(ndr.awb, action, payload, scope=conv["scope"],
                                                  operation_id=operation, before_send=can_send)
            if receipt.get("status") not in ("written", "deduped"):
                raise TMSClientError("Unconfirmed write")
            status = "verified_via_read" if receipt.get("tms_response", {}).get("status") == "verified_via_read" else receipt["status"]
            reply = result.reply_text
        elif conv["source"] in ("demo", "seed") and not desk:
            status = "simulated"
            reply = simulation_reply(lang)
        else:
            raise TMSClientError("TMS unavailable")
    except TMSClientError as exc:
        code = exc.status_code or 502
        event(repo, conv, "TMS_WRITE_FAILED", f"HTTP {code} · {operation}")
        if not exc.uncertain and 400 <= code < 500 and code != 429:
            with repo.conn:
                repo.conn.execute("UPDATE conversations SET write_key=NULL WHERE id=?", (conv["id"],))
        if repo.suppressed(conv, ndr):
            return Turn(ConvState.OPTED_OUT)
        repo.update_conversation_state(conv["id"], ConvState.HANDED_TO_OPS, collected=outcome,
                                       turn_count=count, handoff_reason="tms_write_failed",
                                       handoff_summary="Review the TMS result before retrying.")
        event(repo, conv, "OPS_HANDOFF", "tms_write_failed")
        reply = "" if desk else failure_reply(lang)
        if reply:
            repo.add_message(conv["id"], "agent", reply)
        return Turn(ConvState.HANDED_TO_OPS, reply, error=422 if code == 422 else 502)
    stored = repo.finish_write(conv, outcome, reply, status, verified=bool(service), turn_count=count)
    return Turn(ConvState.RESOLVED if stored else ConvState.OPTED_OUT, reply if stored else "", bool(service))


async def stop(repo: NDRRepository, conv: dict, ndr: NDREvent, text: str, tms: TMSClient | None) -> Turn:
    # Suppress synchronously, before waiting for a model, a pending write or a human operator.
    if not repo.set_opt_out(ndr.awb, ndr.customer.phone, conv["scope"]):
        return Turn(ConvState.OPTED_OUT)
    repo.update_conversation_state(conv["id"], ConvState.OPTED_OUT, turn_count=conv["turn_count"] + 1,
                                   outcome_action=conv["outcome_action"] if conv["verified_at"] else "opt_out")
    repo.set_human_takeover(conv["id"], False)
    event(repo, conv, "OPT_OUT", "Customer opted out")
    ndr.customer.language = language_for(conv, text)
    result = await NDROrchestrator().handle_turn(
        ndr, ConvState.CONTACTED, ExtractedOutcome(), [], text, brand_config=repo.get_brand_config(ndr.brand)
    )
    reply = result.reply_text
    repo.add_message(conv["id"], "agent", reply)
    if tms:
        await sync_opt_out(repo, conv, tms)
    return Turn(ConvState.OPTED_OUT, reply)


async def sync_opt_out(repo: NDRRepository, conv: dict, tms: TMSClient) -> None:
    try:
        await WriteBackService(tms, repo).execute_write(conv["awb"], GoldAction.OPT_OUT, {},
                                                       scope=conv["scope"], operation_id="opt_out")
        event(repo, conv, "TMS_WRITE_OPT_OUT", "confirmed")
    except TMSClientError:
        event(repo, conv, "TMS_WRITE_FAILED", "Opt-out pending reconciliation")


async def reconcile(repo: NDRRepository, scope: str, tms: TMSClient) -> None:
    """Resolve interrupted operations from their persisted receipts or a full shipment read."""
    service = WriteBackService(tms, repo)
    for conv in repo.pending_opt_outs(scope):
        await sync_opt_out(repo, conv, tms)
    for conv in repo.pending_writes(scope):
        async with repo.lock_for(conv["id"]):
            current = repo.get_conversation(conv["id"])
            if current["verified_at"] or current["write_key"] != conv["write_key"]:
                continue
            try:
                receipt = await service.recover_pending(conv["write_key"])
            except TMSClientError:
                if current["state"] == "WRITING":
                    repo.update_conversation_state(conv["id"], ConvState.HANDED_TO_OPS,
                                                   handoff_reason="pending_verification")
                    event(repo, conv, "OPS_HANDOFF", "Pending verification")
                continue
            outcome = ExtractedOutcome.model_validate_json(current["collected_json"])
            repo.finish_write(current, outcome, "", receipt["tms_response"]["status"],
                              verified=True, turn_count=current["turn_count"])


async def receive(repo: NDRRepository, cid: str, text: str, tms: TMSClient | None,
                  proposal_id: str | None = None) -> Turn:
    conv, ndr = case(repo, cid)
    if repo.suppressed(conv, ndr):
        return Turn(ConvState.OPTED_OUT)
    if is_stop_opt_out(text):
        return await stop(repo, conv, ndr, text, tms)
    async with repo.lock_for(cid):
        conv, ndr = case(repo, cid)
        if repo.suppressed(conv, ndr):
            return Turn(ConvState.OPTED_OUT)
        paused = conv["human_takeover"] or conv["state"] in ("WRITING", "HANDED_TO_OPS")
        if not paused and proposal_id is not None and proposal_id != conv["proposal_id"] and is_confirmation(text):
            raise HTTPException(409, "The delivery proposal changed. Review the latest message.")
        outcome = ExtractedOutcome.model_validate_json(conv["collected_json"])
        repo.add_message(cid, "customer", safe_message(text, ndr, outcome))
        event(repo, conv, "CUSTOMER_MESSAGE", "Inbound message received")
        if repo.find_case(conv["scope"], ndr.awb)["id"] != cid:
            return Turn(ConvState.HANDED_TO_OPS)
        if paused:
            return Turn(ConvState(conv["state"]))
        lang = language_for(conv, text)
        if conv["state"] == "RESOLVED" and not conv["verified_at"]:
            return Turn(ConvState.RESOLVED, simulation_reply(lang))
        config = repo.get_brand_config(ndr.brand)

        async def check_pin(pin: str) -> bool:
            if tms:
                return await WriteBackService(tms, repo).is_pincode_serviceable(pin)
            return conv["source"] in ("demo", "seed") and len(pin) == 6 and pin.isdigit()

        def slot_load(pin: str, day: str, slot: str) -> int:
            return repo.count_slot_bookings(pin, day, slot, conv["scope"])

        bot = NDROrchestrator(pincode_checker=check_pin, slot_load_checker=slot_load,
                               max_slot_capacity=max(1, int(os.getenv("MAX_SLOT_CAPACITY", "30"))))
        count = conv["turn_count"] + 1
        try:
            result = await bot.handle_turn(
                ndr=ndr, state=ConvState(conv["state"]), collected=outcome, history=repo.get_messages(cid),
                user_text=text, turn_count=count, brand_config=config,
            )
        except TMSClientError:
            result = AgentTurnResult(state=ConvState.HANDED_TO_OPS, reply_text=failure_reply(lang),
                                     extracted=outcome, handoff_reason="pincode_check_unavailable")
        current = repo.get_conversation(cid)
        if repo.suppressed(current, ndr):
            return Turn(ConvState.OPTED_OUT)
        if current["human_takeover"] or current["state"] != conv["state"]:
            return Turn(ConvState(current["state"]))
        if result.should_write_tms:
            if result.extracted.action in repo.get_brand_config(ndr.brand).allowed_actions:
                return await commit_action(repo, conv, ndr, result, tms, lang)
            result = AgentTurnResult(state=ConvState.HANDED_TO_OPS, reply_text=failure_reply(lang),
                                     extracted=outcome, handoff_reason="action_not_allowed_for_brand")
        if result.extracted and result.extracted.reply_language:
            lang = result.extracted.reply_language
        proposal_id = uuid.uuid4().hex if result.state == ConvState.AWAITING_CONFIRM else None
        detected_language = result.extracted.language_menu if result.extracted else None
        if result.handoff_reason == "unsupported_language":
            detected_language = outcome.language_menu
        with repo.conn:
            repo.conn.execute(
                "UPDATE conversations SET proposal_id=?, last_language=?, detected_language=? WHERE id=?",
                (proposal_id, lang.value, detected_language, cid),
            )
        if proposal_id:
            event(repo, conv, "ACTION_PROPOSED", f"{result.extracted.action.value} · {proposal_id}")
        if result.handoff_reason:
            event(repo, conv, "OPS_HANDOFF", result.handoff_reason)
        if result.cost_inr or result.prompt_tokens:
            repo.record_llm_cost(cid, result.prompt_tokens, result.completion_tokens, result.cost_inr)
        if result.extracted and result.extracted.csat_feedback:
            result.extracted.csat_feedback = safe_message(result.extracted.csat_feedback, ndr, outcome)
        repo.update_conversation_state(cid, result.state, collected=result.extracted, turn_count=count,
                                       outcome_action=result.extracted.action.value if result.extracted and result.extracted.action else None,
                                       handoff_reason=result.handoff_reason, handoff_summary=result.handoff_summary)
        if result.reply_text:
            stored = safe_message(result.reply_text, ndr, result.extracted)
            if result.state == ConvState.AWAITING_CONFIRM and result.extracted.action == GoldAction.ADDRESS_UPDATE:
                stored = _msg(lang, "Please confirm the address shown above.",
                              "ऊपर दिखाए गए पते की पुष्टि करें।", "Upar diya gaya address confirm karein.",
                              "மேலே காட்டப்பட்டுள்ள முகவரியை உறுதிப்படுத்தவும்.")
            repo.add_message(cid, "agent", stored)
        return Turn(result.state, result.reply_text)
