"""TA-Lib indicators for Python strategies.

User scripts cannot ``import talib``. They call ``ctx.ema``, ``ctx.rsi``,
``ctx.talib.ADX(...)``, etc. Live, sandbox, and backtest all go through
this module, and the monitor chart uses the same functions.
"""

from __future__ import annotations

import ast
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import numpy as np

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))

_SKIP_OVERLAY_GROUPS = frozenset({
    "Math Operators",
    "Math Transform",
    "Pattern Recognition",
})

_PRICE_GROUPS = frozenset({
    "Overlap Studies",
    "Price Transform",
})

_COLORS = (
    "#f59e0b",
    "#3b82f6",
    "#a855f7",
    "#14b8a6",
    "#ef4444",
    "#84cc16",
    "#ec4899",
    "#06b6d4",
    "#eab308",
    "#6366f1",
)

# ctx.method -> (TA-Lib name, positional kw names after the series args)
_CTX_METHODS: dict[str, tuple[str, tuple[str, ...]]] = {
    "ema": ("EMA", ("timeperiod",)),
    "sma": ("SMA", ("timeperiod",)),
    "wma": ("WMA", ("timeperiod",)),
    "dema": ("DEMA", ("timeperiod",)),
    "tema": ("TEMA", ("timeperiod",)),
    "rsi": ("RSI", ("timeperiod",)),
    "atr": ("ATR", ("timeperiod",)),
    "adx": ("ADX", ("timeperiod",)),
    "cci": ("CCI", ("timeperiod",)),
    "mom": ("MOM", ("timeperiod",)),
    "willr": ("WILLR", ("timeperiod",)),
    "mfi": ("MFI", ("timeperiod",)),
    "roc": ("ROC", ("timeperiod",)),
    "macd": ("MACD", ("fastperiod", "slowperiod", "signalperiod")),
    "bbands": ("BBANDS", ("timeperiod", "nbdevup", "nbdevdn")),
    "stoch": ("STOCH", ("fastk_period", "slowk_period", "slowd_period")),
    "vwap": ("VWAP", ()),
}

_INFO: dict[str, dict[str, Any]] = {}
_TALIB = None


def _talib():
    global _TALIB
    if _TALIB is None:
        import talib as _mod
        _TALIB = _mod
    return _TALIB


def _fn_info(name: str) -> dict[str, Any]:
    key = str(name).upper()
    if key == "VWAP":
        return {
            "name": "VWAP",
            "group": "Overlap Studies",
            "parameters": {},
            "output_names": ["real"],
            "input_names": {"prices": ["high", "low", "close", "volume"]},
        }
    cached = _INFO.get(key)
    if cached is not None:
        return cached
    from talib import abstract
    info = dict(abstract.Function(key).info)
    _INFO[key] = info
    return info


def available_functions() -> list[str]:
    names = list(_talib().get_functions())
    names.append("VWAP")
    return names


def _nan_to_none(value: Any) -> Optional[float]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _to_python(result: Any) -> Any:
    if isinstance(result, tuple):
        return tuple(_to_python(part) for part in result)
    arr = np.asarray(result)
    return [_nan_to_none(x) for x in arr.tolist()]


def _as_float_array(values: Any) -> np.ndarray:
    if isinstance(values, np.ndarray):
        return np.asarray(values, dtype=np.float64)
    out: list[float] = []
    for item in values:
        n = _nan_to_none(item)
        out.append(float("nan") if n is None else n)
    return np.asarray(out, dtype=np.float64)


def _looks_like_bars(values: Any) -> bool:
    if not isinstance(values, (list, tuple)) or not values:
        return False
    first = values[0]
    return isinstance(first, dict) and ("close" in first or "high" in first)


def _num(value: Any) -> float:
    n = _nan_to_none(value)
    return float("nan") if n is None else n


