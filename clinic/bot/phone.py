"""Turn a spoken phone number into a real, dialable one, using each country's own rules."""

from __future__ import annotations

import os
import re

import phonenumbers
from phonenumbers import PhoneNumberFormat, format_number, is_valid_number


def parse_phone(raw: str | None) -> str | None:
    """E.164 (e.g. +966501234567) if the number is valid for its country, else None."""
    text = re.sub(r"[^\d+]", "", str(raw or ""))
    if text.startswith("00"):
        text = "+" + text[2:]
    digits = text.lstrip("+")
    if not digits:
        return None
    # As given, then as a local number, then with a country code said without "plus".
    home = os.getenv("CLINIC_COUNTRY", "SA")
    attempts = [(text, None)] if text.startswith("+") else [(digits, home), ("+" + digits, None)]
    for candidate, region in attempts:
        try:
            number = phonenumbers.parse(candidate, region)
        except phonenumbers.NumberParseException:
            continue
        if is_valid_number(number):
            return format_number(number, PhoneNumberFormat.E164)
    return None


def is_unfinished(raw: str | None) -> bool:
    """Fewer digits than the shortest number of that country: more are still coming."""
    text = re.sub(r"[^\d+]", "", str(raw or ""))
    if not text or parse_phone(text):
        return False
    try:
        number = phonenumbers.parse(text, os.getenv("CLINIC_COUNTRY", "SA"))
    except phonenumbers.NumberParseException:
        return len(text.lstrip("+")) < 7
    reason = phonenumbers.is_possible_number_with_reason(number)
    return reason == phonenumbers.ValidationResult.TOO_SHORT


_DIGITS = "zero one two three four five six seven eight nine".split()


def read_back_line(e164: str, language: str | None) -> str:
    """The sentence that checks a number, in the caller's language."""
    groups = spoken_groups(e164)
    if language == "ar":
        return f"الرقم {groups.replace('plus', 'زائد')}، صحيح؟"
    words = re.sub(r"\d", lambda d: _DIGITS[int(d.group())], groups)
    return f"आपका number है {words}, सही है ना?" if language == "hi" else f"That's {words}, right?"


def spoken_groups(e164: str) -> str:
    """The way people say it: country code first, then the usual groups (+91, 98765, 43210)."""
    number = phonenumbers.parse(e164)
    national = format_number(number, PhoneNumberFormat.INTERNATIONAL).split(" ", 1)[-1]
    groups = [" ".join(g) for g in re.split(r"[ -]", national)]
    return f"plus {' '.join(str(number.country_code))}, " + ", ".join(groups)


def sms_enabled() -> bool:
    """Text confirmations need Twilio credentials and a number that can send SMS."""
    has_key = os.getenv("TWILIO_API_KEY_SID") and os.getenv("TWILIO_API_KEY_SECRET")
    return (
        os.getenv("SMS_CONFIRMATIONS", "false").lower() in ("1", "true", "yes")
        and bool(os.getenv("TWILIO_ACCOUNT_SID") and os.getenv("TWILIO_PHONE_NUMBER"))
        and bool(has_key or os.getenv("TWILIO_AUTH_TOKEN"))
    )


def whatsapp_enabled() -> bool:
    return os.getenv("WHATSAPP_CONFIRMATIONS", "true").lower() in ("1", "true", "yes") and bool(
        os.getenv("TWILIO_WHATSAPP_FROM")
    )
