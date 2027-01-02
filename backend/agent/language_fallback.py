"""Offer language choices before interpreting an unsupported delivery request."""

import re
import unicodedata
from collections.abc import Callable

from backend.contracts import AgentTurnResult, BrandConfig, ConvState, ExtractedOutcome, Language, NDREvent


_CHOICES = {
    Language.EN: ("1", "English"),
    Language.HI: ("2", "हिंदी"),
    Language.HINGLISH: ("3", "Hinglish"),
    Language.TA: ("4", "தமிழ்"),
}
_ALIASES = {"hindi": Language.HI, "हिन्दी": Language.HI, "tamil": Language.TA}
# Match whole words so delivery instructions in English or Hinglish stay on their normal path.
_ROMANIZED_TELUGU = re.compile(
    r"\b(?:re+pu|podd?un(?:a|na|ne)|cheyy?andi|cheyisthara|"
    r"cheseyandi|ivvandi|pampandi|ka+vali|vaddhu|vaddu|telugu)\b",
    re.IGNORECASE,
)
_PROMPTS = {
    "Telugu": ("దయచేసి భాషను ఎంచుకోండి", "సహాయం కావాలి"),
    "Romanized Telugu": ("Dayachesi bhashanu enchukondi", "Sahayam kavali"),
    "Kannada": ("ದಯವಿಟ್ಟು ಭಾಷೆಯನ್ನು ಆಯ್ಕೆಮಾಡಿ", "ಸಹಾಯ ಬೇಕು"),
    "Malayalam": ("ദയവായി ഭാഷ തിരഞ്ഞെടുക്കുക", "സഹായം വേണം"),
    "Bengali": ("অনুগ্রহ করে ভাষা বাছুন", "সাহায্য চাই"),
    "Gujarati": ("કૃપા કરીને ભાષા પસંદ કરો", "મદદ જોઈએ"),
    "Gurmukhi": ("ਕਿਰਪਾ ਕਰਕੇ ਭਾਸ਼ਾ ਚੁਣੋ", "ਮਦਦ ਚਾਹੀਦੀ ਹੈ"),
    "Arabic": ("يرجى اختيار اللغة", "أحتاج إلى مساعدة"),
}


def unsupported_script(text: str) -> str | None:
    """Ignore punctuation, digits and emoji. Mixed-script requests need clarification too."""
    for char in text:
        if not char.isalpha():
            continue
        script = unicodedata.name(char, "UNKNOWN").split()[0]
        if script not in {"LATIN", "DEVANAGARI", "TAMIL"}:
            return script.title()
    if _ROMANIZED_TELUGU.search(text):
        return "Romanized Telugu"
    if re.search(r"\b(?:kannada|malayalam|bengali|gujarati|punjabi|marathi|urdu|odia)\b", text, re.I):
        return "Other"
    return None


def language_fallback(
    text: str, outcome: ExtractedOutcome, ndr: NDREvent, brand_config: BrandConfig | None,
    opener: Callable[[NDREvent, Language], str],
) -> AgentTurnResult | None:
    pending = outcome.language_menu
    script = unsupported_script(text)
    if not pending and not script:
        return None

    allowed = brand_config.languages if brand_config and brand_config.languages else list(Language)
    if not pending:
        heading, help_label = _PROMPTS.get(script, ("", ""))
        choices = [f"{number}. {label}" for lang, (number, label) in _CHOICES.items() if lang in allowed]
        choices.append(f"5. {help_label} / Talk to a person" if help_label else "5. Talk to a person")
        prompt = f"{heading} / Choose a language" if heading else "Choose a language"
        # A language switch invalidates any earlier delivery proposal and its confirmation.
        return AgentTurnResult(
            state=ConvState.COLLECTING,
            extracted=ExtractedOutcome(language_menu=script),
            reply_text=prompt + "\n" + " · ".join(choices),
        )

    answer = text.strip().casefold().rstrip(".!।").strip()
    selected = _ALIASES.get(answer)
    for lang, (number, label) in _CHOICES.items():
        if answer in (number, label.casefold()):
            selected = lang
            break
    if selected in allowed:
        return AgentTurnResult(
            state=ConvState.COLLECTING,
            extracted=ExtractedOutcome(reply_language=selected),
            reply_text=opener(ndr, selected),
        )

    reply = "I’ve forwarded your request to our support team."
    if pending == "Telugu":
        reply = "మీ అభ్యర్థనను మా సహాయక బృందానికి పంపాను. / " + reply
    elif pending == "Romanized Telugu":
        reply = "Mee abhyarthananu maa sahayaka brindaniki pampinchanu. / " + reply
    return AgentTurnResult(
        state=ConvState.HANDED_TO_OPS,
        extracted=ExtractedOutcome(),
        reply_text=reply,
        handoff_reason="unsupported_language",
        handoff_summary=f"Language assistance requested. Detected: {pending}.",
    )