def _input_fields(name: str) -> list[str]:
    names = _fn_info(name).get("input_names") or {}
    fields: list[str] = []
    if "prices" in names:
        fields = list(names["prices"])
    elif "price" in names:
        price = names["price"]
        fields = [price] if isinstance(price, str) else list(price)
    else:
        for value in names.values():
            if isinstance(value, (list, tuple)):
                fields.extend(str(v) for v in value)
            else:
                fields.append(str(value))
    return fields or ["close"]


def _series_from_bars(name: str, bars: list[dict[str, Any]]) -> list[list[float]]:
    return [[_num(row.get(field)) for row in bars] for field in _input_fields(name)]


def _is_numeric_series(values: Any) -> bool:
    if isinstance(values, np.ndarray):
        return True
    if not isinstance(values, (list, tuple)) or not values:
        return isinstance(values, (list, tuple))
    return not isinstance(values[0], dict)


def call(name: str, *args: Any, **kwargs: Any) -> Any:
    """Run a TA-Lib function (or session VWAP) and return Python lists.

    First argument may be a list of bar dicts; OHLC(V) is then taken from
    the bars using that function's TA-Lib input names.
    """
    fn_name = str(name).upper().strip()
    if not fn_name:
        raise ValueError("indicator name is empty")
    args_list = list(args)
    if args_list and _looks_like_bars(args_list[0]):
        bars = args_list.pop(0)
        if fn_name == "VWAP":
            return vwap(bars)
        args_list = _series_from_bars(fn_name, bars) + args_list
    if fn_name == "VWAP":
        raise ValueError("ctx.vwap / ctx.talib.VWAP needs a list of candle dicts")

    np_args: list[Any] = []
    for arg in args_list:
        if _is_numeric_series(arg):
            np_args.append(_as_float_array(arg))
        else:
            np_args.append(arg)
    fn = getattr(_talib(), fn_name, None)
    if fn is None or not callable(fn):
        raise ValueError(f"TA-Lib has no indicator {fn_name!r}")
    try:
        result = fn(*np_args, **kwargs)
    except Exception as exc:
        raise ValueError(f"TA-Lib {fn_name} failed: {exc}") from exc
    return _to_python(result)


def ema(values: list[float], period: int) -> list[Optional[float]]:
    return call("EMA", values, timeperiod=int(period))


def sma(values: list[float], period: int) -> list[Optional[float]]:
    return call("SMA", values, timeperiod=int(period))


def wma(values: list[float], period: int) -> list[Optional[float]]:
    return call("WMA", values, timeperiod=int(period))


def rsi(values: list[float], period: int = 14) -> list[Optional[float]]:
    return call("RSI", values, timeperiod=int(period))


def atr(
    highs: Any,
    lows: Any = None,
    closes: Any = None,
    period: int = 14,
) -> list[Optional[float]]:
    if _looks_like_bars(highs):
        if isinstance(lows, (int, float)):
            period = int(lows)
        return call("ATR", highs, timeperiod=int(period))
    if lows is None:
        return call("ATR", highs, timeperiod=int(period))
    return call("ATR", highs, lows, closes, timeperiod=int(period))


def adx(
    highs: Any,
    lows: Any = None,
    closes: Any = None,
    period: int = 14,
) -> list[Optional[float]]:
    if _looks_like_bars(highs):
        if isinstance(lows, (int, float)):
            period = int(lows)
        return call("ADX", highs, timeperiod=int(period))
    if lows is None:
        return call("ADX", highs, timeperiod=int(period))
    return call("ADX", highs, lows, closes, timeperiod=int(period))


def macd(
    values: Any,
    fastperiod: int = 12,
    slowperiod: int = 26,
    signalperiod: int = 9,
) -> tuple[list[Optional[float]], list[Optional[float]], list[Optional[float]]]:
    return call(
        "MACD",
        values,
        fastperiod=int(fastperiod),
        slowperiod=int(slowperiod),
        signalperiod=int(signalperiod),
    )


