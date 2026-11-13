import httpx

from backend.utils.outbound_proxy import quotaguard_proxy_url

_client: httpx.Client | None = None


def get_httpx_client() -> httpx.Client:
    global _client
    if _client is None:
        # Opt in explicitly. QUOTAGUARDSTATIC_URL is not copied to HTTP_PROXY,
        # so downloads and other clients keep Render's normal egress.
        proxy = quotaguard_proxy_url()
        _client = httpx.Client(
            timeout=30.0,
            follow_redirects=True,
            **({"proxy": proxy} if proxy else {}),
        )
    return _client


def close_httpx_client():
    global _client
    if _client is not None:
        _client.close()
        _client = None
