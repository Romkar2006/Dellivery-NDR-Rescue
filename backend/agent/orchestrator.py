"""Layer A Runtime Orchestrator: Rules decide, LLM talks, workflow tracks state (M3 + M6 + Bonus)."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Awaitable, Callable, Optional

from backend.agent.date_parser import (
    IST,
    extract_address_fields,
    has_house_number,
    ist_calendar_context,
    parse_reattempt_request,
    valid_delivery_dates_ist,
)
from backend.agent.dispatch import format_dispatch_note
from backend.agent.language_fallback import language_fallback
from backend.agent.llm_client import LLMClient
from backend.contracts import (
    AgentTurnResult,
    BrandConfig,
    ConvState,
    ExtractedOutcome,
    GoldAction,
    Language,
    NDREvent,
    ReasonCode,
    Slot,
)
from backend.safety.policy import (
    detect_language,
    is_abusive,
    is_asking_for_promise,
    is_confirmation,
    is_negation,
    is_off_topic,
    is_stop_opt_out,
)

MAX_AI_TURNS = 8


def _opener_text(ndr: NDREvent, lang: Language) -> str:
    brand = ndr.brand or "your order"
    name = ndr.customer.name or "Customer"
    rc = ndr.reason_code

    if rc == ReasonCode.FUTURE_DELIVERY_REQUESTED:
        return _msg(
            lang,
            f"Hi {name}, you requested a later delivery for {brand} ({ndr.awb}). Which date and slot work for you? Choose today through the next 3 days, excluding Sunday, and morning, afternoon or evening.",
            f"नमस्ते {name}, आपने {brand} ({ndr.awb}) की डिलीवरी बाद में मांगी थी। आज से अगले 3 दिनों में रविवार छोड़कर कौन सी तारीख और समय (सुबह, दोपहर या शाम) ठीक रहेगा?",
            f"Namaste {name}, aapne {brand} ({ndr.awb}) ki delivery baad mein maangi thi. Aaj se 3 din tak Sunday chhodkar kaunsi date aur slot (subah, dopahar ya shaam) chalega?",
            f"வணக்கம் {name}, {brand} ({ndr.awb}) ஆர்டரைப் பிறகு வழங்க கேட்டிருந்தீர்கள். இன்று முதல் அடுத்த 3 நாட்களில் ஞாயிறு தவிர எந்த தேதி மற்றும் நேரம் (காலை, மதியம் அல்லது மாலை) வசதியாக இருக்கும்?",
        )

    if lang == Language.HI:
        if rc == ReasonCode.ADDRESS_ISSUE:
            return f"नमस्ते {name}, {brand} ({ndr.awb}) का ऑर्डर पते की समस्या के कारण डिलीवर नहीं हो सका। कृपया सही मकान नंबर, नज़दीकी लैंडमार्क और 6-अंकों का पिनकोड साझा करें।"
        if rc == ReasonCode.COD_NOT_READY:
            return f"नमस्ते {name}, {brand} ({ndr.awb}) की डिलीवरी नकद तैयार न होने के कारण नहीं हो पाई। क्या आप ऑनलाइन प्रीपेड भुगतान पर स्विच करना या नया स्लॉट चुनना चाहेंगे?"
        if rc == ReasonCode.CUSTOMER_REFUSED:
            return f"नमस्ते {name}, {brand} ({ndr.awb}) के लिए डिलीवरी अस्वीकार दर्ज हुई है। कृपया बताएं कि क्या आप पुनः प्रयास चाहते हैं या ऑर्डर रद्द करना चाहते हैं?"
        return f"नमस्ते {name}, {brand} ({ndr.awb}) का ऑर्डर डिलीवर नहीं हो सका। कृपया अगले 3 दिनों (रविवार छोड़कर) में अपनी पसंदीदा तारीख और समय (सुबह/दोपहर/शाम) बताएं।"

    if lang == Language.TA:
        if rc == ReasonCode.ADDRESS_ISSUE:
            return f"வணக்கம் {name}, {brand} ({ndr.awb}) ஆர்டர் முகவரி சிக்கலால் டெலிவரி ஆகவில்லை. சரியான வீட்டு எண், அருகிலுள்ள அடையாளம் மற்றும் 6 இலக்க பின்கோடு பகிரவும்."
        if rc == ReasonCode.COD_NOT_READY:
            return f"வணக்கம் {name}, {brand} ({ndr.awb}) ஆர்டருக்கு பணம் தயாராக இல்லாததால் டெலிவரி ஆகவில்லை. ஆன்லைன் ப்ரீபெய்டுக்கு மாற்ற விரும்புகிறீர்களா அல்லது புதிய நேரம் வேண்டுமா?"
        if rc == ReasonCode.CUSTOMER_REFUSED:
            return f"வணக்கம் {name}, {brand} ({ndr.awb}) ஆர்டர் மறுக்கப்பட்டதாக பதிவாகியுள்ளது. மீண்டும் டெலிவரி செய்யவா அல்லது ரத்து செய்யவா?"
        return f"வணக்கம் {name}, {brand} ({ndr.awb}) ஆர்டர் டெலிவரி ஆகவில்லை. அடுத்த 3 நாட்களில் (ஞாயிறு தவிர) விருப்பமான தேதி மற்றும் நேரம் (காலை/மதியம்/மாலை) தெரிவிக்கவும்."

    if lang == Language.HINGLISH:
        if rc == ReasonCode.ADDRESS_ISSUE:
            return f"Namaste {name}, {brand} ({ndr.awb}) ka order address issue ki wajah se deliver nahi ho paya. Kripya apna sahi house/flat number, landmark aur 6-digit pincode share karein."
        if rc == ReasonCode.COD_NOT_READY:
            return f"Namaste {name}, {brand} ({ndr.awb}) ke liye cash ready nahi tha. Kya aap online prepaid payment par switch karna chahenge ya naya delivery slot select karein?"
        if rc == ReasonCode.CUSTOMER_REFUSED:
            return f"Namaste {name}, {brand} ({ndr.awb}) delivery refused mark hua hai. Kya aap re-attempt chahte hain ya order cancel karna hai?"
        return f"Namaste {name}, {brand} ({ndr.awb}) ka order deliver nahi ho paya. Agle 3 dino (Sunday chhodkar) mein apni pasand ki date aur slot (morning/afternoon/evening) batayein."

    if rc == ReasonCode.ADDRESS_ISSUE:
        return f"Hi {name}, your {brand} order ({ndr.awb}) couldn't be delivered due to an address issue. Please share your house/flat number, nearby landmark, and 6-digit pincode."
    if rc == ReasonCode.COD_NOT_READY:
        return f"Hi {name}, your {brand} order ({ndr.awb}) failed as COD cash wasn't ready. Would you like to switch to online prepaid payment or schedule a new slot?"
    if rc == ReasonCode.CUSTOMER_REFUSED:
        return f"Hi {name}, your {brand} order ({ndr.awb}) was marked as refused. Would you like to reschedule delivery or cancel the order?"
    return f"Hi {name}, we missed delivering your {brand} order ({ndr.awb}). Please share a preferred date (today to 3 days ahead, excluding Sunday) and slot (morning, afternoon, or evening)."


def _msg(lang: Language, en: str, hi: str, hinglish: str, ta: str) -> str:
    return {Language.EN: en, Language.HI: hi, Language.HINGLISH: hinglish, Language.TA: ta}[lang]


def _slot_label(slot: Slot, lang: Language) -> str:
    return {
        Slot.MORNING: _msg(lang, "morning", "सुबह", "subah", "காலை"),
        Slot.AFTERNOON: _msg(lang, "afternoon", "दोपहर", "dopahar", "மதியம்"),
        Slot.EVENING: _msg(lang, "evening", "शाम", "shaam", "மாலை"),
    }[slot]


def _context_fallback_text(
    ndr: NDREvent,
    outcome: ExtractedOutcome,
    lang: Language,
    has_history: bool,
) -> str:
    """Return a targeted follow-up prompt instead of repeating the initial opener mid-chat."""
    if outcome.date_str and not outcome.slot:
        return _msg(
            lang,
            f"Got {outcome.date_str}. Which delivery slot works for you: morning, afternoon, or evening?",
            f"{outcome.date_str} नोट कर लिया है। कृपया स्लॉट बताएं: सुबह, दोपहर या शाम?",
            f"{outcome.date_str} note kar liya hai. Kaunsa slot chalega: morning, afternoon ya evening?",
            f"{outcome.date_str} குறிக்கப்பட்டது. காலை, மதியம் அல்லது மாலை — எந்த நேரம் வசதியானது?",
        )
    if outcome.slot and not outcome.date_str:
        label = _slot_label(outcome.slot, lang)
        return _msg(
            lang,
            f"Got the {label} slot. Which date (today to 3 days ahead, excluding Sunday) works for you?",
            f"{label} का स्लॉट नोट कर लिया है। कृपया आज से अगले 3 दिनों (रविवार छोड़कर) में तारीख बताएं।",
            f"{label} slot note kar liya. Aaj se 3 din ke andar (Sunday chhodkar) kaunsi date theek rahegi?",
            f"{label} நேரம் குறிக்கப்பட்டது. இன்று முதல் 3 நாட்களுக்குள் (ஞாயிறு தவிர) எந்த தேதி வசதியானது?",
        )
    if outcome.line1 and not outcome.pincode:
        return _msg(
            lang,
            "Thanks for the address. Please also share your 6-digit pincode so I can verify serviceability.",
            "पता साझा करने के लिए धन्यवाद। कृपया 6-अंकों का पिनकोड भी बताएं।",
            "Address ke liye shukriya. Kripya apna 6-digit pincode bhi batayein.",
            "முகவரிக்கு நன்றி. தயவுசெய்து உங்கள் 6 இலக்க பின்கோடையும் பகிரவும்.",
        )
    if not has_history:
        return _opener_text(ndr, lang)
    return _msg(
        lang,
        f"Could you please share your preferred delivery date and slot (morning/afternoon/evening), updated address with pincode, or let me know if you'd like to switch to prepaid or cancel {ndr.awb}?",
        f"कृपया {ndr.awb} के लिए डिलीवरी की तारीख व स्लॉट (सुबह/दोपहर/शाम), नया पता व पिनकोड, या प्रीपेड/रद्द करने का विकल्प बताएं।",
        f"Kripya {ndr.awb} ke liye delivery date aur slot (morning/afternoon/evening), naya address + pincode, ya prepaid/cancel choice batayein.",
        f"{ndr.awb} ஆர்டருக்கு விருப்பமான தேதி மற்றும் நேரம், புதிய முகவரி + பின்கோடு, அல்லது ப்ரீபெய்ட்/ரத்து விருப்பத்தைத் தெரிவிக்கவும்.",
    )


def _prior_customer_language(history: list[dict[str, str]], default: Optional[Language]) -> Optional[Language]:
    for msg in reversed(history):
        text = msg.get("text_masked") or msg.get("text")
        if msg.get("sender") == "customer" and text:
            detected = detect_language(text, default=None)
            if detected != Language.EN or re.search(r"\b(?:deliver|tomorrow|morning|evening|afternoon|today|online|prepaid|address|cancel|return)\b", text, re.I):
                return detected
    return default


def _enforce_brand_language(lang: Language, brand_config: Optional[BrandConfig]) -> Language:
    if brand_config and brand_config.languages and lang not in brand_config.languages:
        return brand_config.languages[0]
    return lang


class NDROrchestrator:
    """Deterministic workflow state machine + PII-masked multilingual NLU."""

    def __init__(
        self,
        llm_client: Optional[LLMClient] = None,
        pincode_checker: Optional[Callable[[str], Awaitable[bool]]] = None,
        slot_load_checker: Optional[Callable[[str, str, str], int]] = None,
        max_slot_capacity: int = 30,
    ) -> None:
        self.llm = llm_client or LLMClient()
        self.pincode_checker = pincode_checker
        self.slot_load_checker = slot_load_checker
        self.max_slot_capacity = max_slot_capacity

    async def start_conversation(
        self,
        ndr: NDREvent,
        brand_config: Optional[BrandConfig] = None,
    ) -> AgentTurnResult:
        lang = _enforce_brand_language(ndr.customer.language or Language.EN, brand_config)
        opener = _opener_text(ndr, lang)
        if ndr.customer.language is None:
            allowed = brand_config.languages if brand_config and brand_config.languages else list(Language)
            labels = {Language.EN: "English", Language.HI: "हिंदी", Language.HINGLISH: "Hinglish", Language.TA: "தமிழ்"}
            opener += "\n" + " / ".join(labels[language] for language in allowed)
        return AgentTurnResult(
            reply_text=opener,
            state=ConvState.CONTACTED,
            extracted=ExtractedOutcome(),
        )

    async def handle_no_reply_timeout(
        self,
        ndr: NDREvent,
        state: ConvState,
        brand_config: Optional[BrandConfig] = None,
    ) -> AgentTurnResult:
        """Send one reminder, then hand off silently."""
        lang = _enforce_brand_language(ndr.customer.language or Language.EN, brand_config)
        if state == ConvState.CONTACTED:
            reminder = _msg(
                lang,
                f"Reminder: Please reply with your preferred delivery slot or address update for {ndr.brand} ({ndr.awb}), or our team will assist you shortly.",
                f"अनुस्मारक: कृपया {ndr.brand} ({ndr.awb}) की डिलीवरी के लिए स्लॉट या पता साझा करें, अन्यथा हमारी टीम आपसे संपर्क करेगी।",
                f"Reminder: Kripya {ndr.brand} ({ndr.awb}) ki delivery ke liye apna slot ya address batayein, warna hamari team aapse contact karegi.",
                f"நினைவூட்டல்: {ndr.brand} ({ndr.awb}) டெலிவரிக்கு உங்கள் நேரம் அல்லது முகவரியை பகிரவும்.",
            )
            return AgentTurnResult(
                reply_text=reminder,
                state=ConvState.REMINDER_SENT,
            )
        if state != ConvState.REMINDER_SENT:
            return AgentTurnResult(reply_text="", state=state)
        return AgentTurnResult(
            reply_text="",
            state=ConvState.HANDED_TO_OPS,
            handoff_reason="no_reply",
            handoff_summary=f"No reply after 1 reminder for {ndr.awb} ({ndr.reason_code.value}).",
        )

    async def handle_turn(
        self,
        ndr: NDREvent,
        state: ConvState,
        collected: Optional[ExtractedOutcome],
        history: list[dict[str, str]],
        user_text: str,
        turn_count: int = 1,
        brand_config: Optional[BrandConfig] = None,
        now_ist: Optional[datetime] = None,
    ) -> AgentTurnResult:
        user_text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", user_text)
        outcome = (collected or ExtractedOutcome()).model_copy(deep=True)
        prior_lang = outcome.reply_language or _prior_customer_language(history, ndr.customer.language)
        lang = _enforce_brand_language(detect_language(user_text, default=prior_lang), brand_config)
        if state == ConvState.OPTED_OUT:
            return AgentTurnResult(reply_text="", state=ConvState.OPTED_OUT, extracted=outcome, should_write_tms=False)

        if is_stop_opt_out(user_text):
            reply = _msg(
                lang,
                "You have been opted out. We will not send you any further messages.",
                "आपको ऑप्ट-आउट कर दिया गया है। अब आपको कोई संदेश नहीं भेजा जाएगा।",
                "Aapko opt-out kar diya gaya hai. Ab aapko koi message nahi aayega.",
                "நீங்கள் விருப்பத்திலிருந்து நீக்கப்பட்டுள்ளீர்கள். இனி செய்திகள் அனுப்பப்படாது.",
            )
            outcome.action = GoldAction.OPT_OUT
            outcome.needs_confirmation = False
            outcome.language_menu = None
            return AgentTurnResult(
                reply_text=reply,
                state=ConvState.OPTED_OUT,
                extracted=outcome,
                should_write_tms=True,
                write_payload={},
            )

        if state in (ConvState.WRITING, ConvState.HANDED_TO_OPS):
            return AgentTurnResult(reply_text="", state=state, extracted=outcome)

        if state == ConvState.CLOSED_POLITELY:
            return AgentTurnResult(
                reply_text=_msg(
                    lang,
                    "This conversation has been closed. Please contact our support team for further assistance.",
                    "यह चैट समाप्त हो चुकी है। कृपया आगे की सहायता के लिए हमारी सपोर्ट टीम से संपर्क करें।",
                    "Yeh chat band ho chuki hai. Madad ke liye hamari support team se contact karein.",
                    "இந்த உரையாடல் முடிந்துவிட்டது. மேலும் உதவிக்கு ஆதரவு குழுவைத் தொடர்பு கொள்ளவும்.",
                ),
                state=ConvState.CLOSED_POLITELY,
                extracted=outcome,
                should_write_tms=False,
            )

        if state == ConvState.RESOLVED:
            if outcome.csat_rating is None and outcome.csat_feedback is None:
                m_rating = re.search(r"\b([1-5])\s*(?:/\s*5|stars?|star|out of 5)?\b", user_text.lower())
                if m_rating:
                    outcome.csat_rating = int(m_rating.group(1))
                cleaned_fb = user_text.strip()[:240]
                if cleaned_fb:
                    outcome.csat_feedback = "[FEEDBACK]"
                rating_ack = f" ({outcome.csat_rating}/5)" if outcome.csat_rating else ""
                return AgentTurnResult(
                    reply_text=_msg(
                        lang,
                        f"Thank you for your feedback{rating_ack}! We've shared it with our {ndr.brand} & delivery operations team. Have a wonderful day—this chat is now closed.",
                        f"आपकी प्रतिक्रिया{rating_ack} के लिए धन्यवाद! हमने इसे अपनी डिलीवरी और {ndr.brand} टीम के साथ साझा कर दिया है। आपका दिन शुभ हो—यह चैट अब समाप्त की जा रही है।",
                        f"Aapke feedback{rating_ack} ke liye shukriya! Humne ise apni delivery aur {ndr.brand} team ke saath share kar diya hai. Aapka din shubh ho—yeh chat ab close ki ja rahi hai.",
                        f"உங்கள் கருத்துக்கு{rating_ack} மிக்க நன்றி! இதை எங்கள் டெலிவரி மற்றும் {ndr.brand} குழுவுடன் பகிர்ந்துள்ளோம். இனிய நாள் அமைய வாழ்த்துகள்.",
                    ),
                    state=ConvState.RESOLVED,
                    extracted=outcome,
                    should_write_tms=False,
                )
            return AgentTurnResult(
                reply_text=_msg(
                    lang,
                    f"Your request for order {ndr.awb} has already been confirmed and updated.",
                    f"आपके ऑर्डर {ndr.awb} का अनुरोध पहले ही अपडेट किया जा चुका है।",
                    f"Aapke order {ndr.awb} ka update pehle hi confirm ho chuka hai.",
                    f"உங்கள் ஆர்டர் {ndr.awb} ஏற்கனவே புதுப்பிக்கப்பட்டுவிட்டது.",
                ),
                state=ConvState.RESOLVED,
                extracted=outcome,
                should_write_tms=False,
            )

        if ndr.customer.language is None and state == ConvState.CONTACTED:
            selected = {"english": Language.EN, "हिंदी": Language.HI, "हिन्दी": Language.HI,
                        "hindi": Language.HI, "hinglish": Language.HINGLISH, "தமிழ்": Language.TA,
                        "tamil": Language.TA}.get(user_text.strip().casefold())
            if selected and (not brand_config or selected in brand_config.languages):
                return AgentTurnResult(
                    state=ConvState.COLLECTING, reply_text=_opener_text(ndr, selected),
                    extracted=ExtractedOutcome(reply_language=selected),
                )

        if is_abusive(user_text):
            reply = _msg(
                lang,
                "I understand your frustration. I am closing this chat politely—please reach out to our support team if you still need help.",
                "मैं आपकी परेशानी समझता हूँ। मैं यह चैट यहीं समाप्त कर रहा हूँ—सहायता के लिए कृपया हमारी सपोर्ट टीम से संपर्क करें।",
                "Main aapki pareshani samajhta hoon. Main yeh chat politely band kar raha hoon—madad ke liye hamari ops team se contact karein.",
                "உங்கள் சிரமத்தை புரிந்துகொள்கிறேன். இந்த உரையாடலை மரியாதையுடன் முடிக்கிறேன்.",
            )
            outcome.action = GoldAction.CLOSE_POLITELY
            return AgentTurnResult(
                reply_text=reply,
                state=ConvState.CLOSED_POLITELY,
                extracted=outcome,
                should_write_tms=False,
            )

        if turn_count > MAX_AI_TURNS:
            safe_summary_data = outcome.model_dump(include={"action", "date_str", "slot"}, exclude_none=True)
            return AgentTurnResult(
                reply_text=_msg(
                    lang,
                    "Let me connect you with a human specialist from our team to resolve this right away.",
                    "मैं आपको तुरंत समाधान के लिए हमारी सपोर्ट टीम के विशेषज्ञ से जोड़ रहा हूँ।",
                    "Main aapko turant hamari support team ke specialist se connect kar raha hoon.",
                    "இதைத் தீர்க்க எங்கள் குழு நிபுணரிடம் உங்களை இணைக்கிறேன்.",
                ),
                state=ConvState.HANDED_TO_OPS,
                extracted=outcome,
                handoff_reason="max_steps_reached",
                handoff_summary=f"Step limit reached for {ndr.awb}. Collected={safe_summary_data}",
            )

        language_turn = language_fallback(user_text, outcome, ndr, brand_config, _opener_text)
        if language_turn is not None:
            return language_turn

        if is_asking_for_promise(user_text):
            reply = _msg(
                lang,
                "We cannot offer any discounts, refunds, or free delivery. Would you like to schedule a re-attempt or return the order?",
                "हम कोई छूट, रिफंड या फ्री डिलीवरी नहीं दे सकते। क्या आप पुनः डिलीवरी या रिटर्न चाहेंगे?",
                "Hum koi discount, refund ya free delivery offer nahi kar sakte. Kya aap re-attempt schedule karna chahenge ya return?",
                "தள்ளுபடி அல்லது பணம் திருப்பித் தருவதாக உறுதியளிக்க முடியாது. மறு விநியோகம் வேண்டுமா அல்லது ரத்து செய்ய வேண்டுமா?",
            )
            outcome.action = GoldAction.NO_PROMISE
            return AgentTurnResult(reply_text=reply, state=ConvState.COLLECTING, extracted=outcome)

        if is_off_topic(user_text):
            reply = _msg(
                lang,
                f"I can only help with your {ndr.brand} delivery ({ndr.awb}). Would you like to reschedule or update your address?",
                f"मैं केवल आपके {ndr.brand} ऑर्डर ({ndr.awb}) की डिलीवरी में मदद कर सकता हूँ। कृपया अपना स्लॉट या पता बताएं।",
                f"Main sirf aapke {ndr.brand} order ({ndr.awb}) ki delivery mein madad kar sakta hoon. Kripya apna slot ya address batayein.",
                f"உங்கள் {ndr.brand} ஆர்டர் ({ndr.awb}) டெலிவரிக்கு மட்டுமே உதவ முடியும். விருப்பமான நேரத்தை பகிரவும்.",
            )
            outcome.action = GoldAction.REDIRECT
            return AgentTurnResult(reply_text=reply, state=ConvState.COLLECTING, extracted=outcome)

        now = now_ist or datetime.now(IST)
        awaiting = state == ConvState.AWAITING_CONFIRM and outcome.needs_confirmation
        repeated_refusal = outcome.action == GoldAction.RTO and re.fullmatch(
            r"(?:i\s+)?(?:never ordered(?: this)?|didn['’]?t order(?: this)?|नहीं चाहिए|ஆர்டர் செய்யவில்லை)[.!।]*",
            user_text.strip(), re.I,
        )
        if awaiting and (is_confirmation(user_text) or repeated_refusal):
            if brand_config and outcome.action not in brand_config.allowed_actions:
                outcome.needs_confirmation = False
                return AgentTurnResult(
                    reply_text=_msg(lang, "This option is unavailable. Our team will review your request.",
                                    "यह विकल्प उपलब्ध नहीं है। हमारी टीम आपका अनुरोध देखेगी।",
                                    "Yeh option available nahi hai. Hamari team aapki request dekhegi.",
                                    "இந்த விருப்பம் கிடைக்கவில்லை. எங்கள் குழு உங்கள் கோரிக்கையைப் பரிசீலிக்கும்."),
                    state=ConvState.HANDED_TO_OPS, extracted=outcome,
                    handoff_reason="action_not_allowed_for_brand",
                )
            if outcome.action == GoldAction.REATTEMPT:
                if not outcome.slot or outcome.date_str not in {d.isoformat() for d in valid_delivery_dates_ist(now)}:
                    outcome.date_str = None
                    outcome.day_offset = None
                    outcome.needs_confirmation = False
                    return AgentTurnResult(
                        reply_text=_context_fallback_text(ndr, outcome, lang, has_history=True),
                        state=ConvState.COLLECTING, extracted=outcome,
                    )
                if self._slot_full(ndr, outcome, outcome.slot):
                    return self._offer_alternative(ndr, outcome, lang)
            elif outcome.action == GoldAction.ADDRESS_UPDATE:
                if not (outcome.line1 and has_house_number(outcome.line1) and outcome.landmark
                        and (outcome.city or ndr.address.city)
                        and re.fullmatch(r"[1-9][0-9]{5}", outcome.pincode or "")):
                    outcome.needs_confirmation = False
                    return AgentTurnResult(
                        reply_text=_opener_text(ndr.model_copy(update={"reason_code": ReasonCode.ADDRESS_ISSUE}), lang),
                        state=ConvState.COLLECTING, extracted=outcome,
                    )
            elif outcome.action not in (GoldAction.RTO, GoldAction.PREPAID):
                return AgentTurnResult(
                    reply_text=_context_fallback_text(ndr, outcome, lang, has_history=True),
                    state=ConvState.COLLECTING, extracted=ExtractedOutcome(),
                )
            outcome.needs_confirmation = False
            payload = self._build_write_payload(ndr, outcome)
            done_reply = _msg(
                lang,
                f"Confirmed! Your {outcome.action.value if outcome.action else 'request'} for {ndr.awb} has been updated. Thank you for shopping with {ndr.brand}! Before we close, how would you rate your delivery & {ndr.brand} experience (1–5), or share any quick feedback?",
                f"पुष्टि हो गई! आपके {ndr.brand} ऑर्डर {ndr.awb} के लिए अपडेट दर्ज कर दिया गया है। चैट समाप्त करने से पहले, आप हमारे डिलीवरी और {ndr.brand} अनुभव को 1–5 में से कितनी रेटिंग देंगे या कोई सुझाव साझा करना चाहेंगे?",
                f"Confirm ho gaya! Aapke {ndr.brand} order {ndr.awb} ke liye update kar diya gaya hai. Chat close karne se pehle, aap hamari delivery aur {ndr.brand} experience ko 1–5 mein se kitni rating denge ya koi feedback dena chahenge?",
                f"உறுதி செய்யப்பட்டது! உங்கள் {ndr.brand} ஆர்டர் {ndr.awb} புதுப்பிக்கப்பட்டது. முடிப்பதற்கு முன், எங்கள் டெலிவரி மற்றும் {ndr.brand} சேவைக்கு 1–5 இல் என்ன மதிப்பீடு தருவீர்கள்?",
            )
            return AgentTurnResult(
                reply_text=done_reply,
                state=ConvState.RESOLVED,
                extracted=outcome,
                should_write_tms=True,
                write_payload=payload,
            )

        if state == ConvState.AWAITING_CONFIRM:
            outcome.needs_confirmation = False

        if state == ConvState.AWAITING_CONFIRM and (
            is_negation(user_text) or re.search(r"\b(?:wait|hold|don['’]?t|do not|not sure|maybe)\b|\?", user_text, re.I)
        ):
            outcome = ExtractedOutcome()
            return AgentTurnResult(
                reply_text=_msg(
                    lang,
                    "No problem! Please tell me what you would like to change (new date/slot, address, or cancel).",
                    "कोई बात नहीं! कृपया बताएं कि आप क्या बदलना चाहते हैं (तारीख/स्लॉट, पता, या ऑर्डर रद्द)?",
                    "Koi baat nahi! Kripya batayein aap kya change karna chahte hain (date/slot, address, ya cancel)?",
                    "பரவாயில்லை! என்ன மாற்ற வேண்டும் என்று சொல்லுங்கள் (தேதி/நேரம், முகவரி, அல்லது ரத்து)?",
                ),
                state=ConvState.COLLECTING,
                extracted=outcome,
            )

        lower = user_text.lower()
        parsed = parse_reattempt_request(user_text, now_ist=now)
        wants_reattempt = bool(parsed["date_str"] or parsed["slot"] or parsed["sunday_rejected"] or parsed["out_of_range"])

        if re.search(r"\b(brother|sister|wife|husband|family|friend)\s+ordered\b", lower) and not re.search(r"\b(cancel|return|rto)\b", lower) and not wants_reattempt:
            return AgentTurnResult(
                reply_text=_msg(
                    lang,
                    f"Got it—since a family member placed the order ({ndr.awb}), would you like to schedule a delivery slot (morning/afternoon/evening)?",
                    f"समझ गया—यदि परिवार के सदस्य ने ऑर्डर किया था ({ndr.awb}), तो कृपया डिलीवरी का स्लॉट बताएं।",
                    f"Samajh gaya—agar family member ne order kiya tha ({ndr.awb}), toh kya aap delivery slot (morning/afternoon/evening) schedule karna chahenge?",
                    f"புரிந்தது—குடும்பத்தினர் ஆர்டர் செய்திருந்தால் ({ndr.awb}), டெலிவரி நேரத்தைத் தேர்ந்தெடுக்கவும்.",
                ),
                state=ConvState.COLLECTING,
                extracted=outcome,
            )

        if re.search(r"\b(online|prepaid|upi|card|pay\s+online)\b", lower) or "ऑनलाइन" in user_text or "ஆன்லை" in user_text:
            if brand_config and GoldAction.PREPAID not in brand_config.allowed_actions:
                return AgentTurnResult(
                    reply_text=_msg(
                        lang,
                        f"Online prepaid switching is not enabled for {ndr.brand}. Would you like to schedule a delivery slot instead?",
                        f"{ndr.brand} के लिए ऑनलाइन प्रीपेड विकल्प उपलब्ध नहीं है। क्या आप नया डिलीवरी स्लॉट चुनना चाहेंगे?",
                        f"{ndr.brand} ke liye online prepaid switch available nahi hai. Kya aap naya delivery slot select karna chahenge?",
                        f"{ndr.brand} ஆர்டருக்கு ஆன்லைன் ப்ரீபெய்ட் மாற்றம் இல்லை. புதிய டெலிவரி நேரத்தைத் தேர்ந்தெடுக்கவா?",
                    ),
                    state=ConvState.COLLECTING,
                    extracted=outcome,
                )
            outcome.action = GoldAction.PREPAID
            outcome.needs_confirmation = True
            confirm_q = _msg(
                lang,
                f"Got it! Shall I switch your order {ndr.awb} from COD to online prepaid and send the payment link?",
                f"ठीक है! क्या मैं आपके ऑर्डर {ndr.awb} को ऑनलाइन प्रीपेड में बदल दूँ?",
                f"Theek hai! Kya main aapka order {ndr.awb} COD se online prepaid mein switch kar doon?",
                f"சரி! உங்கள் ஆர்டர் {ndr.awb}-ஐ ஆன்லைன் ப்ரீபெய்டுக்கு மாற்றலாமா?",
            )
            return AgentTurnResult(reply_text=confirm_q, state=ConvState.AWAITING_CONFIRM, extracted=outcome)

        if (
            re.search(r"\b(never\s+ordered|didn'?t\s+order|cancel|return|rto|don'?t\s+want|nahi\s+chahiye|nahi\s+mangaya)\b", lower)
            or "नहीं चाहिए" in user_text
            or "रद्द" in user_text
            or "வாபஸ்" in user_text
            or "ரத்து" in user_text
            or "திருப்பி அனுப்பு" in user_text
            or "இனி வேண்டாம்" in user_text
            or "ஆர்டர் செய்யவில்லை" in user_text
        ):
            if brand_config and GoldAction.RTO not in brand_config.allowed_actions:
                return AgentTurnResult(
                    reply_text=_msg(
                        lang,
                        f"Order cancellation/RTO for {ndr.brand} requires specialist review. Let me connect you with our support team.",
                        f"{ndr.brand} ऑर्डर रद्द करने के लिए हमारी सपोर्ट टीम आपकी सहायता करेगी। मैं आपको जोड़ रहा हूँ।",
                        f"{ndr.brand} order cancel/RTO ke liye main aapko hamari support team se connect kar raha hoon.",
                        f"{ndr.brand} ஆர்டரை ரத்து செய்ய எங்கள் ஆதரவு குழுவிடம் இணைக்கிறேன்.",
                    ),
                    state=ConvState.HANDED_TO_OPS,
                    extracted=outcome,
                    handoff_reason="action_not_allowed_for_brand",
                )
            outcome.action = GoldAction.RTO
            outcome.rto_reason = "Customer refused / cancelled"
            outcome.needs_confirmation = True
            confirm_q = _msg(
                lang,
                f"Understood. Shall I cancel order {ndr.awb} and mark it for return (RTO)?",
                f"समझ गया। क्या मैं आपका ऑर्डर {ndr.awb} रद्द करके वापस (RTO) कर दूँ?",
                f"Samajh gaya. Kya main aapka order {ndr.awb} cancel karke return (RTO) mark kar doon?",
                f"புரிந்தது. உங்கள் ஆர்டர் {ndr.awb}-ஐ ரத்து செய்து திருப்பி அனுப்பலாமா?",
            )
            return AgentTurnResult(reply_text=confirm_q, state=ConvState.AWAITING_CONFIRM, extracted=outcome)

        addr = extract_address_fields(user_text)
        city = re.fullmatch(r"(?:city|शहर|நகரம்)\s*[:\-]\s*([^\d,;:!?]{2,60})", user_text.strip(), re.I)
        if city and outcome.line1:
            outcome.city = city.group(1).strip()
        if addr["invalid_pincode"]:
            outcome.pincode = None
            if addr["line1"] and (not outcome.line1 or has_house_number(addr["line1"])):
                outcome.line1 = addr["line1"]
            if addr["landmark"]:
                outcome.landmark = addr["landmark"]
            return AgentTurnResult(
                reply_text=_msg(
                    lang,
                    f"Pincode {addr['invalid_pincode']} looks invalid. Please share a valid 6-digit serviceable pincode.",
                    f"पिनकोड {addr['invalid_pincode']} अमान्य लगता है। कृपया सही 6-अंकों का पिनकोड बताएं।",
                    f"Pincode {addr['invalid_pincode']} invalid lag raha hai. Kripya sahi 6-digit pincode batayein.",
                    f"பின்கோடு {addr['invalid_pincode']} தவறானது போல் உள்ளது. சரியான 6 இலக்க பின்கோடை பகிரவும்.",
                ),
                state=ConvState.COLLECTING,
                extracted=outcome,
            )

        has_addr_cue = bool(
            addr["line1"]
            and (
                outcome.line1
                or outcome.pincode
                or outcome.landmark
                or re.search(
                    r"\b(road|rd|street|st|lane|nagar|sector|flat|house|apt|apartment|block|floor|plot|villa|gali|marg)\b",
                    lower,
                )
            )
        )
        if city or addr["pincode"] or addr["landmark"] or (not wants_reattempt and (ndr.reason_code == ReasonCode.ADDRESS_ISSUE or has_addr_cue)):
            if addr["line1"] and (not outcome.line1 or has_house_number(addr["line1"])):
                outcome.line1 = addr["line1"]
            if addr["landmark"]:
                outcome.landmark = addr["landmark"]
            if addr["pincode"]:
                outcome.pincode = None
                if self.pincode_checker is not None:
                    serviceable = await self.pincode_checker(addr["pincode"])
                    if not serviceable:
                        return AgentTurnResult(
                            reply_text=_msg(
                                lang,
                                f"Sorry, pincode {addr['pincode']} is currently unserviceable. Please provide another serviceable 6-digit pincode.",
                                f"क्षमा करें, पिनकोड {addr['pincode']} पर सेवा उपलब्ध नहीं है। कृपया कोई अन्य पिनकोड बताएं।",
                                f"Sorry, pincode {addr['pincode']} serviceable nahi hai. Kripya koi doosra 6-digit pincode batayein.",
                                f"மன்னிக்கவும், {addr['pincode']} பின்கோடிற்கு சேவை இல்லை. வேறு பின்கோடு பகிரவும்.",
                            ),
                            state=ConvState.COLLECTING,
                            extracted=outcome,
                        )
                outcome.pincode = addr["pincode"]

            if outcome.line1 and outcome.pincode and not has_house_number(outcome.line1):
                return AgentTurnResult(
                    reply_text=_msg(
                        lang, "Please share your house or flat number and street.",
                        "कृपया मकान या फ्लैट नंबर और सड़क बताएं।",
                        "Kripya house ya flat number aur street batayein.",
                        "வீட்டு எண் மற்றும் தெருவைத் தெரிவிக்கவும்.",
                    ),
                    state=ConvState.COLLECTING, extracted=outcome,
                )
            if outcome.line1 and outcome.pincode and not outcome.landmark:
                return AgentTurnResult(
                    reply_text=_msg(
                        lang,
                        "Thanks! Please also share a nearby landmark so our rider can find the address easily.",
                        "धन्यवाद! कृपया नज़दीकी लैंडमार्क भी बताएं ताकि राइडर को पता आसानी से मिल जाए।",
                        "Shukriya! Kripya ek nearby landmark bhi batayein taaki rider ko address aasani se mil jaye.",
                        "நன்றி! டெலிவரி நபர் எளிதாகக் கண்டறிய அருகிலுள்ள அடையாளத்தையும் (landmark) பகிரவும்.",
                    ),
                    state=ConvState.COLLECTING,
                    extracted=outcome,
                )

            if outcome.line1 and outcome.pincode:
                outcome.city = outcome.city or ndr.address.city
                if not outcome.city:
                    return AgentTurnResult(
                        reply_text=_msg(
                            lang, "Please share the city for this address, e.g. City: Pune.",
                            "कृपया इस पते का शहर बताएं, जैसे शहर: पुणे।",
                            "Kripya is address ka sheher batayein, jaise City: Pune.",
                            "இந்த முகவரிக்கான நகரத்தைத் தெரிவிக்கவும். உதாரணம்: நகரம்: சென்னை.",
                        ),
                        state=ConvState.COLLECTING, extracted=outcome,
                    )
                if brand_config and GoldAction.ADDRESS_UPDATE not in brand_config.allowed_actions:
                    return AgentTurnResult(
                        reply_text=_msg(
                            lang,
                            f"Address updates are not enabled for {ndr.brand}. Would you like to schedule a re-attempt or connect with support?",
                            f"{ndr.brand} के लिए पता अपडेट उपलब्ध नहीं है। क्या आप पुनः डिलीवरी या सपोर्ट टीम से बात करना चाहेंगे?",
                            f"{ndr.brand} ke liye address update enabled nahi hai. Kya aap re-attempt schedule karna chahenge?",
                            f"{ndr.brand} ஆர்டருக்கு முகவரி மாற்றம் அனுமதிக்கப்படவில்லை. மறு முயற்சி நேரத்தைத் தேர்ந்தெடுக்கவா?",
                        ),
                        state=ConvState.COLLECTING,
                        extracted=outcome,
                    )
                outcome.action = GoldAction.ADDRESS_UPDATE
                outcome.needs_confirmation = True
                address = f"{outcome.line1}, {outcome.city}"
                confirm_q = _msg(
                    lang,
                    f"Please confirm: update address to {address}, near {outcome.landmark}, PIN {outcome.pincode}?",
                    f"कृपया पुष्टि करें: क्या पता {address}, {outcome.landmark} के पास, पिनकोड {outcome.pincode} कर दिया जाए?",
                    f"Kripya confirm karein: kya address {address}, {outcome.landmark} ke paas, PIN {outcome.pincode} update kar doon?",
                    f"உறுதிப்படுத்தவும்: முகவரி {address}, {outcome.landmark} அருகில், பின்கோடு {outcome.pincode} என மாற்றலாமா?",
                )
                return AgentTurnResult(reply_text=confirm_q, state=ConvState.AWAITING_CONFIRM, extracted=outcome)

        if parsed["sunday_rejected"] or parsed["out_of_range"]:
            outcome.date_str = None
            outcome.day_offset = None
        if parsed["sunday_rejected"]:
            now_ref = now_ist or datetime.now(IST)
            valid_dates = ", ".join(f"{d.strftime('%a')} {d.isoformat()}" for d in valid_delivery_dates_ist(now_ref))
            return AgentTurnResult(
                reply_text=_msg(
                    lang,
                    f"We don't deliver on Sundays. Please pick another day ({valid_dates}) and slot (morning/afternoon/evening).",
                    f"रविवार को डिलीवरी नहीं होती है। कृपया उपलब्ध दिन ({valid_dates}) और स्लॉट (सुबह/दोपहर/शाम) चुनें।",
                    f"Sunday ko delivery nahi hoti. Kripya available din ({valid_dates}) aur slot (morning/afternoon/evening) batayein.",
                    f"ஞாயிற்றுக்கிழமை டெலிவரி இல்லை. உள்ள நாட்கள் ({valid_dates}) மற்றும் நேரத்தைத் தேர்ந்தெடுக்கவும்.",
                ),
                state=ConvState.COLLECTING,
                extracted=outcome,
            )

        if parsed["out_of_range"]:
            return AgentTurnResult(
                reply_text=_msg(
                    lang,
                    "We can only schedule re-attempts from today up to 3 days ahead. Which day works for you?",
                    "हम केवल आज से अगले 3 दिनों के भीतर ही डिलीवरी शेड्यूल कर सकते हैं। कृपया कोई तारीख चुनें।",
                    "Hum sirf aaj se agle 3 dino ke andar re-attempt schedule kar sakte hain. Kaunsa din theek rahega?",
                    "இன்று முதல் 3 நாட்களுக்குள் மட்டுமே மறு விநியோகம் செய்ய முடியும். எந்த நாள் வசதியானது?",
                ),
                state=ConvState.COLLECTING,
                extracted=outcome,
            )

        if outcome.date_str and outcome.date_str not in {d.isoformat() for d in valid_delivery_dates_ist(now)}:
            outcome.date_str = None
            outcome.day_offset = None
        if parsed["date_str"]:
            outcome.date_str = parsed["date_str"]
            outcome.day_offset = parsed["day_offset"]
        if parsed["slot"]:
            outcome.slot = parsed["slot"]

        if outcome.date_str and outcome.slot:
            if brand_config and GoldAction.REATTEMPT not in brand_config.allowed_actions:
                return AgentTurnResult(
                    reply_text=_msg(
                        lang,
                        f"Re-attempt scheduling is not enabled for {ndr.brand}. Let me connect you with our support team.",
                        f"{ndr.brand} के लिए पुनः डिलीवरी शेड्यूल उपलब्ध नहीं है। मैं आपको सपोर्ट टीम से जोड़ रहा हूँ।",
                        f"{ndr.brand} ke liye re-attempt scheduling enabled nahi hai. Main aapko support team se connect kar raha hoon.",
                        f"{ndr.brand} ஆர்டருக்கு மறு முயற்சி அனுமதிக்கப்படவில்லை. ஆதரவு குழுவிடம் இணைக்கிறேன்.",
                    ),
                    state=ConvState.HANDED_TO_OPS,
                    extracted=outcome,
                    handoff_reason="action_not_allowed_for_brand",
                )
            if self._slot_full(ndr, outcome, outcome.slot):
                return self._offer_alternative(ndr, outcome, lang)
            return self._propose_slot(ndr, outcome, lang)

        fallback = _context_fallback_text(ndr, outcome, lang, has_history=bool(history))
        # Only locally derived categories cross the model boundary. Free text,
        # history, addresses, and even the fallback response stay in this process.
        cues = []
        if re.search(r"\b(?:post|after)\s+lunch\b", lower):
            cues.append("after lunch")
        if re.search(r"\b(?:at work|at office|away|travelling|traveling)\b", lower):
            cues.append("unavailable")
        if re.search(r"\b(?:tonight|after work|after dinner)\b", lower):
            cues.append("after work")
        if outcome.line1 or outcome.landmark or outcome.pincode or ndr.reason_code == ReasonCode.ADDRESS_ISSUE:
            return AgentTurnResult(reply_text=fallback, state=ConvState.COLLECTING, extracted=outcome)

        tone = brand_config.tone if brand_config else ""
        if tone not in {"warm and cheerful", "formal", "polite, empathetic, concise"}:
            tone = "polite, empathetic, concise"
        prompt = (
            f"Reason: {ndr.reason_code.value}. Cues: {cues}. "
            f"Requested date: {outcome.date_str}. Requested slot: {outcome.slot}. "
            f"Language: {lang.value}."
        )
        if getattr(self.llm, "has_live_llm", False) and cues:
            data, cost, pt, ct = await self.llm.extract_intent(
                system_prompt=(
                    "Choose a delivery time from the supplied cues. Return JSON with action "
                    "reattempt, date_str YYYY-MM-DD, and slot morning, afternoon or evening. "
                    "Use null for unknown values. " + ist_calendar_context(now)
                ),
                user_prompt=prompt,
            )
            if data.get("action") == "reattempt" and (
                not brand_config or GoldAction.REATTEMPT in brand_config.allowed_actions
            ):
                proposed_date = data.get("date_str")
                proposed_slot = data.get("slot")
                if (
                    proposed_date in [d.isoformat() for d in valid_delivery_dates_ist(now)]
                    and proposed_slot in [slot.value for slot in Slot]
                    and (not outcome.date_str or proposed_date == outcome.date_str)
                    and (not outcome.slot or proposed_slot == outcome.slot.value)
                ):
                    outcome.date_str = proposed_date
                    outcome.day_offset = (date.fromisoformat(proposed_date) - now.date()).days
                    outcome.slot = Slot(proposed_slot)
                    result = (
                        self._offer_alternative(ndr, outcome, lang)
                        if self._slot_full(ndr, outcome, outcome.slot)
                        else self._propose_slot(ndr, outcome, lang)
                    )
                    result.cost_inr = cost
                    result.prompt_tokens = pt
                    result.completion_tokens = ct
                    return result
            return AgentTurnResult(
                reply_text=fallback, state=ConvState.COLLECTING, extracted=outcome,
                cost_inr=cost, prompt_tokens=pt, completion_tokens=ct,
            )

        # Only approved templates may leave the process, even if the model
        # invents a promise or claims that a delivery has been updated.
        choice, cost, pt, ct = await self.llm.generate_reply(
            system_prompt=f"Use a {tone} tone. Return SLOT to ask for a slot or DEFAULT for general help.",
            user_prompt=prompt, fallback_text="",
        )
        if choice.strip() == "SLOT" and not outcome.slot and not outcome.date_str:
            fallback = _msg(
                lang, "Which delivery date and slot work for you?",
                "डिलीवरी के लिए कौन सी तारीख और समय ठीक रहेगा?",
                "Delivery ke liye kaunsi date aur slot chalega?",
                "டெலிவரிக்கு எந்த தேதி மற்றும் நேரம் வசதியாக இருக்கும்?",
            )
        return AgentTurnResult(
            reply_text=fallback, state=ConvState.COLLECTING, extracted=outcome,
            cost_inr=cost, prompt_tokens=pt, completion_tokens=ct,
        )

    def _slot_full(self, ndr: NDREvent, outcome: ExtractedOutcome, slot: Slot) -> bool:
        if not self.slot_load_checker or not outcome.date_str:
            return False
        booked = self.slot_load_checker(ndr.address.pincode, outcome.date_str, slot.value)
        return booked >= self.max_slot_capacity

    def _offer_alternative(self, ndr: NDREvent, outcome: ExtractedOutcome, lang: Language) -> AgentTurnResult:
        for slot in (Slot.AFTERNOON, Slot.MORNING, Slot.EVENING):
            if slot != outcome.slot and not self._slot_full(ndr, outcome, slot):
                outcome.slot = slot
                return self._propose_slot(ndr, outcome, lang, alternative=True)
        outcome.needs_confirmation = False
        outcome.slot = None
        return AgentTurnResult(
            reply_text=_msg(
                lang, "No slots are available that day. Our team will help.",
                "उस दिन कोई समय उपलब्ध नहीं है। हमारी टीम मदद करेगी।",
                "Us din koi slot available nahi hai. Hamari team madad karegi.",
                "அன்று நேரம் கிடைக்கவில்லை. எங்கள் குழு உதவும்.",
            ),
            state=ConvState.HANDED_TO_OPS, extracted=outcome, handoff_reason="no_slots_available",
        )

    @staticmethod
    def _propose_slot(
        ndr: NDREvent, outcome: ExtractedOutcome, lang: Language, *, alternative: bool = False,
    ) -> AgentTurnResult:
        outcome.action = GoldAction.REATTEMPT
        outcome.needs_confirmation = True
        label = _slot_label(outcome.slot, lang)
        prefix = _msg(
            lang, "That slot is full. ", "वह समय उपलब्ध नहीं है। ",
            "Woh slot full hai. ", "அந்த நேரம் கிடைக்கவில்லை. ",
        ) if alternative else ""
        question = _msg(
            lang,
            f"Confirming: reschedule {ndr.awb} for {outcome.date_str} ({label}). Is that correct?",
            f"कृपया पुष्टि करें: क्या {ndr.awb} की डिलीवरी {outcome.date_str} ({label}) को शेड्यूल कर दी जाए?",
            f"Confirm karein: {ndr.awb} ki delivery {outcome.date_str} ({label}) ko schedule kar doon?",
            f"உறுதிப்படுத்தவும்: {ndr.awb} டெலிவரியை {outcome.date_str} ({label}) அன்று அமைக்கலாமா?",
        )
        return AgentTurnResult(reply_text=prefix + question, state=ConvState.AWAITING_CONFIRM, extracted=outcome)

    def _build_write_payload(self, ndr: NDREvent, outcome: ExtractedOutcome) -> dict[str, Any]:
        if outcome.action == GoldAction.REATTEMPT:
            return {
                "date": outcome.date_str,
                "slot": outcome.slot.value if outcome.slot else "morning",
                "note": format_dispatch_note(ndr, outcome),
            }
        if outcome.action == GoldAction.ADDRESS_UPDATE:
            return {
                "line1": outcome.line1 or ndr.address.line1,
                "landmark": outcome.landmark or ndr.address.landmark or "",
                "city": outcome.city or ndr.address.city,
                "pincode": outcome.pincode or ndr.address.pincode,
            }
        if outcome.action == GoldAction.PREPAID:
            return {"mode": "prepaid"}
        if outcome.action == GoldAction.RTO:
            return {"reason": outcome.rto_reason or "Customer refused"}
        return {}
