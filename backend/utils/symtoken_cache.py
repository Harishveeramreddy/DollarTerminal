"""
Redis-backed master contract cache.

The ``symtoken`` table is global and wiped on each master-contract download.
We mirror it into Redis so that:

- **App restart** does NOT re-read 122k rows from PostgreSQL — the in-memory
  lookup dicts are hydrated from Redis in seconds.
- **Redis restart** (cold) is recovered automatically: the loader falls back
  to PostgreSQL and repopulates Redis.
- **Master-contract download** rewrites Redis after the DB bulk-insert so
  the caches stay in sync.

One compressed blob holds the raw rows. The five lookup dicts are rebuilt in
process memory on load. Expanding those rows into five Redis hashes (~400k
fields) overflows a small ``maxmemory`` and Redis then rejects ``HSET`` with
``command not allowed when used memory > 'maxmemory'``.

===========================  ==========================================
Redis key                    Value
===========================  ==========================================
symtoken:rows                zlib + base64 JSON rows
symtoken:ready               JSON sentinel {rows, bytes, ts}
===========================  ==========================================
"""

from __future__ import annotations

import base64
import json
import logging
import time
import zlib
from typing import Iterable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine, AsyncSession

from backend.config import get_settings
from backend.utils.redis_client import (
    cache_delete,
    cache_exists,
    cache_get_text,
    cache_set_json,
    cache_set_text,
)

logger = logging.getLogger(__name__)

SEP = "||"

KEY_READY = "symtoken:ready"
KEY_ROWS = "symtoken:rows"

# Previous layout: five hashes, ~100k fields each. Deleted on clear/warm so a
# full instance can accept the compact blob.
LEGACY_HASH_KEYS = (
    "symtoken:tok2sym",
    "symtoken:tok2symex",
    "symtoken:symex2tok",
    "symtoken:symex2brsym",
    "symtoken:brsymex2sym",
)


def _encode_pair(a: str, b: str) -> str:
    return f"{a}{SEP}{b}"


def _decode_pair(s: str) -> tuple[str, str]:
    a, _, b = s.partition(SEP)
    return a, b


def _session_factory():
    settings = get_settings()
    engine = create_async_engine(settings.database_url, echo=False)
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False), engine


def _pack_rows(rows: Iterable[tuple[str, str, str, str]]) -> str:
    """zlib + base64 JSON. One Redis string instead of five expanded hashes."""
    raw = json.dumps(list(rows), separators=(",", ":")).encode()
    return base64.b64encode(zlib.compress(raw, level=6)).decode("ascii")


def _unpack_rows(payload: str) -> list[tuple[str, str, str, str]]:
    data = json.loads(zlib.decompress(base64.b64decode(payload)))
    return [tuple(row) for row in data]


def _empty_memory_dicts() -> tuple[
    dict[str, str],
    dict[str, tuple[str, str]],
    dict[tuple[str, str], str],
    dict[tuple[str, str], str],
    dict[tuple[str, str], str],
]:
    return {}, {}, {}, {}, {}


async def is_ready() -> bool:
    """Return True if Redis holds the compressed master-contract blob.

    The ready sentinel is not enough: an older warm could set it after Redis
    rejected the last hash. The blob is the actual cache.
    """
    return await cache_exists(KEY_ROWS)


async def clear() -> None:
    """Remove the master-contract blob, sentinel, and any legacy hashes."""
    await cache_delete(KEY_ROWS, KEY_READY, *LEGACY_HASH_KEYS)


async def _fetch_rows_from_db() -> list[tuple[str, str, str, str]]:
    """Fetch (token, symbol, exchange, brsymbol) rows from PostgreSQL."""
    factory, engine = _session_factory()
    try:
        async with factory() as session:
            result = await session.execute(
                text("SELECT token, symbol, exchange, brsymbol FROM symtoken")
            )
            return [(r[0], r[1], r[2], r[3]) for r in result.fetchall()]
    finally:
        await engine.dispose()


