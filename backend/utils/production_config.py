"""Production configuration validation.

Kept dependency-free so it can be unit-tested without importing the full
application settings stack. Error messages name the offending setting only;
they never echo its value.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlparse

_PLACEHOLDER_MARKERS = (
    "change-me",
    "changeme",
    "example",
    "placeholder",
    "replace-me",
    "your-",
    "your_",
)
_PLACEHOLDER_VALUES = {
    "password",
    "secret",
    "test",
    "dev",
    "development",
}


def _is_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return lowered in _PLACEHOLDER_VALUES or any(
        marker in lowered for marker in _PLACEHOLDER_MARKERS
    )


def validate_production_config(values: Mapping[str, Any]) -> list[str]:
    """Return production config errors (empty list when valid/not production)."""
    app_env = str(values.get("app_env") or "development").strip().lower()
    if app_env not in {"prod", "production"}:
        return []

    errors: list[str] = []
    for field, env_name in (
        ("app_secret_key", "APP_SECRET_KEY"),
        ("encryption_pepper", "ENCRYPTION_PEPPER"),
    ):
        value = str(values.get(field) or "").strip()
        if not value:
            errors.append(f"{env_name} must be set in production")
        elif _is_placeholder(value):
            errors.append(f"{env_name} must not be a placeholder in production")
        elif len(value) < 16:
            errors.append(f"{env_name} must be at least 16 characters in production")

    database_url = str(values.get("database_url") or "").strip()
    if not database_url:
        errors.append("DATABASE_URL must be set in production")
    elif _is_placeholder(database_url):
        errors.append("DATABASE_URL must not be a placeholder in production")
    else:
        host = (urlparse(database_url).hostname or "").lower()
        if host in {"localhost", "127.0.0.1", "::1"}:
            errors.append(
                "DATABASE_URL must not point at a local/default database in production"
            )

    return errors
