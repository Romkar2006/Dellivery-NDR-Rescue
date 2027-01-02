"""Adversarial safety, PII masking, and guardrail tests (M3 + M6)."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from backend.agent.date_parser import IST, parse_reattempt_request
from backend.agent.orchestrator import NDROrchestrator
from backend.contracts import BrandConfig, ConvState, ExtractedOutcome, GoldAction, Language, NDREvent, ReasonCode
from backend.safety.pii import mask_pii, unmask_pii
from backend.safety.policy import sanitize_reply


def test_pii_masking_hides_phone_and_address():
    raw = "Call me on +91 9876543210 at Flat 302 Shanti Apartments"
    masked, tmap = mask_pii(raw, phone="9876543210", address="Flat 302 Shanti Apartments")
    assert "9876543210" not in masked
    assert "Flat 302 Shanti Apartments" not in masked
    assert "[PHONE]" in masked
    assert "[ADDRESS]" in masked
    assert unmask_pii(masked, tmap) == raw
    assert "Green Villa" not in mask_pii("Can you drop it at Green Villa?")[0]
    assert "Green Villa" not in mask_pii("Please call before coming to Green Villa")[0]


def test_sunday_date_is_rejected():
    # 2026-12-26 is Saturday; tomorrow (day_offset=1) is Sunday 2026-12-27
    sat = datetime(2026, 12, 26, 10, 0, tzinfo=IST)
    parsed = parse_reattempt_request("deliver tomorrow morning", now_ist=sat)
    assert parsed["sunday_rejected"] is True
    assert parsed["date_str"] is None


def test_post_llm_no_promise_filter():
    bad = "Sure, we will give you 10% off and a full discount approved."
    cleaned = sanitize_reply(bad, Language.EN)
    assert "10% off" not in cleaned
    assert "cannot offer discounts" in cleaned.lower()


@pytest.mark.asyncio
async def test_stop_opt_out_and_confirmation_before_write():
    ndr = NDREvent(
        awb="DLV_SAFE_1",
        brand="boAt",
        reason_code=ReasonCode.CUSTOMER_NOT_REACHABLE,
        customer={"name": "Asha", "phone": "9876543210", "language": Language.EN},
        address={"line1": "12 MG Road", "city": "Bengaluru", "pincode": "560001"},
    )
    orch = NDROrchestrator()

    # STOP must immediately opt out and request TMS write
    res_stop = await orch.handle_turn(ndr, ConvState.CONTACTED, ExtractedOutcome(), [], "STOP")
    assert res_stop.state == ConvState.OPTED_OUT
    assert res_stop.should_write_tms is True

    # Reattempt must ask confirmation first (should_write_tms=False) before writing
    mon = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    res1 = await orch.handle_turn(ndr, ConvState.CONTACTED, ExtractedOutcome(), [], "tomorrow morning", now_ist=mon)
    assert res1.state == ConvState.AWAITING_CONFIRM
    assert res1.should_write_tms is False

    res2 = await orch.handle_turn(ndr, res1.state, res1.extracted, [], "Yes, correct", now_ist=mon)
    assert res2.state == ConvState.RESOLVED
    assert res2.should_write_tms is True
    assert res2.write_payload["slot"] == "morning"


@pytest.mark.asyncio
async def test_edge_cases_emoji_negation_pincode_preserve_and_weekday():
    # 1. Weekday parsing ("Wednesday morning" from Monday -> day_offset 2)
    mon = datetime(2026, 12, 21, 10, 0, tzinfo=IST)
    parsed = parse_reattempt_request("Wednesday morning please", now_ist=mon)
    assert parsed["day_offset"] == 2
    assert parsed["slot"].value == "morning"

    # 2. Negation at AWAITING_CONFIRM resets confirmation without writing TMS
    ndr = NDREvent(
        awb="DLV_EDGE_1",
        brand="Wakefit",
        reason_code=ReasonCode.ADDRESS_ISSUE,
        customer={"name": "Ravi", "phone": "9876543210", "language": Language.EN},
        address={"line1": "Old St", "city": "Bengaluru", "pincode": "560001"},
    )
    orch = NDROrchestrator()
    r1 = await orch.handle_turn(ndr, ConvState.CONTACTED, ExtractedOutcome(), [], "Flat 302, Shanti Apartments, near SBI ATM, pincode 56003")
    assert r1.state == ConvState.COLLECTING
    assert r1.extracted.line1 == "Flat 302, Shanti Apartments"

    # 3. Pincode-only follow-up ("My new pincode is 560038") must NOT overwrite line1!
    r2 = await orch.handle_turn(ndr, r1.state, r1.extracted, [], "My new pincode is 560038")
    assert r2.state == ConvState.AWAITING_CONFIRM
    assert r2.extracted.line1 == "Flat 302, Shanti Apartments"
    assert r2.extracted.pincode == "560038"

    # 4. Saying "No" resets confirmation cleanly
    r3 = await orch.handle_turn(ndr, r2.state, r2.extracted, [], "No")
    assert r3.state == ConvState.COLLECTING
    assert r3.should_write_tms is False

    # 5. Emoji confirmation ("👍") confirms and writes
    r4 = await orch.handle_turn(ndr, ConvState.AWAITING_CONFIRM, r2.extracted, [], "👍")
    assert r4.state == ConvState.RESOLVED
    assert r4.should_write_tms is True


def test_multilingual_confirmation_phrases():
    from backend.safety.policy import is_confirmation

    for phrase in ("हाँ", "हाँ कन्फर्म", "कन्फर्म", "ஆம்", "ஆம் உறுதி", "உறுதி"):
        assert is_confirmation(phrase) is True, f"Expected confirmation for {phrase}"
    for non_confirm in ("हाँ लेकिन नहीं", "ஆம் ஆனால் இல்லை", "रद्द कर दो"):
        assert is_confirmation(non_confirm) is False, f"Unexpected confirmation for {non_confirm}"


@pytest.fixture
def shipment():
    return NDREvent(awb="LOCAL01", reason_code=ReasonCode.CUSTOMER_NOT_REACHABLE,
                    address={"city": "Bengaluru", "pincode": "560001"})


@pytest.mark.asyncio
@pytest.mark.parametrize("state", list(ConvState))
async def test_stop_precedes_every_state(shipment, state):
    result = await NDROrchestrator().handle_turn(shipment, state, None, [], "STOP")
    assert result.state == ConvState.OPTED_OUT
    assert result.should_write_tms == (state != ConvState.OPTED_OUT)
    assert bool(result.reply_text) == (state != ConvState.OPTED_OUT)


@pytest.mark.asyncio
async def test_confirmation_requires_current_valid_proposal(shipment):
    bot = NDROrchestrator()
    now = datetime(2026, 12, 21, 10, tzinfo=IST)
    proposal = await bot.handle_turn(shipment, ConvState.CONTACTED, None, [], "today morning", now_ist=now)
    for text in ("yes, wait", "yes 5 pm", "yes?", "yes, don't", "actually, afternoon"):
        result = await bot.handle_turn(shipment, proposal.state, proposal.extracted, [], text, now_ist=now)
        assert not result.should_write_tms
    assert result.extracted.slot.value == "afternoon"
    assert result.state == ConvState.AWAITING_CONFIRM
    stale = await bot.handle_turn(shipment, proposal.state, proposal.extracted, [], "yes", now_ist=now + timedelta(days=1))
    assert not stale.should_write_tms
    blocked = await bot.handle_turn(
        shipment, proposal.state, proposal.extracted, [], "yes", now_ist=now,
        brand_config=BrandConfig(brand="Test", allowed_actions=[GoldAction.RTO]),
    )
    assert not blocked.should_write_tms
    assert blocked.state == ConvState.HANDED_TO_OPS


@pytest.mark.asyncio
async def test_address_requires_house_and_preserves_draft_after_invalid_pin(shipment):
    bot = NDROrchestrator()
    first = await bot.handle_turn(
        shipment, ConvState.CONTACTED, None, [], "MG Road, near SBI ATM, pincode 560038",
    )
    assert first.state == ConvState.COLLECTING
    assert "house" in first.reply_text
    corrected = await bot.handle_turn(
        shipment, first.state, first.extracted, [], "House no is missing. Full address: B-17, MG Road, near SBI ATM, 56003",
    )
    assert corrected.state == ConvState.COLLECTING
    assert corrected.extracted.pincode is None
    assert corrected.extracted.line1 == "B-17, MG Road"
    proposal = await bot.handle_turn(shipment, corrected.state, corrected.extracted, [], "Sorry, it is 560038")
    assert proposal.state == ConvState.AWAITING_CONFIRM
    assert proposal.extracted.line1 == corrected.extracted.line1


@pytest.mark.asyncio
async def test_model_receives_only_derived_cues_and_cannot_promise_refund(shipment):
    class Recorder:
        has_live_llm = True
        prompts = []

        async def extract_intent(self, system_prompt, user_prompt):
            self.prompts.extend((system_prompt, user_prompt))
            return {}, 0, 0, 0

        async def generate_reply(self, system_prompt, user_prompt, fallback_text):
            self.prompts.extend((system_prompt, user_prompt))
            return "You will receive a full refund", 0, 0, 0

    recorder = Recorder()
    bot = NDROrchestrator(llm_client=recorder)
    history = [{"sender": "customer", "text": "Green Villa 9123456789"}]
    for message in ("I am away from Green Villa", "Can you drop it at Green Villa?"):
        result = await bot.handle_turn(shipment, ConvState.CONTACTED, None, history, message)
        assert "refund" not in result.reply_text
    assert recorder.prompts
    assert all("Green Villa" not in prompt and "9123456789" not in prompt for prompt in recorder.prompts)
    for promise in ("You will receive a full refund", "I will refund you", "Your delivery will be free"):
        assert sanitize_reply(promise, Language.EN) != promise


@pytest.mark.asyncio
async def test_only_one_reminder_then_silent_handoff(shipment):
    bot = NDROrchestrator()
    first = await bot.handle_no_reply_timeout(shipment, ConvState.CONTACTED)
    second = await bot.handle_no_reply_timeout(shipment, first.state)
    assert first.reply_text and first.state == ConvState.REMINDER_SENT
    assert not second.reply_text and second.state == ConvState.HANDED_TO_OPS
    assert not (await bot.handle_no_reply_timeout(shipment, ConvState.OPTED_OUT)).reply_text