def bbands(
    values: Any,
    timeperiod: int = 20,
    nbdevup: float = 2,
    nbdevdn: float = 2,
) -> tuple[list[Optional[float]], list[Optional[float]], list[Optional[float]]]:
    return call(
        "BBANDS",
        values,
        timeperiod=int(timeperiod),
        nbdevup=float(nbdevup),
        nbdevdn=float(nbdevdn),
    )


def stoch(
    highs: Any,
    lows: Any = None,
    closes: Any = None,
    fastk_period: int = 5,
    slowk_period: int = 3,
    slowd_period: int = 3,
) -> tuple[list[Optional[float]], list[Optional[float]]]:
    if _looks_like_bars(highs):
        if isinstance(lows, (int, float)):
            fastk_period = int(lows)
        return call(
            "STOCH",
            highs,
            fastk_period=int(fastk_period),
            slowk_period=int(slowk_period),
            slowd_period=int(slowd_period),
        )
    if lows is None:
        return call(
            "STOCH",
            highs,
            fastk_period=int(fastk_period),
            slowk_period=int(slowk_period),
            slowd_period=int(slowd_period),
        )
    return call(
        "STOCH",
        highs,
        lows,
        closes,
        fastk_period=int(fastk_period),
        slowk_period=int(slowk_period),
        slowd_period=int(slowd_period),
    )


def vwap(bars: list[dict[str, Any]]) -> list[Optional[float]]:
    """Intraday session VWAP. Not a TA-Lib function; resets each IST day."""
    out: list[Optional[float]] = []
    pv = 0.0
    vol = 0.0
    last_day = None
    for bar in bars:
        ts = bar.get("open_ts") or bar.get("timestamp") or bar.get("time") or 0
        try:
            day = datetime.fromtimestamp(float(ts), IST).date()
        except (TypeError, ValueError, OSError, OverflowError):
            day = last_day
        if day != last_day:
            pv = 0.0
            vol = 0.0
            last_day = day
        typical = (_num(bar.get("high")) + _num(bar.get("low")) + _num(bar.get("close"))) / 3.0
        volume = _num(bar.get("volume"))
        if math.isnan(typical) or math.isnan(volume) or volume <= 0:
            out.append((pv / vol) if vol > 0 else None)
            continue
        pv += typical * volume
        vol += volume
        out.append(pv / vol if vol else None)
    return out


def pane_for(name: str) -> str:
    if name.upper() == "VWAP":
        return "price"
    try:
        group = str(_fn_info(name).get("group") or "")
    except Exception:
        return "osc"
    if group in _SKIP_OVERLAY_GROUPS:
        return "skip"
    if group in _PRICE_GROUPS:
        return "price"
    return "osc"


def _output_names(name: str) -> list[str]:
    try:
        names = list(_fn_info(name).get("output_names") or ["real"])
    except Exception:
        names = ["real"]
    return names or ["real"]


def _label(name: str, params: dict[str, Any], output: str, many: bool) -> str:
    bits = [name]
    period = params.get("timeperiod")
    if period is not None:
        bits.append(str(int(period) if float(period).is_integer() else period))
    elif name == "MACD":
        bits.append(
            f"{params.get('fastperiod', 12)}/{params.get('slowperiod', 26)}/{params.get('signalperiod', 9)}"
        )
    if many and output and output not in ("real",):
        pretty = {
            "macd": "line",
            "macdsignal": "signal",
            "macdhist": "hist",
            "upperband": "upper",
            "middleband": "mid",
            "lowerband": "lower",
            "slowk": "%K",
            "slowd": "%D",
        }.get(output, output)
        bits.append(pretty)
    return " ".join(str(b) for b in bits)


def apply_on_candles(
    name: str,
    candles: list[dict[str, Any]],
    params: Optional[dict[str, Any]] = None,
) -> Any:
    kwargs = dict(params or {})
    if name.upper() == "VWAP":
        return vwap(candles)
    return call(name, candles, **kwargs)


