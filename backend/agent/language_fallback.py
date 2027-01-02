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
_ALIASES = {
    "en": Language.EN,
    "eng": Language.EN,
    "english": Language.EN,
    "hi": Language.HI,
    "hindi": Language.HI,
    "हिन्दी": Language.HI,
    "हिंदी": Language.HI,
    "hinglish": Language.HINGLISH,
    "ta": Language.TA,
    "tamil": Language.TA,
    "தமிழ்": Language.TA,
}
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
_HANDOFF_REPLIES = {
    "Telugu": "మీ అభ్యర్థనను మా సహాయక బృందానికి పంపాను.",
    "Romanized Telugu": "Mee abhyarthananu maa sahayaka brindaniki pampinchanu.",
    "Kannada": "ನಿಮ್ಮ ವಿನಂತಿಯನ್ನು ನಮ್ಮ ಸಹಾಯ ತಂಡಕ್ಕೆ ಕಳುಹಿಸಲಾಗಿದೆ.",
    "Malayalam": "നിങ്ങളുടെ അഭ്യർത്ഥന ഞങ്ങളുടെ സഹായ ടീമിന് കൈമാറിയിട്ടുണ്ട്.",
    "Bengali": "আপনার অনুরোধটি আমাদের সহায়তা দলের কাছে পাঠানো হয়েছে।",
    "Gujarati": "તમારી વિનંતી અમારી સપોર્ટ ટીમને મોકલવામાં આવી છે.",
    "Gurmukhi": "ਤੁਹਾਡੀ ਬੇਨਤੀ ਸਾਡੀ ਸਹਾਇਤਾ ਟੀਮ ਨੂੰ ਭੇਜ ਦਿੱਤੀ ਗਈ ਹੈ।",
    "Arabic": "تم تحويل طلبك إلى فريق الدعم لدينا.",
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


def parse_language_choice(text: str, allowed: list[Language] | None = None) -> Language | None:
    """Parse a numbered or natural-language choice (e.g. '2', '2. हिंदी', 'english please', 'hindi mein')."""
    answer = text.strip().casefold().rstrip(".!।").strip()
    if not answer or len(answer) > 40:
        return None
    allowed_set = set(allowed or list(Language))

    for lang, (number, label) in _CHOICES.items():
        if answer in (number, label.casefold(), f"{number}. {label.casefold()}"):
            return lang if lang in allowed_set else None
    if answer in _ALIASES:
        lang = _ALIASES[answer]
        return lang if lang in allowed_set else None

    m_num = re.fullmatch(r"(?:option|choice|select|number|no\.?)?\s*([1-4])(?:\s+(?:please|pls))?", answer)
    if m_num:
        for lang, (number, _) in _CHOICES.items():
            if number == m_num.group(1):
                return lang if lang in allowed_set else None
    for alias, lang in _ALIASES.items():
        if re.fullmatch(rf"(?:in\s+)?{re.escape(alias)}(?:\s+(?:please|pls|me|mein|me\s+bolo|chat))?", answer):
            return lang if lang in allowed_set else None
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

    selected = parse_language_choice(text, allowed)
    if selected is not None:
        return AgentTurnResult(
            state=ConvState.COLLECTING,
            extracted=ExtractedOutcome(reply_language=selected),
            reply_text=opener(ndr, selected),
        )

    reply = "I’ve forwarded your request to our support team."
    localized = _HANDOFF_REPLIES.get(pending)
    if localized:
        reply = f"{localized} / {reply}"
    return AgentTurnResult(
        state=ConvState.HANDED_TO_OPS,
        extracted=ExtractedOutcome(),
        reply_text=reply,
        handoff_reason="unsupported_language",
        handoff_summary=f"Language assistance requested. Detected: {pending}.",
    )
