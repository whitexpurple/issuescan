"""Compact signatures for feedback-driven, phrase-pattern learning."""

import hashlib
import json
import re
import unicodedata


def normalize_phrase(phrase):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(phrase)).casefold()).strip()


def match_signature(phrases):
    normalized = sorted({normalize_phrase(phrase) for phrase in phrases if normalize_phrase(phrase)})
    if not normalized:
        return ""
    payload = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