def overlay_series(
    candles: list[dict[str, Any]],
    specs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute chart overlays with the same TA-Lib calls the runner uses."""
    times: list[int] = []
    for candle in candles:
        raw = candle.get("time") or candle.get("open_ts") or candle.get("timestamp")
        try:
            times.append(int(raw))
        except (TypeError, ValueError):
            times.append(0)
    overlays: list[dict[str, Any]] = []
    for spec in specs:
        name = str(spec.get("fn") or "").upper()
        if not name:
            continue
        pane = spec.get("pane") or pane_for(name)
        if pane == "skip":
            continue
        params = dict(spec.get("params") or {})
        try:
            result = apply_on_candles(name, candles, params)
        except Exception:
            logger.warning("overlay %s failed", name, exc_info=True)
            continue
        series_list = result if isinstance(result, tuple) else (result,)
        outputs = spec.get("outputs") or _output_names(name)
        many = len(series_list) > 1
        for index, series in enumerate(series_list):
            output = outputs[index] if index < len(outputs) else f"out{index}"
            points = []
            for i, value in enumerate(series):
                if value is None or i >= len(times):
                    continue
                points.append({"time": times[i], "value": float(value)})
            overlays.append({
                "id": f"{name}_{output}_{_param_key(params)}_{index}",
                "label": spec.get("label") or _label(name, params, str(output), many),
                "pane": pane,
                "color": _COLORS[len(overlays) % len(_COLORS)],
                "points": points,
            })
    return overlays


def _param_key(params: dict[str, Any]) -> str:
    if not params:
        return "d"
    parts = []
    for key in sorted(params):
        parts.append(f"{key}{params[key]}")
    return "_".join(parts)


def parse_indicator_specs(
    source: str,
    *,
    ema_fast: int = 5,
    ema_slow: int = 9,
) -> list[dict[str, Any]]:
    """Read indicator calls from strategy source for the live chart."""
    specs = _parse_calls(source)
    if specs:
        return _dedupe(specs)
    fallback = []
    if ema_fast:
        fallback.append({"fn": "EMA", "params": {"timeperiod": int(ema_fast)}, "pane": "price"})
    if ema_slow and int(ema_slow) != int(ema_fast):
        fallback.append({"fn": "EMA", "params": {"timeperiod": int(ema_slow)}, "pane": "price"})
    return fallback


def _dedupe(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    out: list[dict[str, Any]] = []
    for spec in specs:
        key = (spec["fn"], tuple(sorted((spec.get("params") or {}).items())))
        if key in seen:
            continue
        seen.add(key)
        out.append(spec)
    return out


def _parse_calls(source: str) -> list[dict[str, Any]]:
    src = source or ""
    if not src.strip():
        return []
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    consts = _class_constants(tree)
    found: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        spec = _spec_from_call(node, consts)
        if spec is not None:
            found.append(spec)
    return found


def _class_constants(tree: ast.AST) -> dict[str, Any]:
    consts: dict[str, Any] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or node.name != "Strategy":
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1:
                continue
            target = stmt.targets[0]
            if not isinstance(target, ast.Name):
                continue
            value = _literal(stmt.value)
            if isinstance(value, (int, float)):
                consts[target.id] = value
    return consts


def _literal(node: ast.AST) -> Any:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float, str)):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        inner = _literal(node.operand)
        if isinstance(inner, (int, float)):
            return -inner
    return None


def _resolve(node: ast.AST | None, consts: dict[str, Any]) -> Any:
    if node is None:
        return None
    lit = _literal(node)
    if lit is not None:
        return lit
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
        return consts.get(node.attr)
    if isinstance(node, ast.Name):
        return consts.get(node.id)
    return None


def _spec_from_call(node: ast.Call, consts: dict[str, Any]) -> Optional[dict[str, Any]]:
    fn_name: Optional[str] = None
    positional_keys: tuple[str, ...] = ()
    func = node.func

    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Attribute):
        if (
            isinstance(func.value.value, ast.Name)
            and func.value.value.id == "ctx"
            and func.value.attr == "talib"
        ):
            fn_name = func.attr.upper()
    elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "ctx":
        method = func.attr
        if method == "indicator":
            if not node.args:
                return None
            raw = _resolve(node.args[0], consts)
            if not isinstance(raw, str):
                return None
            fn_name = raw.upper()
            node = ast.Call(func=node.func, args=node.args[1:], keywords=node.keywords)
        elif method in _CTX_METHODS:
            fn_name, positional_keys = _CTX_METHODS[method]
        else:
            return None
    else:
        return None

    if not fn_name:
        return None
    if fn_name.startswith("CDL"):
        return None
    try:
        pane = pane_for(fn_name)
    except Exception:
        return None
    if pane == "skip":
        return None

    params: dict[str, Any] = {}
    try:
        defaults = dict(_fn_info(fn_name).get("parameters") or {})
    except Exception:
        defaults = {}

    numeric_args: list[Any] = []
    for arg in node.args:
        resolved = _resolve(arg, consts)
        if isinstance(resolved, (int, float)):
            numeric_args.append(resolved)
        elif numeric_args:
            break
    keys = positional_keys or tuple(defaults.keys())
    for key, value in zip(keys, numeric_args):
        params[key] = value

    for kw in node.keywords:
        if not kw.arg:
            continue
        resolved = _resolve(kw.value, consts)
        if resolved is not None:
            params[kw.arg] = resolved

    merged = dict(defaults)
    merged.update(params)
    clean = {k: v for k, v in merged.items() if v is not None}
    return {"fn": fn_name, "params": clean, "pane": pane}


class TalibProxy:
    """``ctx.talib.RSI(...)`` — every TA-Lib function, lists in / lists out."""

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        fn_name = name.upper()

        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            return call(fn_name, *args, **kwargs)

        _wrapped.__name__ = fn_name
        return _wrapped


PROXY = TalibProxy()


class IndicatorMixin:
    """Shared indicator helpers for live ``ctx`` and backtest ``ctx``."""

    @property
    def talib(self) -> TalibProxy:
        return PROXY

    def indicator(self, name: str, *args: Any, **kwargs: Any) -> Any:
        return call(name, *args, **kwargs)

    def ema(self, values: list[float], period: int) -> list[Optional[float]]:
        return ema(values, period)

    def sma(self, values: list[float], period: int) -> list[Optional[float]]:
        return sma(values, period)

    def wma(self, values: list[float], period: int) -> list[Optional[float]]:
        return wma(values, period)

    def rsi(self, values: list[float], period: int = 14) -> list[Optional[float]]:
        return rsi(values, period)

    def atr(
        self,
        highs: Any,
        lows: Any = None,
        closes: Any = None,
        period: int = 14,
    ) -> list[Optional[float]]:
        return atr(highs, lows, closes, period)

    def adx(
        self,
        highs: Any,
        lows: Any = None,
        closes: Any = None,
        period: int = 14,
    ) -> list[Optional[float]]:
        return adx(highs, lows, closes, period)

    def macd(
        self,
        values: Any,
        fastperiod: int = 12,
        slowperiod: int = 26,
        signalperiod: int = 9,
    ) -> tuple[list[Optional[float]], list[Optional[float]], list[Optional[float]]]:
        return macd(values, fastperiod, slowperiod, signalperiod)

    def bbands(
        self,
        values: Any,
        timeperiod: int = 20,
        nbdevup: float = 2,
        nbdevdn: float = 2,
    ) -> tuple[list[Optional[float]], list[Optional[float]], list[Optional[float]]]:
        return bbands(values, timeperiod, nbdevup, nbdevdn)

    def stoch(
        self,
        highs: Any,
        lows: Any = None,
        closes: Any = None,
        fastk_period: int = 5,
        slowk_period: int = 3,
        slowd_period: int = 3,
    ) -> tuple[list[Optional[float]], list[Optional[float]]]:
        return stoch(highs, lows, closes, fastk_period, slowk_period, slowd_period)

    def vwap(self, bars: list[dict[str, Any]]) -> list[Optional[float]]:
        return vwap(bars)
