"""Language selection must never approve a shipment change."""

from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from backend.agent.date_parser import IST
from backend.agent.language_fallback import unsupported_script
from backend.agent.orchestrator import NDROrchestrator
from backend.contracts import BrandConfig, ConvState, ExtractedOutcome, GoldAction, Language, NDREvent
from backend.api import eval_hooks
from backend.main import create_app
from backend.tms.client import TMSClient
from backend.tms.writeback import WriteBackService


def shipment():
    return NDREvent(awb="LANG001", brand="Test", reason_code="CUSTOMER_NOT_REACHABLE")


@pytest.mark.parametrize("text", ["Please deliver tomorrow morning", "Kal subah delivery karo", "Reputation"])
def test_romanized_detection_ignores_supported_language_and_partial_words(text):
    assert unsupported_script(text) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("first,second", [
    ("రేపు ఉదయం డెలివరీ చేయండి", "రేపు ఉదయం"),
    ("repu podduna delivery cheyandi", "repu podduna"),
    ("PODDUNNE, please deliver!", "cheyyandi"),
    ("Delivery cheyyandi", "5"),
    ("ನಾಳೆ ಬೆಳಿಗ್ಗೆ", "ನಾಳೆ"),
    ("কাল সকালে", "কাল"),
    ("أريد التوصيل غدا", "غدا"),
    ("明天送货", "明天"),
    ("రేపు morning", "5"),
])
async def test_unsupported_language_goes_to_ops_without_write(first, second):
    bot = NDROrchestrator(pincode_checker=AsyncMock())
    bot.llm.extract_intent = AsyncMock()
    bot.llm.generate_reply = AsyncMock()
    bot.llm.gemini_key = "test"
    bot.llm.provider = "hybrid"
    ndr = shipment()
    menu = await bot.handle_turn(ndr, ConvState.CONTACTED, None, [], first)
    assert menu.state == ConvState.COLLECTING
    assert "Choose a language" in menu.reply_text
    assert "5. " in menu.reply_text
    if first.startswith("రే"):
        assert "భాషను ఎంచుకోండి" in menu.reply_text
    if first.isascii():
        assert "Dayachesi bhashanu enchukondi" in menu.reply_text
    result = await bot.handle_turn(ndr, menu.state, menu.extracted, [], second)
    assert result.state == ConvState.HANDED_TO_OPS
    assert result.handoff_reason == "unsupported_language"
    for turn in (menu, result):
        assert not turn.should_write_tms
        assert turn.write_payload is None
        assert turn.extracted.action is None
    bot.llm.extract_intent.assert_not_called()
    bot.llm.generate_reply.assert_not_called()
    bot.pincode_checker.assert_not_called()


@pytest.mark.asyncio
async def test_menu_invalidates_pending_confirmation_and_respects_brand():
    bot = NDROrchestrator()
    ndr = shipment()
    config = BrandConfig(brand="Test", languages=[Language.HI])
    pending = ExtractedOutcome(action=GoldAction.REATTEMPT, date_str="2026-12-22",
                               slot="morning", needs_confirmation=True)
    menu = await bot.handle_turn(ndr, ConvState.AWAITING_CONFIRM, pending, [], "రేపు", brand_config=config)
    assert "1. English" not in menu.reply_text
    assert "2. हिंदी" in menu.reply_text
    assert menu.extracted.action is None
    restored = ExtractedOutcome.model_validate_json(menu.extracted.model_dump_json())
    chosen = await bot.handle_turn(ndr, menu.state, restored, [], "2", brand_config=config)
    assert chosen.extracted.reply_language == Language.HI
    assert not chosen.should_write_tms
    assert "डिलीवर" in chosen.reply_text
    next_turn = await bot.handle_turn(ndr, chosen.state, chosen.extracted, [], "yes",
                                      now_ist=datetime(2026, 12, 21, 10, tzinfo=IST))
    assert not next_turn.should_write_tms
    blocked = await bot.handle_turn(ndr, menu.state, restored, [], "1", brand_config=config)
    assert blocked.state == ConvState.HANDED_TO_OPS and not blocked.should_write_tms
    stop = await bot.handle_turn(ndr, menu.state, restored, [], "STOP")
    assert stop.state == ConvState.OPTED_OUT and stop.extracted.action == GoldAction.OPT_OUT


@pytest.mark.parametrize("message", ["రేపు ఉదయం", "repu podduna delivery cheyandi"])
def test_ops_handoff_persisted_without_tms_mutation(monkeypatch, message):
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
    monkeypatch.delenv("TMS_API_KEY", raising=False)
    monkeypatch.setattr(TMSClient, "get_ndr_by_awb", AsyncMock(return_value=shipment().model_dump(mode="json")))
    write = AsyncMock()
    request = AsyncMock()
    monkeypatch.setattr(WriteBackService, "execute_write", write)
    monkeypatch.setattr(TMSClient, "_request", request)
    app = create_app(":memory:")
    repo = app.dependency_overrides[eval_hooks.get_repo]()
    with TestClient(app) as client:
        start = client.post("/api/eval/conversations", json={"awb": "LANG001", "tms_api_key": "test"})
        cid = start.json()["conversation_id"]
        path = f"/api/eval/conversations/{cid}/messages"
        menu = client.post(path, json={"text": message})
        assert "Choose a language" in menu.json()["messages"][0]["text"]
        handoff = client.post(path, json={"text": message})
        assert "support team" in handoff.json()["messages"][0]["text"]
        client.post(path, json={"text": "yes"})
        case = repo.get_conversation(cid)
        assert case["state"] == "HANDED_TO_OPS"
        assert case["handoff_reason"] == "unsupported_language"
        events = repo.get_timeline("LANG001", case["scope"])
        assert sum(e["event_type"] == "OPS_HANDOFF" for e in events) == 1
        assert repo.conn.execute("SELECT count(*) FROM idempotency_records").fetchone()[0] == 0
    write.assert_not_called()
    request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("choice,expected_lang", [
    ("english please", Language.EN),
    ("2. हिंदी", Language.HI),
    ("hindi mein", Language.HI),
    ("option 3", Language.HINGLISH),
    ("4", Language.TA),
])
async def test_flexible_language_choice_from_menu(choice, expected_lang):
    bot = NDROrchestrator()
    ndr = shipment()
    menu = await bot.handle_turn(ndr, ConvState.CONTACTED, None, [], "రేపు")
    chosen = await bot.handle_turn(ndr, menu.state, menu.extracted, [], choice)
    assert chosen.state == ConvState.COLLECTING
    assert chosen.extracted.reply_language == expected_lang
    assert not chosen.should_write_tms


@pytest.mark.asyncio
async def test_localized_handoff_for_non_telugu_scripts():
    bot = NDROrchestrator()
    ndr = shipment()
    menu = await bot.handle_turn(ndr, ConvState.CONTACTED, None, [], "ನಾಳೆ ಬೆಳಿಗ್ಗೆ")
    handoff = await bot.handle_turn(ndr, menu.state, menu.extracted, [], "5")
    assert handoff.state == ConvState.HANDED_TO_OPS
    assert "ನಿಮ್ಮ ವಿನಂತಿಯನ್ನು" in handoff.reply_text
    assert "support team" in handoff.reply_text
