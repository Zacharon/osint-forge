"""Redaction for traces and receipts: no contact data, no long free text."""

from __future__ import annotations

from typing import Any

from osint_forge.governance.pii_sanitizer import EMAIL_PATTERN, PHONE_PATTERN

MAX_TRACE_STRING = 160


def redact(value: Any, *, max_len: int = MAX_TRACE_STRING) -> Any:
    if isinstance(value, str):
        text = EMAIL_PATTERN.sub("[REDACTED:email]", value)
        text = PHONE_PATTERN.sub("[REDACTED:phone]", text)
        if len(text) > max_len:
            text = text[:max_len] + "...[TRUNCATED]"
        return text
    if isinstance(value, dict):
        return {str(k): redact(v, max_len=max_len) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, max_len=max_len) for v in value]
    return value
