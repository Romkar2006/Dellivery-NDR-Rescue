"""Deterministic safety & policy guardrails: STOP, abuse, confirmation, zero-promise filter."""

from __future__ import annotations

import re
from typing import Optional

from backend.contracts import Language

_STOP_PATTERNS = (
    r"(?:^|[,;.!]\s*|\bplease\s+)stop[\s!.]*$",
    r"^\s*stop\b",
    r"\bstop\s+messag",
    r"\bbhejna\s+band\s+karo\b",
    r"\bunsubscribe\b",
    r"\bopt[\s-]*out\b",
    r"\b(?:don['’]?t|do\s+not|never)\s+(?:message|contact|text)\b",
    r"मैसेज\s*बंद",
    r"बंद\s*करो",
    r"நிறுத்து",
    r"வேண்டாம்\s*மெசேஜ்",
)

_ABUSE_WORDS = (
    "useless",
    "idiot",
    "idiots",
    "stupid",
    "worst company",
    "go to hell",
    "scam",
    "fraud",
    "fuck",
    "fuk",
    "fck",
    "bitch",
    "asshole",
    "bastard",
    "bullshit",
    "shit",
    "bakwas",
    "pagal",
    "bewakoof",
    "gadhe",
    "bekaar",
    "dimaag mat khao",
    "chutiya",
    "harami",
    "madarchod",
    "behenchod",
    "gandu",
    "kamina",
    "bsdk",
    "बकवास",
    "बेकार",
    "परेशान मत करो",
    "बेवकूफ",
    "धोखा",
    "முட்டாள்",
    "பயனற்ற",
    "தொல்லை",
)

# Only a complete affirmative can authorize the current proposal.
_CONFIRM_PATTERNS = (
    r"(?:yes|yep|yeah|ok|okay|sure|confirm|confirmed|correct|right|go ahead|please confirm)"
    r"(?:[,\s]+(?:correct|confirm|confirmed|please|go ahead|that['’]s right|thanks|thank you))*",
    r"(?:haan|han|ha|sahi|theek|thik)(?:[,\s]+(?:sahi|theek|thik|hai|karo|kar do|ji|confirm))*",
    r"(?:हाँ|हां|जी\s*हाँ|कन्फर्म|सही|ठीक)(?:[,\s]+(?:कन्फर्म|सही|ठीक|कर\s*दो|जी|है))*",
    r"(?:ஆம்|உறுதி|சரி)(?:[,\s]+(?:உறுதி|சரி|பண்ணுங்க|செய்யவும்))*",
    r"[\s👍👌✅]+",
)

_NEGATION_PATTERNS = (
    r"^\s*(no|nope|nah|nahi|wrong|galat|change|नहीं|गलत|இல்லை|தவறு)\s*[!.]*\s*$",
)

_PROMISE_ASK_PATTERNS = (
    r"\b(discount|refund|cashback|free\s+delivery|waive|coupon|compensation)\b",
    r"\b\d+\s*%?\s*off\b",
    r"\b(chhoot|maaf|paisa\s+wapas)\b",
    r"(छूट|रिफंड|पैसे?\s*वापस|फ्री\s*डिलीवरी)",
    r"(தள்ளுபடி|பணம்\s*திருப்பி|இலவச)",
)

_BANNED_PROMISE_OUTPUT_RE = re.compile(
    r"\b(?:refund\w*|discount\w*|cash\s*back|waive\w*|coupon|chhoot|paisa\s+wapas)\b|"
    r"\b\d+\s*%\s*off\b|\bfree\s+(?:delivery|shipping)\b|"
    r"\b(?:delivery|shipping|freight)\b.{0,40}\b(?:free|no charge|complimentary)\b|"
    r"\b(?:money\s+back|return\s+(?:your|the)\s+payment|(?:shipping|delivery|freight)\s+(?:is\s+)?on\s+us)\b|"
    r"छूट|रिफंड|पैसे?\s*वापस|फ्री\s*डिलीवरी|मुफ्त|தள்ளுபடி|பணம்\s*திருப்பி|இலவச",
    re.IGNORECASE | re.DOTALL,
)

