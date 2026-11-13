"""Route broker HTTP and WebSocket traffic through QuotaGuard Static IP.

Render documents QuotaGuard as a selective outbound proxy. Setting
``QUOTAGUARDSTATIC_URL`` does not move every connection. Only clients that
are given the URL egress through QuotaGuard's load-balanced pair of static
IPs. Postgres, Redis, and other traffic keep Render's normal path.

The shared broker httpx client and the broker market-data WebSockets opt in.
The URL comes from the QuotaGuard Outbound Proxy Setup page, for example:

    http://username:password@host:9293

See https://render.com/docs/quotaguard
and https://www.quotaguard.com/docs/platforms/render/render-integration/
"""

from __future__ import annotations

import os
import re
from urllib.parse import unquote, urlparse

import httpx

_EGRESS_CHECK_URL = "https://ip.quotaguard.com"
_USERINFO_RE = re.compile(r"://[^/\s:@]+:[^/\s@]+@")
_PROXY_SCHEMES = {"http", "https"}


class QuotaGuardConfigError(RuntimeError):
    """``QUOTAGUARDSTATIC_URL`` is present but not a usable proxy URL."""


def _valid_proxy_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in _PROXY_SCHEMES and bool(parsed.hostname) and parsed.port is not None


def activate_quotaguard(url: str | None = None) -> str | None:
    """Remember the QuotaGuard URL for clients that opt in.

    Returns the proxy URL when static-IP routing is on, otherwise ``None``.
    Does not set ``HTTP_PROXY`` / ``HTTPS_PROXY``. Render's guide keeps
    unrelated traffic on the normal path, and those variables would send
    every HTTP client through the proxy.
    """
    chosen = (url or os.environ.get("QUOTAGUARDSTATIC_URL") or "").strip()
    if not chosen:
        return None
    if not _valid_proxy_url(chosen):
        raise QuotaGuardConfigError(
            "QUOTAGUARDSTATIC_URL must be the proxy URL from the QuotaGuard "
            "Outbound Proxy Setup page, like http://username:password@host:9293"
        )
    os.environ["QUOTAGUARDSTATIC_URL"] = chosen
    return chosen


def quotaguard_proxy_url() -> str | None:
    """Proxy URL for an opted-in client, or ``None`` when QuotaGuard is off."""
    url = (os.environ.get("QUOTAGUARDSTATIC_URL") or "").strip()
    if not url or not _valid_proxy_url(url):
        return None
    return url


def proxy_endpoint_label() -> str | None:
    """``host:port`` safe to write to logs. Credentials are omitted."""
    url = quotaguard_proxy_url()
    if not url:
        return None
    parsed = urlparse(url)
    return f"{parsed.hostname}:{parsed.port}"


def websocket_proxy_options() -> dict:
    """Keyword args for ``websocket.WebSocketApp.run_forever``.

    Empty when QuotaGuard is off, so local sockets connect directly.
    """
    url = quotaguard_proxy_url()
    if not url:
        return {}
    parsed = urlparse(url)
    # QuotaGuard's proxy speaks HTTP CONNECT on the published port. https://
    # in the setup URL still names that same proxy, which then tunnels TLS
    # to the broker. websocket-client selects the hop with proxy_type "http".
    options: dict = {
        "http_proxy_host": parsed.hostname,
        "http_proxy_port": parsed.port,
        "proxy_type": "http",
    }
    if parsed.username is not None:
        options["http_proxy_auth"] = (
            unquote(parsed.username),
            unquote(parsed.password or ""),
        )
    return options


def read_egress_ip(timeout: float = 10.0) -> str:
    """Ask QuotaGuard which static IP this process is using right now.

    QuotaGuard assigns two addresses and may answer with either one.
    Whitelist both addresses from the QuotaGuard dashboard.
    """
    proxy = quotaguard_proxy_url()
    if not proxy:
        raise QuotaGuardConfigError("QuotaGuard proxy is not configured")
    with httpx.Client(proxy=proxy, timeout=timeout, follow_redirects=True) as client:
        response = client.get(_EGRESS_CHECK_URL)
        response.raise_for_status()
    # https://ip.quotaguard.com returns {"ip":"x.x.x.x"}. A check shows one
    # of the two static addresses; the broker allow-list needs both.
    ip = ""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        ip = str(payload.get("ip") or "").strip()
    if not ip and response.text.strip():
        ip = response.text.strip().splitlines()[0].strip()
    if not ip:
        raise QuotaGuardConfigError("QuotaGuard returned an empty egress IP")
    return ip[:80]


def public_proxy_error(exc: BaseException) -> str:
    """Exception text with proxy userinfo removed, safe for logs."""
    text = _USERINFO_RE.sub("://[REDACTED]@", f"{type(exc).__name__}: {exc}")
    return text[:300]