def _build_hash_dicts(
    rows: Iterable[tuple[str, str, str, str]],
) -> tuple[dict[str, str], dict[str, str], dict[str, str], dict[str, str], dict[str, str]]:
    tok2sym: dict[str, str] = {}
    tok2symex: dict[str, str] = {}
    symex2tok: dict[str, str] = {}
    symex2brsym: dict[str, str] = {}
    brsymex2sym: dict[str, str] = {}

    for token, symbol, exchange, brsymbol in rows:
        if token is None or symbol is None or exchange is None:
            continue
        symex = _encode_pair(symbol, exchange)
        tok2sym[token] = symbol
        tok2symex[token] = symex
        symex2tok[symex] = token
        if brsymbol:
            symex2brsym[symex] = brsymbol
            brsymex2sym[_encode_pair(brsymbol, exchange)] = symbol
        # Numeric token reverse mapping (for Zerodha "12345::::67890" -> "12345")
        if "::::" in token:
            numeric_part = token.split("::::")[0]
            tok2symex[numeric_part] = symex

    return tok2sym, tok2symex, symex2tok, symex2brsym, brsymex2sym


def memory_dicts_from_rows(
    rows: Iterable[tuple[str, str, str, str]],
) -> tuple[
    dict[str, str],
    dict[str, tuple[str, str]],
    dict[tuple[str, str], str],
    dict[tuple[str, str], str],
    dict[tuple[str, str], str],
]:
    """Build the five in-memory lookup dicts (tuple keys) from DB rows."""
    tok2sym, tok2symex_s, symex2tok_s, symex2brsym_s, brsymex2sym_s = _build_hash_dicts(rows)
    return (
        tok2sym,
        {tok: _decode_pair(v) for tok, v in tok2symex_s.items()},
        {_decode_pair(k): v for k, v in symex2tok_s.items()},
        {_decode_pair(k): v for k, v in symex2brsym_s.items()},
        {_decode_pair(k): v for k, v in brsymex2sym_s.items()},
    )


async def load_from_db() -> tuple[
    dict[str, str],
    dict[str, tuple[str, str]],
    dict[tuple[str, str], str],
    dict[tuple[str, str], str],
    dict[tuple[str, str], str],
]:
    """Hydrate in-memory lookup dicts directly from PostgreSQL (skips Redis)."""
    rows = await _fetch_rows_from_db()
    return memory_dicts_from_rows(rows)


async def warm_from_db() -> int:
    """Read the full symtoken table and populate Redis.

    Called when the cache is cold (first startup, Redis flushed) or right
    after a master-contract download. Returns the number of DB rows written.
    """
    rows = await _fetch_rows_from_db()
    if not rows:
        logger.warning("symtoken table is empty — nothing to warm into Redis")
        await clear()
        return 0

    payload = _pack_rows(rows)
    # Drop the old five-hash layout first. Those keys are what filled maxmemory;
    # the compact blob is written only after that space is free.
    await clear()
    if not await cache_set_text(KEY_ROWS, payload, ttl_seconds=0):
        logger.error(
            "symtoken cache warm failed: Redis rejected %d rows (%d bytes compressed). "
            "Ready sentinel was not set.",
            len(rows),
            len(payload),
        )
        return 0

    await cache_set_json(
        KEY_READY,
        {"rows": len(rows), "bytes": len(payload), "ts": int(time.time())},
        ttl_seconds=0,
    )

    logger.info(
        "symtoken cache warmed into Redis: %d rows, %d bytes compressed",
        len(rows),
        len(payload),
    )
    return len(rows)


async def load_into_memory_dicts() -> tuple[
    dict[str, str],
    dict[str, tuple[str, str]],
    dict[tuple[str, str], str],
    dict[tuple[str, str], str],
    dict[tuple[str, str], str],
]:
    """Hydrate the five in-memory lookup dicts used by ``order_data`` from Redis.

    Returns (tok2sym, tok2symex, symex2tok, symex2brsym, brsymex2sym) where
    the second dict's values are ``(symbol, exchange)`` tuples.
    Returns all-empty dicts if Redis is empty / unreachable.
    """
    payload = await cache_get_text(KEY_ROWS)
    if not payload:
        return _empty_memory_dicts()
    try:
        return memory_dicts_from_rows(_unpack_rows(payload))
    except Exception:
        logger.exception("symtoken blob in Redis could not be decoded — dropping it")
        await cache_delete(KEY_ROWS, KEY_READY)
        return _empty_memory_dicts()