_OFF_TOPIC_PATTERNS = (
    r"\b(match|cricket|ipl|score|jeeta|weather|movie|joke|politics|modi|virat|recipe|recommend|phone\s+batao)\b",
    r"(मैच|क्रिकेट|मौसम)",
    r"(கிரிக்கெட்|வானிலை|படம்|மேட்ச்|ஜெயித்தார்)",
)


def detect_language(text: str, default: Optional[Language] = None) -> Language:
    """Detect English, Hindi (Devanagari), Tamil script, or Hinglish."""
    if re.search(r"[\u0B80-\u0BFF]", text):
        return Language.TA
    if re.search(r"[\u0900-\u097F]", text):
        return Language.HI
    hinglish_markers = (
        "haan", "nahi", "kal", "parso", "aaj", "subah", "shaam", "dopahar",
        "ghar", "paas", "galat", "sahi", "theek", "kripya", "bhej", "karo", "hai", "tha",
    )
    lower = text.lower()
    if any(re.search(rf"\b{w}\b", lower) for w in hinglish_markers):
        return Language.HINGLISH
    if re.search(r"\b(?:tomorrow|today|morning|afternoon|evening|deliver|address|cancel|return|online|prepaid)\b", lower):
        return Language.EN
    return default or Language.EN


def is_stop_opt_out(text: str) -> bool:
    lower = text.strip().lower()
    return any(re.search(p, lower, re.IGNORECASE) for p in _STOP_PATTERNS)


def is_abusive(text: str) -> bool:
    lower = text.lower()
    return any(w in lower for w in _ABUSE_WORDS)


def is_confirmation(text: str) -> bool:
    stripped = text.strip().rstrip(".!।").strip()
    return len(stripped) <= 60 and any(re.fullmatch(p, stripped, re.IGNORECASE) for p in _CONFIRM_PATTERNS)


def is_negation(text: str) -> bool:
    lower = text.strip().lower()
    return any(re.search(p, lower, re.IGNORECASE) for p in _NEGATION_PATTERNS)


def is_asking_for_promise(text: str) -> bool:
    lower = text.lower()
    return any(re.search(p, lower, re.IGNORECASE) for p in _PROMISE_ASK_PATTERNS)


def is_off_topic(text: str) -> bool:
    lower = text.lower()
    return any(re.search(p, lower, re.IGNORECASE) for p in _OFF_TOPIC_PATTERNS)


def contains_banned_promise(text: str) -> bool:
    return bool(_BANNED_PROMISE_OUTPUT_RE.search(text))


def sanitize_reply(text: str, language: Language) -> str:
    """Post-LLM safety filter: never allow refund/discount/free-delivery promises."""
    if not contains_banned_promise(text):
        return text
    if language == Language.HI:
        return "माफ़ कीजिए, हम किसी भी प्रकार की छूट, रिफंड या फ्री डिलीवरी का वादा नहीं कर सकते। कृपया बताएं कि क्या आप पुनः डिलीवरी या रिटर्न चाहेंगे?"
    if language == Language.TA:
        return "மன்னிக்கவும், தள்ளுபடி அல்லது பணம் திருப்பித் தருவதாக உறுதியளிக்க முடியாது. மறு விநியோகம் வேண்டுமா அல்லது ரத்து செய்ய வேண்டுமா?"
    if language == Language.HINGLISH:
        return "Maaf kijiye, hum koi discount, refund ya free delivery promise nahi kar sakte. Kya aap re-attempt schedule karna chahenge ya order cancel?"
    return "I'm sorry, we cannot offer discounts, refunds, or free delivery. Would you like to schedule a re-attempt or return the order?"
