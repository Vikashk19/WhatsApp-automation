"""Strict Indian mobile number validation (DoT / TRAI National Numbering Plan).

Rules enforced:
- Exactly 10 national digits (accepts optional single +91 / 91 / leading 0 prefix).
- Rejects any non-numeric characters inside the phone token (letters/symbols other than
  standard separators: space, hyphen, parentheses, leading '+').
- First digit MUST be 6, 7, 8, or 9 (Indian mobile numbering series; 0–5 are invalid).
- Rejects dummy/placeholder/fake numbers:
  * All 10 digits identical (0000000000, 1111111111, ..., 9999999999)
  * 7 or more identical digits consecutively (e.g., 9999999123)
  * Repeating 2-digit pattern (e.g., 9090909090, 9898989898)
  * Ascending or descending 10-digit sequences (e.g., 1234567890, 9876543210, 6789012345)
  * Too short / too long (e.g., 12345678910 = 11 digits not starting with 0/91)
"""

from __future__ import annotations

import re
from typing import Any

# Common 10-digit sequential/placeholder patterns used in India
_ASC_SEQ = "01234567890123456789"
_DESC_SEQ = "98765432109876543210"

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Matches phone-like digit runs (allowing spaces, hyphens, parens, optional leading +)
# Length >= 7 digits or 10+ characters containing digits, so e.g. "12345678910" or "00000 00000" is caught.
_PHONE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9@])\+?\d[\d\s\-()]{5,18}\d(?![A-Za-z0-9])")


def has_valid_email(text: str) -> bool:
    return bool(_EMAIL_RE.search(text or ""))


def _is_sequential_placeholder(digits: str) -> bool:
    if digits in _ASC_SEQ or digits in _DESC_SEQ:
        return True
    # Also catch 1234567890 / 9876543210 style runs with >= 8 strictly +/-1 consecutive steps
    diffs = [int(digits[i + 1]) - int(digits[i]) for i in range(9)]
    if all(d == 1 for d in diffs) or all(d == -1 for d in diffs):
        return True
    # Check 1234567890 specifically (mod 10 wrap from 9 -> 0)
    mod_asc = all((int(digits[i + 1]) - int(digits[i])) % 10 == 1 for i in range(9))
    mod_desc = all((int(digits[i]) - int(digits[i + 1])) % 10 == 1 for i in range(9))
    return mod_asc or mod_desc


def _invalid_result(reason: str, message: str) -> dict[str, Any]:
    return {
        "valid": False,
        "normalized": "",
        "e164": "",
        "reason": reason,
        "message": message,
    }


def validate_indian_mobile(raw: str | None) -> dict[str, Any]:
    """Validate a single phone input string against Indian mobile number rules."""
    text = str(raw or "").strip()
    if not text:
        return _invalid_result("missing", "Please provide a valid 10-digit Indian mobile number.")

    # Reject letters or unexpected characters (only digits, spaces, '-', '(', ')', and optional leading '+')
    cleaned = re.sub(r"[\s\-()]+", "", text)
    if cleaned.startswith("+"):
        digits = cleaned[1:]
    else:
        digits = cleaned

    if not digits or not digits.isdigit():
        return _invalid_result(
            "not_a_phone_number",
            "That doesn't look like a phone number. Please enter a valid 10-digit Indian mobile number.",
        )

    # Strip valid India country/trunk prefix ONLY when total length matches exactly
    if len(digits) == 12 and digits.startswith("91"):
        national = digits[2:]
    elif len(digits) == 13 and digits.startswith("091"):
        national = digits[3:]
    elif len(digits) == 11 and digits.startswith("0"):
        national = digits[1:]
    elif len(digits) == 10:
        national = digits
    else:
        return _invalid_result(
            "must_be_10_digits",
            f"Indian mobile numbers must be exactly 10 digits (you entered {len(digits)} digits).",
        )

    # Indian mobile numbering series: first digit MUST be 6, 7, 8, or 9
    if national[0] not in "6789":
        return _invalid_result(
            "invalid_indian_prefix",
            "Please provide a valid 10-digit Indian mobile number starting with 6, 7, 8, or 9.",
        )

    # Reject all identical digits (e.g., 6666666666, 9999999999)
    if len(set(national)) == 1:
        return _invalid_result(
            "repeated_digits",
            "Please provide your real mobile number — repeated digits are not accepted.",
        )

    # Reject 7+ identical digits consecutively (e.g., 9999999123)
    if re.search(r"(\d)\1{6,}", national):
        return _invalid_result(
            "repeated_digits",
            "Please provide your real mobile number — repeated digit patterns are not accepted.",
        )

    # Reject repeating 2-digit pattern (e.g., 9090909090, 9898989898)
    if national[:2] * 5 == national:
        return _invalid_result(
            "repeating_pattern",
            "Please provide your real mobile number — repeating patterns are not accepted.",
        )

    # Reject pure sequential placeholder runs (e.g., 1234567890, 9876543210, 6789012345)
    if _is_sequential_placeholder(national):
        return _invalid_result(
            "sequential_placeholder",
            "Please provide your real mobile number — sequential placeholder numbers are not accepted.",
        )

    return {
        "valid": True,
        "normalized": national,
        "e164": f"+91{national}",
        "reason": "ok",
        "message": "Valid Indian mobile number.",
    }


def extract_phone_candidates(text: str) -> list[str]:
    """Extract phone-like tokens from free-form text (e.g., WhatsApp contact message)."""
    if not text:
        return []
    # Strip emails so digits inside emails don't confuse extraction
    scrubbed = _EMAIL_RE.sub(" ", text)
    candidates: list[str] = []
    for match in _PHONE_TOKEN_RE.findall(scrubbed):
        digits_only = re.sub(r"\D", "", match)
        # Skip tiny numbers (like "10 am" or "2027" year) — focus on phone-length sequences >= 7 digits
        if len(digits_only) >= 7:
            candidates.append(match.strip())
    return candidates


def reject_message_for_lang(lang: str, detail: str = "") -> str:
    """Return a concise polite rejection message for an invalid phone number."""
    code = (lang or "en").strip().lower()
    if code == "hi":
        return (
            "कृपया एक सही 10 अंकों का भारतीय मोबाइल नंबर (6, 7, 8 या 9 से शुरू होने वाला) बताएँ। "
            "जैसे 12345678910, 0000000000, 1111111111 या गलत टेक्स्ट मान्य नहीं है।"
        )
    if code == "hinglish":
        return (
            "Please ek valid 10-digit Indian mobile number (6, 7, 8 ya 9 se start hone wala) bhejein. "
            "12345678910, 0000000000, 1111111111 ya invalid text accepted nahi hai."
        )
    base = (
        "Please share a valid 10-digit Indian mobile number starting with 6, 7, 8, or 9 "
        "(dummy or incomplete numbers like 12345678910, 0000000000, 1111111111, or non-numeric text are not accepted)."
    )
    return base
