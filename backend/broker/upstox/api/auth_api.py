import json
import logging

import httpx

from backend.utils.httpx_client import get_httpx_client

logger = logging.getLogger(__name__)

TOTP_TOKEN_URL = "https://api.upstox.com/v2/totp-login/authorization/token"
PROFILE_URL = "https://api.upstox.com/v2/user/profile"


def _error_message(response) -> str:
    """Best-effort broker error text; callers must redact before logging."""
    try:
        payload = response.json()
    except Exception:
        return f"Upstox authentication failed (HTTP {response.status_code})"
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if isinstance(errors, list) and errors:
        messages = [
            str(err.get("message") or err.get("errorCode") or "Unknown error")
            for err in errors
            if isinstance(err, dict)
        ]
        if messages:
            return "Upstox API Error: " + "; ".join(messages)
    return f"Upstox authentication failed (HTTP {response.status_code})"


def request_totp_token(client, api_key: str, pin: str, totp: str) -> dict:
    """One TOTP token request. Returns a dict, never logs credentials.

    Keys: access_token, broker_user_id, error, status_code, retryable.
    Retryable is true only for network errors, HTTP 429, and HTTP 5xx;
    credential rejections (other 4xx) must not be retried.
    """
    try:
        response = client.post(
            TOTP_TOKEN_URL,
            headers={
                "accept": "application/json",
                "Content-Type": "application/json",
                "x-api-key": api_key,
            },
            json={"totp": totp, "pin": pin},
        )
    except httpx.RequestError as exc:
        return {
            "access_token": None,
            "broker_user_id": None,
            "error": f"HTTP request error: {type(exc).__name__}",
            "status_code": None,
            "retryable": True,
        }

    status_code = response.status_code
    if status_code == 200:
        try:
            payload = response.json()
        except Exception:
            payload = {}
        access_token = payload.get("access_token") if isinstance(payload, dict) else None
        if access_token:
            return {
                "access_token": access_token,
                "broker_user_id": payload.get("user_id"),
                "error": None,
                "status_code": status_code,
                "retryable": False,
            }
        return {
            "access_token": None,
            "broker_user_id": None,
            "error": "Authentication succeeded but no access token returned.",
            "status_code": status_code,
            "retryable": True,
        }

    return {
        "access_token": None,
        "broker_user_id": None,
        "error": _error_message(response),
        "status_code": status_code,
        "retryable": status_code == 429 or status_code >= 500,
    }


def verify_access_token(client, access_token: str) -> dict:
    """Read-only profile check for a freshly issued token. Places no orders."""
    try:
        response = client.get(
            PROFILE_URL,
            headers={
                "accept": "application/json",
                "Authorization": f"Bearer {access_token}",
            },
        )
    except httpx.RequestError as exc:
        return {
            "ok": False,
            "error": f"HTTP request error: {type(exc).__name__}",
            "status_code": None,
        }
    if response.status_code == 200:
        return {"ok": True, "error": None, "status_code": 200}
    return {
        "ok": False,
        "error": _error_message(response),
        "status_code": response.status_code,
    }


def authenticate_broker(code: str, config: dict) -> tuple[str | None, str | None]:
    """Exchange OAuth authorization code for an Upstox access token.
    config: {"api_key", "api_secret", "redirect_url"}
    Returns: (access_token, error_message)
    """
    try:
        api_key = config.get("api_key")
        api_secret = config.get("api_secret")
        redirect_url = config.get("redirect_url")

        if not all([api_key, api_secret, redirect_url]):
            return None, "Missing broker API credentials in configuration."

        url = "https://api.upstox.com/v2/login/authorization/token"
        data = {
            "code": code,
            "client_id": api_key,
            "client_secret": api_secret,
            "redirect_uri": redirect_url,
            "grant_type": "authorization_code",
        }

        client = get_httpx_client()
        response = client.post(url, data=data)

        if response.status_code == 200:
            response_data = response.json()
            access_token = response_data.get("access_token")
            if access_token:
                logger.info("Successfully authenticated with Upstox")
                return access_token, None
            else:
                return None, "Authentication succeeded but no access token returned."
        else:
            try:
                error_detail = response.json()
                errors = error_detail.get("errors", [])
                detailed_message = "; ".join(
                    [err.get("message", "Unknown error") for err in errors]
                )
                return None, f"Upstox API Error: {detailed_message}"
            except json.JSONDecodeError:
                return None, f"Upstox authentication failed (HTTP {response.status_code})"

    except httpx.RequestError as e:
        logger.exception("HTTP request error during Upstox authentication")
        return None, f"HTTP request error: {e}"
    except Exception:
        logger.exception("Unexpected error during Upstox authentication")
        return None, "Unexpected error during authentication."
