"""Which language the caller is speaking, judged from their transcript.

Names, numbers, and one-word answers say nothing about it: a Hindi speaker's name is
often transcribed in Arabic script, and that must not turn the call into Arabic.
"""

from __future__ import annotations

import re

NAMES = {"hi": "everyday spoken Hindi", "ar": "Arabic", "en": "English"}

_ASKED = {
    "ar": r"\barabic\b|عربي|अरबी|अरेबिक|عربک",
    "hi": r"\bhindi\b|\burdu\b|हिंदी|हिन्दी|ہندی|اردو|هندي",
    "en": r"\benglish\b|إنجليزي|انجليزي|इंग्लिश|अंग्रेज|انگلش|انگریزی",
}
_NEGATED = r"\b(not|don't|dont|no|can't|nahi|nahin)\b|नहीं|मत|ما |مو |لا |نہیں"
_URDU_LETTERS = re.compile("[ٹڈڑںےہیکگچپ]")
_HINGLISH = set(
    "hai hain hoon mujhe mera meri mere aap aapka kya kab kal aaj nahi nahin haan karna karni "
    "chahiye ka ki ke ko se mein bhi theek achha kaise kaun kitne baje wala wali".split()
)


def heard_language(text: str, current: str | None) -> str | None:
    """The language after this turn; `current` unless the turn clearly shows another."""
    lowered = (text or "").lower()
    asked = [lang for lang, words in _ASKED.items() if re.search(words, lowered)]
    if len(asked) == 1 and not re.search(_NEGATED, lowered):
        return asked[0]
    words = re.findall(r"[^\W\d_]+(?:[\u0900-\u097f]+)?", lowered)
    latin = re.findall("[a-z']+", lowered)
    hinglish = len(_HINGLISH.intersection(latin)) >= 2
    if re.search("[\u0900-\u097f]", lowered):
        hindi = re.findall("[\u0900-\u097f]+", lowered)
        if len(latin) >= 3 and len(latin) > len(hindi) and not hinglish:
            return "en"  # "My name is ..." with only the name in Hindi letters
        return "hi" if current is None or len(hindi) >= 3 else current
    if re.search("[\u0600-\u06ff]", lowered):
        if _URDU_LETTERS.search(lowered):
            return "hi" if current is None or len(words) >= 3 else current
        return "ar" if current is None or len(words) >= 3 else current
    if hinglish:
        return "hi"
    return "en" if len(words) >= 4 else current


def written_language(text: str) -> str | None:
    """The main script of a bot reply, or None when it is too short to tell."""
    counts = {
        "hi": len(re.findall("[\u0900-\u097f]", text)),
        "ar": len(re.findall("[\u0600-\u06ff]", text)),
        "en": len(re.findall("[A-Za-z]", text)),
    }
    if counts["hi"] >= 6 and counts["ar"] >= 6:
        return "mixed"
    if counts["hi"] >= 6:
        return "hi"  # everyday Hindi carries many English words
    return next((k for k in ("ar", "en") if counts[k] >= 12), None)
