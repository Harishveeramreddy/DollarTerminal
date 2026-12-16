"""Small helpers for keeping credentials out of logs and alerts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

SENSITIVE_PARAM_NAMES = {
    "access_token",
    "api_key",
    "api_secret",
    "auth_code",
    "authorization",
    "code",
    "password",
    "pin",
    "request_token",
    "state",
    "token",
    "tokenid",
    "totp",
}


def redact_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """Return query/form params with credential-bearing values redacted."""
    redacted: dict[str, Any] = {}
    for key, value in params.items():
        if key.lower() in SENSITIVE_PARAM_NAMES:
            redacted[key] = "[REDACTED]" if value else value
        else:
            redacted[key] = value
    return redacted


def redact_secrets(text: str, secrets: Iterable[str | None]) -> str:
    """Remove exact secret values from an error/log string."""
    cleaned = text
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned
