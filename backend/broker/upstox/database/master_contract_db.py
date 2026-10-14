"""
Upstox master contract download and symbol table population.

Runs in a background thread. Uses asyncio.run() with a dedicated async engine
(separate from the main app's engine) to avoid event loop conflicts.
"""

import asyncio
import gzip
import json
import logging
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pandas as pd
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

logger = logging.getLogger(__name__)

# Writable on Render, where the app user cannot create directories under /app.
TMP_DIR = Path(tempfile.gettempdir()) / "openbull"


def _build_isolated_engine_and_session():
    """Create a fresh engine + sessionmaker for use under asyncio.run().

    The download path runs in a background thread and spins up a temporary
    event loop via asyncio.run(); asyncpg connections can't cross loops, so
    the shared app engine can't be reused here. Caller MUST dispose the
    engine after use to release pooled connections.
    """
    from backend.config import get_settings
    engine = create_async_engine(get_settings().database_url, echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


def _download_and_unzip(url: str, gz_path: str, json_path: str):
    """Download gzipped JSON from Upstox and decompress."""
    logger.info("Downloading Upstox master contract from %s", url)
    response = httpx.get(url, timeout=60, follow_redirects=True)
    response.raise_for_status()
    with open(gz_path, "wb") as f:
        f.write(response.content)
    logger.info("Decompressing JSON file")
    with gzip.open(gz_path, "rb") as f_in:
        with open(json_path, "wb") as f_out:
            shutil.copyfileobj(f_in, f_out)


def _reformat_symbol(row):
    symbol = row["symbol"]
    instrument_type = row["instrumenttype"]

    if instrument_type == "FUT":
        parts = symbol.split(" ")
        if len(parts) == 5:
            symbol = parts[0] + parts[2] + parts[3] + parts[4] + parts[1]
    elif instrument_type in ["CE", "PE"]:
        parts = symbol.split(" ")
        if len(parts) == 6:
            symbol = parts[0] + parts[3] + parts[4] + parts[5] + parts[1] + parts[2]

    return symbol


def _process_json(path: str) -> pd.DataFrame:
    """Process Upstox JSON file into a DataFrame matching symtoken schema."""
    logger.info("Processing Upstox master contract data")
    df = pd.read_json(path)

    exchange_map = {
        "NSE_EQ": "NSE",
        "NSE_FO": "NFO",
        "NCD_FO": "CDS",
        "NSE_INDEX": "NSE_INDEX",
        "BSE_INDEX": "BSE_INDEX",
        "BSE_EQ": "BSE",
        "BSE_FO": "BFO",
        "BCD_FO": "BCD",
        "MCX_FO": "MCX",
        "GLOBAL_INDEX": "GLOBAL_INDEX",
        "GLOBAL_INDICATOR": "GLOBAL_INDICATOR",
    }
    # Drop unsupported segments (NSE_COM, etc.) — exchange is NOT NULL
    df = df[df["segment"].isin(exchange_map)]
    segment_copy = df["segment"].copy()
    df["segment"] = df["segment"].map(exchange_map)
    df["expiry"] = pd.to_datetime(df["expiry"], unit="ms").dt.strftime("%d-%b-%y").str.upper()

    df = df[
        [
            "instrument_key",
            "trading_symbol",
            "name",
            "expiry",
            "strike_price",
            "lot_size",
            "instrument_type",
            "segment",
            "tick_size",
        ]
    ].rename(
        columns={
            "instrument_key": "token",
            "trading_symbol": "symbol",
            "name": "name",
            "expiry": "expiry",
            "strike_price": "strike",
            "lot_size": "lotsize",
            "instrument_type": "instrumenttype",
            "segment": "exchange",
            "tick_size": "tick_size",
        }
    )

    # Upstox returns tick_size in paisa, convert to rupees
    df["tick_size"] = df["tick_size"] / 100

    df["brsymbol"] = df["symbol"]
    df["symbol"] = df.apply(_reformat_symbol, axis=1)
    df["brexchange"] = segment_copy

    # NSE Index symbol mapping
    df["symbol"] = df["symbol"].replace({
        "NIFTY 50": "NIFTY",
        "NIFTY NEXT 50": "NIFTYNXT50",
        "NIFTY FIN SERVICE": "FINNIFTY",
        "NIFTY BANK": "BANKNIFTY",
        "NIFTY MID SELECT": "MIDCPNIFTY",
        "INDIA VIX": "INDIAVIX",
        "NIFTY 100": "NIFTY100",
        "NIFTY 200": "NIFTY200",
        "NIFTY 500": "NIFTY500",
        "NIFTY AUTO": "NIFTYAUTO",
        "NIFTY ENERGY": "NIFTYENERGY",
        "NIFTY FMCG": "NIFTYFMCG",
        "NIFTY IT": "NIFTYIT",
        "NIFTY MEDIA": "NIFTYMEDIA",
        "NIFTY METAL": "NIFTYMETAL",
        "NIFTY PHARMA": "NIFTYPHARMA",
        "NIFTY PSU BANK": "NIFTYPSUBANK",
        "NIFTY PVT BANK": "NIFTYPVTBANK",
        "NIFTY REALTY": "NIFTYREALTY",
        "NIFTY INFRA": "NIFTYINFRA",
        "NIFTY COMMODITIES": "NIFTYCOMMODITIES",
        "NIFTY CONSUMPTION": "NIFTYCONSUMPTION",
        "NIFTY CPSE": "NIFTYCPSE",
        "NIFTY MIDCAP 50": "NIFTYMIDCAP50",
        "NIFTY MIDCAP 100": "NIFTYMIDCAP100",
        "NIFTY MIDCAP 150": "NIFTYMIDCAP150",
        "NIFTY SMLCAP 50": "NIFTYSMLCAP50",
        "NIFTY SMLCAP 100": "NIFTYSMLCAP100",
        "NIFTY SMLCAP 250": "NIFTYSMLCAP250",
        "NIFTY SERV SECTOR": "NIFTYSERVSECTOR",
        "NIFTY MNC": "NIFTYMNC",
        "NIFTY PSE": "NIFTYPSE",
        "NIFTY ALPHA 50": "NIFTYALPHA50",
        "NIFTY DIV OPPS 50": "NIFTYDIVOPPS50",
        "NIFTY GROWSECT 15": "NIFTYGROWSECT15",
        "NIFTY MID LIQ 15": "NIFTYMIDLIQ15",
        "NIFTY MIDSML 400": "NIFTYMIDSML400",
        "NIFTY100 EQL WGT": "NIFTY100EQLWGT",
        "NIFTY100 LIQ 15": "NIFTY100LIQ15",
        "NIFTY100 LOWVOL30": "NIFTY100LOWVOL30",
        "NIFTY100 QUALTY30": "NIFTY100QUALTY30",
        "NIFTY200 QUALTY30": "NIFTY200QUALTY30",
        "NIFTY50 EQL WGT": "NIFTY50EQLWGT",
        "NIFTY50 VALUE 20": "NIFTY50VALUE20",
        "NIFTY GS 10YR": "NIFTYGS10YR",
        "NIFTY GS 10YR CLN": "NIFTYGS10YRCLN",
        "NIFTY GS 11 15YR": "NIFTYGS1115YR",
        "NIFTY GS 15YRPLUS": "NIFTYGS15YRPLUS",
        "NIFTY GS 4 8YR": "NIFTYGS48YR",
        "NIFTY GS 8 13YR": "NIFTYGS813YR",
        "NIFTY GS COMPSITE": "NIFTYGSCOMPSITE",
        "NIFTY50 DIV POINT": "NIFTY50DIVPOINT",
        "NIFTY50 PR 1X INV": "NIFTY50PR1XINV",
        "NIFTY50 PR 2X LEV": "NIFTY50PR2XLEV",
        "NIFTY50 TR 1X INV": "NIFTY50TR1XINV",
        "NIFTY50 TR 2X LEV": "NIFTY50TR2XLEV",
        "HANGSENG BEES NAV": "HANGSENGBEESNAV",
    })

    # Global Index symbol mapping (only GLOBAL_INDEX rows)
    gbl_idx_mask = df["exchange"] == "GLOBAL_INDEX"
    df.loc[gbl_idx_mask, "symbol"] = df.loc[gbl_idx_mask, "symbol"].replace({
        "^HSI": "HANGSENG",
        "^DJI": "DOWJONES",
        "^FTSE": "FTSE100",
        "^GSPC": "SP500",
        "GIFT NIFTY": "GIFTNIFTY",
        "^GDAXI": "DAX",
        "IXIX": "USTECH100",
        "^FCHI": "CAC40",
        "DOW FUTURES": "DOWFUTURES",
        "^N225": "NIKKEI225",
    })

    # BSE Index symbol mapping (only BSE_INDEX rows)
    bse_idx_mask = df["exchange"] == "BSE_INDEX"
    df.loc[bse_idx_mask, "symbol"] = df.loc[bse_idx_mask, "symbol"].replace({
        "SNSX50": "SENSEX50",
        "SNXT50": "BSESENSEXNEXT50",
        "MID150": "BSE150MIDCAPINDEX",
        "LMI250": "BSE250LARGEMIDCAPINDEX",
        "MSL400": "BSE400MIDSMALLCAPINDEX",
        "AUTO": "BSEAUTO",
        "BSE CG": "BSECAPITALGOODS",
        "CARBON": "BSECARBONEX",
        "BSE CD": "BSECONSUMERDURABLES",
        "CPSE": "BSECPSE",
        "DOL100": "BSEDOLLEX100",
        "DOL200": "BSEDOLLEX200",
        "DOL30": "BSEDOLLEX30",
        "ENERGY": "BSEENERGY",
        "BSEFMC": "BSEFASTMOVINGCONSUMERGOODS",
        "FINSER": "BSEFINANCIALSERVICES",
        "GREENX": "BSEGREENEX",
        "BSE HC": "BSEHEALTHCARE",
        "INFRA": "BSEINDIAINFRASTRUCTUREINDEX",
        "INDSTR": "BSEINDUSTRIALS",
        "BSE IT": "BSEINFORMATIONTECHNOLOGY",
        "BSEIPO": "BSEIPO",
        "LRGCAP": "BSELARGECAP",
        "METAL": "BSEMETAL",
        "MIDCAP": "BSEMIDCAP",
        "MIDSEL": "BSEMIDCAPSELECTINDEX",
        "OILGAS": "BSEOIL&GAS",
        "POWER": "BSEPOWER",
        "BSEPSU": "BSEPSU",
        "REALTY": "BSEREALTY",
        "SMLCAP": "BSESMALLCAP",
        "SMLSEL": "BSESMALLCAPSELECTINDEX",
        "SMEIPO": "BSESMEIPO",
        "TECK": "BSETECK",
        "TELCOM": "BSETELECOM",
    })

    return df


def _cleanup_temp(gz_path: str, json_path: str):
    for path in (gz_path, json_path):
        try:
            if os.path.exists(path):
                os.remove(path)
                logger.info("Deleted temporary file %s", path)
        except Exception as e:
            logger.error("Error deleting temp file %s: %s", path, e)


_EXCHANGE_MAP = {
    "NSE_EQ": "NSE",
    "NSE_FO": "NFO",
    "NCD_FO": "CDS",
    "NSE_INDEX": "NSE_INDEX",
    "BSE_INDEX": "BSE_INDEX",
    "BSE_EQ": "BSE",
    "BSE_FO": "BFO",
    "BCD_FO": "BCD",
    "MCX_FO": "MCX",
    "GLOBAL_INDEX": "GLOBAL_INDEX",
    "GLOBAL_INDICATOR": "GLOBAL_INDICATOR",
}

_INSERT_SQL = (
    "INSERT INTO symtoken_load (symbol, brsymbol, name, exchange, brexchange, "
    "token, expiry, strike, lotsize, instrumenttype, tick_size) "
    "VALUES (:symbol, :brsymbol, :name, :exchange, :brexchange, "
    ":token, :expiry, :strike, :lotsize, :instrumenttype, :tick_size)"
)

_LOAD_TABLE_SQL = """
CREATE TABLE symtoken_load (
    id SERIAL PRIMARY KEY,
    symbol VARCHAR(100) NOT NULL,
    brsymbol VARCHAR(100) NOT NULL,
    name VARCHAR(100),
    exchange VARCHAR(20) NOT NULL,
    brexchange VARCHAR(20),
    token VARCHAR(50),
    expiry VARCHAR(20),
    strike DOUBLE PRECISION,
    lotsize INTEGER,
    instrumenttype VARCHAR(20),
    tick_size DOUBLE PRECISION
)
"""


def _iter_json_array(path: str):
    """Yield objects from a top-level JSON array without loading the file."""
    decoder = json.JSONDecoder()
    with open(path, "r", encoding="utf-8") as handle:
        buf = ""
        started = False
        while True:
            chunk = handle.read(1 << 20)
            if not chunk and not buf:
                return
            buf += chunk
            if not started:
                bracket = buf.find("[")
                if bracket < 0:
                    if not chunk:
                        return
                    buf = buf[-1:]
                    continue
                buf = buf[bracket + 1:]
                started = True
            idx = 0
            while True:
                while idx < len(buf) and buf[idx] in " \r\n\t,":
                    idx += 1
                if idx >= len(buf):
                    buf = ""
                    break
                if buf[idx] == "]":
                    return
                try:
                    obj, end = decoder.raw_decode(buf, idx)
                except json.JSONDecodeError:
                    buf = buf[idx:]
                    if not chunk:
                        rest = buf.strip()
                        if rest and rest != "]":
                            raise ValueError("Upstox master JSON ended early")
                        return
                    break
                yield obj
                idx = end
            if not chunk:
                return


def _format_expiry(raw) -> str | None:
    if raw is None or raw == "":
        return None
    try:
        ms = int(raw)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%d-%b-%y").upper()


def _num(raw, *, divide: float = 1):
    if raw is None or raw == "":
        return None
    try:
        value = float(raw) / divide
    except (TypeError, ValueError):
        return None
    return value


_INDEX_ALIASES = {
    "NIFTY 50": "NIFTY",
    "NIFTY NEXT 50": "NIFTYNXT50",
    "NIFTY FIN SERVICE": "FINNIFTY",
    "NIFTY BANK": "BANKNIFTY",
    "NIFTY MID SELECT": "MIDCPNIFTY",
    "INDIA VIX": "INDIAVIX",
    "NIFTY 100": "NIFTY100",
    "NIFTY 200": "NIFTY200",
    "NIFTY 500": "NIFTY500",
}

_GLOBAL_INDEX_ALIASES = {
    "^HSI": "HANGSENG",
    "^DJI": "DOWJONES",
    "^FTSE": "FTSE100",
    "^GSPC": "SP500",
    "GIFT NIFTY": "GIFTNIFTY",
    "^GDAXI": "DAX",
    "^N225": "NIKKEI225",
}

_BSE_INDEX_ALIASES = {
    "SNSX50": "SENSEX50",
    "SENSEX": "SENSEX",
}


# Index plus its futures and options. Checked longest-first so BANKNIFTY is
# not treated as a NIFTY contract.
_KEPT_UNDERLYINGS = ("BANKNIFTY", "NIFTY", "SENSEX")


def _kept_underlying(symbol: str) -> bool:
    """True for NIFTY, BANKNIFTY, SENSEX and their FUT/CE/PE contracts."""
    if symbol in _KEPT_UNDERLYINGS:
        return True
    for base in _KEPT_UNDERLYINGS:
        if not symbol.startswith(base):
            continue
        rest = symbol[len(base):]
        # Reformatted contract: DDMMMYY then FUT, or strike + CE/PE.
        if (
            len(rest) >= 9
            and rest[:2].isdigit()
            and rest[2:5].isalpha()
            and rest[5:7].isdigit()
            and (rest[7:] == "FUT" or rest.endswith(("CE", "PE")))
        ):
            return True
    return False


def _row_from_upstox(item: dict) -> dict | None:
    segment = item.get("segment")
    exchange = _EXCHANGE_MAP.get(segment)
    if not exchange:
        return None
    trading_symbol = str(item.get("trading_symbol") or "").strip()
    instrument_type = str(item.get("instrument_type") or "").strip()
    if not trading_symbol:
        return None
    symbol = _reformat_symbol({"symbol": trading_symbol, "instrumenttype": instrument_type})
    symbol = _INDEX_ALIASES.get(symbol, symbol)
    if exchange == "GLOBAL_INDEX":
        symbol = _GLOBAL_INDEX_ALIASES.get(symbol, symbol)
    elif exchange == "BSE_INDEX":
        symbol = _BSE_INDEX_ALIASES.get(symbol, symbol)
    if not _kept_underlying(symbol):
        return None
    name = item.get("name")
    name = str(name).strip()[:100] if name else None
    lot = _num(item.get("lot_size"))
    return {
        "symbol": symbol[:100],
        "brsymbol": trading_symbol[:100],
        "name": name,
        "exchange": exchange,
        "brexchange": str(segment)[:20],
        "token": str(item.get("instrument_key") or "")[:50] or None,
        "expiry": _format_expiry(item.get("expiry")),
        "strike": _num(item.get("strike_price")),
        "lotsize": int(lot) if lot is not None else None,
        "instrumenttype": instrument_type[:20] or None,
        "tick_size": _num(item.get("tick_size"), divide=100),
    }


def master_contract_download() -> dict:
    """Download the Upstox instrument file and store Nifty, Bank Nifty, and Sensex.

    Upstox publishes one complete file, so the download is still the full
    market. Only those three indexes and their futures and options are
    written to ``symtoken``. Rows are streamed into a side table and swapped
    in at the end, so a killed download does not leave the live symbol table
    empty.
    """
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    url = "https://assets.upstox.com/market-quote/instruments/exchange/complete.json.gz"
    gz_path = str(TMP_DIR / "temp_upstox.json.gz")
    json_path = str(TMP_DIR / "upstox.json")

    try:
        _download_and_unzip(url, gz_path, json_path)

        async def _db_ops() -> int:
            engine, session_factory = _build_isolated_engine_and_session()
            inserted = 0
            try:
                async with session_factory() as session:
                    await session.execute(text("DROP TABLE IF EXISTS symtoken_load"))
                    await session.execute(text(_LOAD_TABLE_SQL))
                    await session.commit()
                    batch: list[dict] = []
                    for item in _iter_json_array(json_path):
                        row = _row_from_upstox(item)
                        if row is None:
                            continue
                        batch.append(row)
                        if len(batch) >= 1000:
                            await session.execute(text(_INSERT_SQL), batch)
                            await session.commit()
                            inserted += len(batch)
                            batch.clear()
                    if batch:
                        await session.execute(text(_INSERT_SQL), batch)
                        await session.commit()
                        inserted += len(batch)
                    if inserted == 0:
                        await session.execute(text("DROP TABLE IF EXISTS symtoken_load"))
                        await session.commit()
                        raise RuntimeError("No instruments parsed from Upstox master")
                    logger.info(
                        "Loaded %d Nifty, Bank Nifty, and Sensex instruments; swapping symbol table",
                        inserted,
                    )
                    async with session.begin():
                        await session.execute(text("DROP TABLE symtoken"))
                        await session.execute(text("ALTER TABLE symtoken_load RENAME TO symtoken"))
                        await session.execute(text(
                            "CREATE INDEX IF NOT EXISTS ix_symtoken_symbol ON symtoken (symbol)"
                        ))
                        await session.execute(text(
                            "CREATE INDEX IF NOT EXISTS ix_symtoken_brsymbol ON symtoken (brsymbol)"
                        ))
                        await session.execute(text(
                            "CREATE INDEX IF NOT EXISTS ix_symtoken_exchange ON symtoken (exchange)"
                        ))
                        await session.execute(text(
                            "CREATE INDEX IF NOT EXISTS ix_symtoken_token ON symtoken (token)"
                        ))
                        await session.execute(text(
                            "CREATE INDEX IF NOT EXISTS idx_symtoken_symbol_exchange "
                            "ON symtoken (symbol, exchange)"
                        ))
                        await session.execute(text(
                            "CREATE INDEX IF NOT EXISTS idx_symtoken_brsymbol_exchange "
                            "ON symtoken (brsymbol, exchange)"
                        ))
                return inserted
            finally:
                await engine.dispose()

        count = asyncio.run(_db_ops())
        _cleanup_temp(gz_path, json_path)

        # Mirror the freshly-inserted rows into Redis, then reload in-memory dicts
        async def _refresh_caches():
            from backend.utils import symtoken_cache
            from backend.broker.upstox.mapping.order_data import _load_symbol_cache
            await symtoken_cache.warm_from_db()
            await _load_symbol_cache()

        asyncio.run(_refresh_caches())

        logger.info("Upstox master contract download completed successfully")
        return {"status": "success", "message": "Upstox master contracts downloaded", "count": count}

    except Exception as e:
        logger.error("Upstox master contract download failed: %s", e)
        _cleanup_temp(gz_path, json_path)
        return {"status": "error", "message": str(e)}


async def search_symbols(symbol: str, exchange: str) -> list[dict]:
    """Search symtoken for symbols matching the query on the given exchange.

    The query is split on whitespace into tokens; every token must appear
    (case-insensitive, anywhere) in one of ``symbol``, ``brsymbol``, or
    ``name``. This lets users type loose forms like ``NIFTY 28APR26`` and
    still match ``NIFTY28APR2625000CE`` — because "NIFTY" and "28APR26"
    both hit the ``symbol`` column. Tokens are capped to guard against
    pathological queries; the entire query is already capped at 50 chars
    by the route's Pydantic validator.

    Ordering: rows whose ``symbol`` starts with the first token come
    first, then by length, then alphabetical — so exact prefix matches
    like plain "NIFTY" float to the top. Returns up to 50 rows.
    """
    tokens = [t for t in symbol.split() if t][:6]
    if not tokens:
        return []

    where_parts = ["exchange = :exchange"]
    params: dict = {"exchange": exchange, "prefix": f"{tokens[0]}%"}
    for i, tok in enumerate(tokens):
        key = f"t{i}"
        where_parts.append(
            f"(symbol ILIKE :{key} OR brsymbol ILIKE :{key} OR name ILIKE :{key})"
        )
        params[key] = f"%{tok}%"

    sql = (
        "SELECT symbol, brsymbol, name, exchange, brexchange, token, "
        "expiry, strike, lotsize, instrumenttype, tick_size "
        "FROM symtoken WHERE " + " AND ".join(where_parts) + " "
        "ORDER BY "
        "  CASE WHEN symbol ILIKE :prefix THEN 0 ELSE 1 END, "
        "  length(symbol), symbol "
        "LIMIT 50"
    )

    from backend.database import async_session
    async with async_session() as session:
        result = await session.execute(text(sql), params)
        return [
            {
                "symbol": r[0], "brsymbol": r[1], "name": r[2], "exchange": r[3],
                "brexchange": r[4], "token": r[5], "expiry": r[6], "strike": r[7],
                "lotsize": r[8], "instrumenttype": r[9], "tick_size": r[10],
            }
            for r in result.fetchall()
        ]
