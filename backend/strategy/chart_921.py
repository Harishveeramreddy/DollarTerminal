"""Daily marked-chart generation for the 9-21 EMA pullback strategy.

Renders one session of Nifty spot 5-minute bars as a PNG with candles,
EMA9/EMA21, 2-bar fractal swing markers, pullback shading and
entry/exit/skip/shadow event markers, so a day's trading (or non-trading)
can be reviewed visually.

Deliberately self-contained: EMA and swing detection are computed locally
rather than imported from ``structure_921`` so the chart renders even if
that module is absent or its API changes. Matplotlib is imported lazily
inside :func:`render_session_chart`, so the pure helpers (:func:`_ema`,
:func:`_fractals`) are importable and testable anywhere.

Inputs are plain dicts (objects with matching attributes also work):

- bars: ``{open_ts|timestamp|ts, open, high, low, close, volume}``.
  Timestamps may be datetimes, ISO strings or epoch seconds/ms; naive
  values are assumed UTC (matching ``time_utils``) and labels are IST.
- events: ``{kind, ts|open_ts, message, payload: {...}}`` with kinds such
  as ``ema921_armed``, ``ema921_pullback``, ``ema921_trigger``,
  ``ema921_entry``, ``ema921_exit``, ``ema921_skip``, ``ema921_shadow``.
  Payload fields used when present: ``direction``, ``entry_spot``,
  ``exit_spot``, ``sl_spot``, ``target_spot``, ``pullback_extreme``,
  ``reference_swing``, ``reason``, ``index``/``bar_index`` and pullback
  ``start_*``/``end_*`` index or timestamp bounds. Malformed individual
  events are skipped rather than failing the whole chart.

CLI::

    python -m backend.strategy.chart_921 --input-json day.json --out day.png

where ``day.json`` is ``{"bars": [...], "events": [...], "title": "..."}``.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

try:  # zoneinfo is stdlib on 3.9+, but keep a fixed-offset fallback.
    from zoneinfo import ZoneInfo

    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover - very defensive
    IST = timezone(timedelta(hours=5, minutes=30), name="IST")  # type: ignore[assignment]

__all__ = ["render_session_chart", "main"]

_UP_WORDS = {"long", "ce", "call", "buy", "up", "bullish", "bull"}
_DOWN_WORDS = {"short", "pe", "put", "sell", "down", "bearish", "bear"}

_TS_KEYS = ("open_ts", "timestamp", "ts", "time", "datetime", "date", "at")
_INDEX_KEYS = ("index", "bar_index", "bar_idx", "idx", "i")


# --------------------------------------------------------------------------
# Pure helpers (no matplotlib)
# --------------------------------------------------------------------------

def _ema(values: Sequence[Optional[float]], period: int) -> list[Optional[float]]:
    """Exponential moving average with standard SMA seeding.

    The first ``period - 1`` entries are ``None``; the value at index
    ``period - 1`` is the simple average of the first ``period`` values,
    then ``ema = close * k + ema_prev * (1 - k)`` with ``k = 2/(period+1)``.
    ``None`` inputs are treated as gaps: output ``None`` and the EMA state
    is carried unchanged (seeding counts only non-``None`` values).
    """
    if period <= 0:
        raise ValueError(f"EMA period must be positive, got {period}")
    out: list[Optional[float]] = [None] * len(values)
    k = 2.0 / (period + 1)
    seed_sum = 0.0
    seed_count = 0
    ema: Optional[float] = None
    for i, raw in enumerate(values):
        if raw is None:
            continue
        value = float(raw)
        if ema is None:
            seed_sum += value
            seed_count += 1
            if seed_count == period:
                ema = seed_sum / period
                out[i] = ema
        else:
            ema = value * k + ema * (1.0 - k)
            out[i] = ema
    return out


def _get(obj: Any, *names: str, default: Any = None) -> Any:
    """First present field from a dict or object, else ``default``."""
    for name in names:
        if isinstance(obj, dict):
            if name in obj and obj[name] is not None:
                return obj[name]
        elif obj is not None and getattr(obj, name, None) is not None:
            return getattr(obj, name)
    return default


def _as_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _fractals(bars: Sequence[Any], n: int = 2) -> list[dict[str, Any]]:
    """2-bar (``n``-bar) fractal swing highs/lows.

    A swing high is a bar whose high is strictly greater than the highs of
    the ``n`` bars on each side; a swing low mirrors that on lows. Returns
    ``[{"index": i, "price": high|low, "kind": "high"|"low"}, ...]``
    sorted by index. A wide bar can be both a swing high and a swing low.
    """
    if n <= 0:
        raise ValueError(f"fractal width must be positive, got {n}")
    highs = [_as_float(_get(bar, "high", "h")) for bar in bars]
    lows = [_as_float(_get(bar, "low", "l")) for bar in bars]
    swings: list[dict[str, Any]] = []
    for i in range(n, len(bars) - n):
        high, low = highs[i], lows[i]
        if high is not None and all(
            highs[j] is not None and high > highs[j]  # type: ignore[operator]
            for j in range(i - n, i + n + 1)
            if j != i
        ):
            swings.append({"index": i, "price": high, "kind": "high"})
        if low is not None and all(
            lows[j] is not None and low < lows[j]  # type: ignore[operator]
            for j in range(i - n, i + n + 1)
            if j != i
        ):
            swings.append({"index": i, "price": low, "kind": "low"})
    return swings


# --------------------------------------------------------------------------
# Timestamp handling
# --------------------------------------------------------------------------

def _parse_ts(value: Any) -> Optional[datetime]:
    """Parse a datetime / ISO string / epoch value to an aware datetime.

    Naive values are assumed UTC, matching storage convention in
    ``time_utils``. Returns ``None`` when unparseable.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        epoch = float(value)
        if abs(epoch) >= 1e15:  # microseconds
            epoch /= 1e6
        elif abs(epoch) >= 1e12:  # milliseconds
            epoch /= 1e3
        try:
            dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        dt = None
        candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M:%S"):
                try:
                    dt = datetime.strptime(text, fmt)
                    break
                except ValueError:
                    continue
        if dt is None:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# --------------------------------------------------------------------------
# Normalisation
# --------------------------------------------------------------------------

def _normalise_bars(bars: Sequence[Any]) -> list[dict[str, Any]]:
    if not bars:
        raise ValueError("cannot render chart: no bars")
    normalised: list[dict[str, Any]] = []
    for i, bar in enumerate(bars):
        o = _as_float(_get(bar, "open", "o"))
        h = _as_float(_get(bar, "high", "h"))
        low = _as_float(_get(bar, "low", "l"))
        c = _as_float(_get(bar, "close", "c"))
        if None in (o, h, low, c):
            raise ValueError(f"bar {i} is missing OHLC values: {bar!r}")
        normalised.append(
            {
                "ts": _parse_ts(_get(bar, *_TS_KEYS)),
                "open": o,
                "high": h,
                "low": low,
                "close": c,
                "volume": _as_float(_get(bar, "volume", "vol", "v")) or 0.0,
            }
        )
    return normalised


def _event_parts(event: Any) -> tuple[str, dict[str, Any]]:
    kind = str(_get(event, "kind", "type", "event", default="") or "").strip().lower()
    payload = _get(event, "payload", "data", "meta", default=None)
    return kind, payload if isinstance(payload, dict) else {}


def _lookup(event: Any, payload: dict[str, Any], *names: str) -> Any:
    """Payload field first, then the event itself."""
    value = _get(payload, *names)
    return value if value is not None else _get(event, *names)


def _direction(event: Any, payload: dict[str, Any]) -> Optional[str]:
    raw = _lookup(event, payload, "direction", "side", "bias", "option_type")
    if raw is None:
        return None
    word = str(raw).strip().lower()
    if word in _UP_WORDS:
        return "long"
    if word in _DOWN_WORDS:
        return "short"
    return None


class _IndexResolver:
    """Maps event index/timestamp references onto bar positions."""

    def __init__(self, bars: list[dict[str, Any]]) -> None:
        self.n = len(bars)
        self.epochs: list[Optional[float]] = [
            bar["ts"].timestamp() if bar["ts"] is not None else None for bar in bars
        ]
        known = [e for e in self.epochs if e is not None]
        diffs = sorted(b - a for a, b in zip(known, known[1:]) if b > a)
        self.interval = diffs[len(diffs) // 2] if diffs else 300.0

    def from_index(self, value: Any) -> Optional[int]:
        number = _as_float(value)
        if number is None or not float(number).is_integer():
            return None
        idx = int(number)
        if 0 <= idx < self.n:
            return idx
        if idx == self.n:  # e.g. exit stamped just past the last bar
            return self.n - 1
        return None

    def from_ts(self, value: Any) -> Optional[int]:
        dt = _parse_ts(value)
        if dt is None:
            return None
        known = [(e, i) for i, e in enumerate(self.epochs) if e is not None]
        if not known:
            return None
        epoch = dt.timestamp()
        if epoch < known[0][0] - self.interval or epoch > known[-1][0] + self.interval:
            return None  # outside this session; do not clamp onto an edge bar
        epochs = [e for e, _ in known]
        pos = bisect.bisect_left(epochs, epoch)
        candidates = [known[min(pos, len(known) - 1)]]
        if pos > 0:
            candidates.append(known[pos - 1])
        return min(candidates, key=lambda pair: abs(pair[0] - epoch))[1]

    def resolve(self, event: Any, payload: dict[str, Any]) -> Optional[int]:
        idx = self.from_index(_lookup(event, payload, *_INDEX_KEYS))
        if idx is not None:
            return idx
        return self.from_ts(_lookup(event, payload, *_TS_KEYS, "event_ts"))

    def bound(self, value: Any) -> Optional[int]:
        """A pullback start/end bound: int means bar index, else timestamp."""
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, int) or (
            isinstance(value, float) and float(value).is_integer() and abs(value) < 1e9
        ):
            return self.from_index(value)
        return self.from_ts(value)


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------

def render_session_chart(
    bars: Sequence[Any],
    events: Optional[Iterable[Any]] = None,
    out_path: str | Path = "chart_921.png",
    title: Optional[str] = None,
) -> str:
    """Render a marked session chart PNG and return its path as a string.

    Raises ``ValueError`` for empty/invalid bars. Individual malformed
    events are skipped. Output is 1600x900 at dpi=120.
    """
    normalised = _normalise_bars(list(bars) if bars is not None else [])
    event_list = list(events) if events is not None else []
    n = len(normalised)
    resolver = _IndexResolver(normalised)

    import matplotlib

    matplotlib.use("Agg", force=False)
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.patches import Rectangle

    fig = Figure(figsize=(1600 / 120, 900 / 120), dpi=120)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(111)

    used_labels: set[str] = set()

    def label_once(text: str) -> str:
        if text in used_labels:
            return "_nolegend_"
        used_labels.add(text)
        return text

    closes = [bar["close"] for bar in normalised]
    price_lo = min(bar["low"] for bar in normalised)
    price_hi = max(bar["high"] for bar in normalised)
    span = max(price_hi - price_lo, 1.0)
    bar_ranges = sorted(bar["high"] - bar["low"] for bar in normalised)
    median_range = bar_ranges[len(bar_ranges) // 2] or span / max(n, 1)
    pad = max(span * 0.012, median_range * 0.35)

    # --- candles -----------------------------------------------------------
    for i, bar in enumerate(normalised):
        up = bar["close"] >= bar["open"]
        colour = "#1a9850" if up else "#d73027"
        ax.vlines(i, bar["low"], bar["high"], color=colour, linewidth=0.9, zorder=2)
        bottom = min(bar["open"], bar["close"])
        height = max(abs(bar["close"] - bar["open"]), span * 0.0008)
        ax.add_patch(
            Rectangle(
                (i - 0.32, bottom),
                0.64,
                height,
                facecolor=colour,
                edgecolor=colour,
                linewidth=0.6,
                zorder=3,
            )
        )

    # --- EMA9 / EMA21 ------------------------------------------------------
    for period, colour in ((9, "#2166ac"), (21, "#e08214")):
        series = _ema(closes, period)
        xs = [i for i, v in enumerate(series) if v is not None]
        ys = [v for v in series if v is not None]
        if xs:
            ax.plot(
                xs,
                ys,
                color=colour,
                linewidth=1.5,
                label=label_once(f"EMA{period}"),
                zorder=4,
            )

    # --- swing markers -----------------------------------------------------
    for swing in _fractals(normalised, n=2):
        i, price, kind = swing["index"], swing["price"], swing["kind"]
        if kind == "high":
            ax.scatter(
                [i], [price + pad], marker="v", s=52, color="#4a4a4a",
                edgecolors="white", linewidths=0.5, zorder=5,
                label=label_once("Swing high"),
            )
        else:
            ax.scatter(
                [i], [price - pad], marker="^", s=52, color="#4a4a4a",
                edgecolors="white", linewidths=0.5, zorder=5,
                label=label_once("Swing low"),
            )

    # --- events ------------------------------------------------------------
    # Pre-resolve so entry SL/target segments can run to the next exit.
    resolved: list[tuple[Any, str, dict[str, Any], Optional[int]]] = []
    for event in event_list:
        try:
            kind, payload = _event_parts(event)
            resolved.append((event, kind, payload, resolver.resolve(event, payload)))
        except Exception:
            continue
    exit_indices = sorted(
        idx for _, kind, _, idx in resolved if idx is not None and "exit" in kind
    )

    shaded: set[tuple[int, int]] = set()

    def shade_pullback(event: Any, payload: dict[str, Any], idx: Optional[int]) -> None:
        start = None
        for key in (
            "start_index", "pullback_start_index", "armed_index",
            "from_index", "begin_index", "start_bar_index",
            "start_ts", "pullback_start_ts", "armed_ts", "from_ts",
            "begin_ts", "start_time", "start",
        ):
            start = resolver.bound(_lookup(event, payload, key))
            if start is not None:
                break
        end = None
        for key in (
            "end_index", "pullback_end_index", "to_index", "end_bar_index",
            "end_ts", "pullback_end_ts", "to_ts", "end_time", "end",
        ):
            end = resolver.bound(_lookup(event, payload, key))
            if end is not None:
                break
        if start is None and end is None:
            return
        if start is None:
            start = idx
        if end is None:
            end = idx
        if start is None or end is None:
            return
        lo, hi = min(start, end), max(start, end)
        if (lo, hi) in shaded:
            return
        shaded.add((lo, hi))
        ax.axvspan(
            lo - 0.5, hi + 0.5, color="#f2c14e", alpha=0.16, zorder=1,
            label=label_once("Pullback"),
        )

    def annotate(text: str, x: int, y: float, above: bool) -> None:
        ax.annotate(
            text,
            xy=(x, y),
            xytext=(6, 9 if above else -14),
            textcoords="offset points",
            fontsize=7.5,
            color="#222222",
            arrowprops={"arrowstyle": "-", "color": "#888888", "linewidth": 0.6},
            zorder=8,
        )

    for event, kind, payload, idx in resolved:
        try:
            if "pullback" in kind or "armed" in kind:
                shade_pullback(event, payload, idx)
            if idx is None:
                continue
            bar = normalised[idx]
            direction = _direction(event, payload)
            reason = _lookup(event, payload, "reason", "skip_reason", "note")
            reason_text = f": {str(reason)[:28]}" if reason else ""
            below = direction == "long"
            edge_y = bar["low"] - pad * 1.6 if below else bar["high"] + pad * 1.6

            if "entry" in kind:
                price = _as_float(
                    _lookup(event, payload, "entry_spot", "spot", "price", "entry_price")
                )
                y = price if price is not None else bar["close"]
                marker = "^" if direction != "short" else "v"
                colour = "#1a9850" if direction != "short" else "#d73027"
                ax.scatter(
                    [idx], [y], marker=marker, s=170, color=colour,
                    edgecolors="black", linewidths=0.8, zorder=7,
                    label=label_once("Entry"),
                )
                text = "Entry" + (f" {direction}" if direction else "")
                if price is not None:
                    text += f" @ {price:.0f}"
                annotate(text, idx, y, above=direction == "short")
                later_exits = [e for e in exit_indices if e >= idx]
                seg_end = later_exits[0] if later_exits else min(n - 1, idx + 18)
                for key, colour_line, text_label in (
                    ("sl_spot", "#d73027", "SL"),
                    ("target_spot", "#1a9850", "Target"),
                ):
                    level = _as_float(_lookup(event, payload, key, key.replace("_spot", "")))
                    if level is not None:
                        ax.plot(
                            [idx, seg_end], [level, level], color=colour_line,
                            linestyle="--", linewidth=1.1, zorder=4,
                            label=label_once(text_label),
                        )
                        ax.text(
                            seg_end + 0.2, level, f"{text_label} {level:.0f}",
                            fontsize=7.5, color=colour_line, va="center", zorder=8,
                        )
            elif "exit" in kind:
                price = _as_float(
                    _lookup(event, payload, "exit_spot", "spot", "price", "exit_price")
                )
                y = price if price is not None else bar["close"]
                ax.scatter(
                    [idx], [y], marker="X", s=150, color="#762a83",
                    edgecolors="black", linewidths=0.7, zorder=7,
                    label=label_once("Exit"),
                )
                annotate(f"Exit{reason_text}", idx, y, above=True)
            elif "skip" in kind:
                ax.scatter(
                    [idx], [edge_y], marker="D", s=62, color="#7f7f7f",
                    edgecolors="black", linewidths=0.6, zorder=6,
                    label=label_once("Skip"),
                )
                annotate(f"Skip{reason_text}", idx, edge_y, above=not below)
            elif "shadow" in kind:
                ax.scatter(
                    [idx], [edge_y], marker="o", s=95, facecolors="none",
                    edgecolors="#2166ac", linewidths=1.4, zorder=6,
                    label=label_once("Shadow"),
                )
                annotate(f"Shadow{reason_text}", idx, edge_y, above=not below)
            elif "trigger" in kind:
                ax.scatter(
                    [idx], [edge_y], marker="*", s=190, color="#f2c14e",
                    edgecolors="black", linewidths=0.6, zorder=6,
                    label=label_once("Trigger"),
                )
            elif "pullback" in kind:
                ax.scatter(
                    [idx], [edge_y], marker="o", s=42, color="#b8860b",
                    edgecolors="white", linewidths=0.5, zorder=6,
                    label=label_once("Pullback bar"),
                )
            elif "armed" in kind:
                ax.scatter(
                    [idx], [edge_y], marker="P", s=72, color="#2166ac",
                    edgecolors="white", linewidths=0.5, zorder=6,
                    label=label_once("Armed"),
                )
            else:
                ax.scatter(
                    [idx], [edge_y], marker=".", s=70, color="#555555",
                    zorder=6, label=label_once(kind or "Event"),
                )

            # Reference swing / pullback extreme levels, when supplied.
            extreme = _as_float(_lookup(event, payload, "pullback_extreme"))
            if extreme is not None and ("pullback" in kind or "entry" in kind):
                ax.plot(
                    [max(0, idx - 6), min(n - 1, idx + 6)], [extreme, extreme],
                    color="#b8860b", linestyle=":", linewidth=1.1, zorder=4,
                    label=label_once("Pullback extreme"),
                )
            reference = _lookup(event, payload, "reference_swing")
            ref_price = _as_float(
                _get(reference, "price", "level") if not isinstance(reference, (int, float))
                else reference
            )
            if ref_price is not None:
                ref_idx = resolver.from_index(_get(reference, "index", "bar_index"))
                ax.scatter(
                    [ref_idx if ref_idx is not None else idx], [ref_price],
                    marker="s", s=72, facecolors="none", edgecolors="#4a4a4a",
                    linewidths=1.2, zorder=6, label=label_once("Reference swing"),
                )
        except Exception:
            continue  # one malformed event must not lose the day's chart

    # --- axes --------------------------------------------------------------
    first_ts = next((bar["ts"] for bar in normalised if bar["ts"] is not None), None)
    if title:
        chart_title = title
    elif first_ts is not None:
        chart_title = (
            "Nifty spot 5m — 9/21 EMA pullback — "
            f"{first_ts.astimezone(IST):%d %b %Y}"
        )
    else:
        chart_title = "Nifty spot 5m — 9/21 EMA pullback"
    ax.set_title(chart_title, fontsize=13, loc="left")
    ax.set_ylabel("Spot")
    ax.set_xlabel("Time (IST)" if first_ts is not None else "Bar")
    ax.set_xlim(-1, n)
    ax.margins(y=0.09)
    ax.grid(True, which="major", alpha=0.25, linewidth=0.6)
    ax.set_axisbelow(True)
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)

    step = max(1, math.ceil(n / 14))
    tick_positions = list(range(0, n, step))
    ax.set_xticks(tick_positions)
    if first_ts is not None:
        ax.set_xticklabels(
            [
                f"{normalised[i]['ts'].astimezone(IST):%H:%M}"
                if normalised[i]["ts"] is not None
                else str(i)
                for i in tick_positions
            ],
            rotation=40,
            ha="right",
            fontsize=8.5,
        )
    else:
        ax.set_xticklabels([str(i) for i in tick_positions], fontsize=8.5)

    if used_labels:
        ax.legend(loc="best", fontsize=8, framealpha=0.92, ncols=2)

    out = Path(out_path)
    if out.parent and str(out.parent) not in ("", "."):
        out.parent.mkdir(parents=True, exist_ok=True)
    try:
        fig.tight_layout()
        fig.savefig(out, dpi=120, format="png")
    finally:
        fig.clear()
    return str(out)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="chart_921",
        description="Render a marked 9-21 EMA session chart PNG from JSON.",
    )
    parser.add_argument("--input-json", required=True, help="JSON file with bars/events/title")
    parser.add_argument("--out", required=True, help="output PNG path")
    parser.add_argument("--title", default=None, help="override the chart title")
    args = parser.parse_args(argv)

    try:
        with open(args.input_json, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if isinstance(data, list):
            bars, events, title = data, [], None
        elif isinstance(data, dict):
            bars = data.get("bars") or []
            events = data.get("events") or []
            title = data.get("title")
        else:
            raise ValueError("input JSON must be an object with bars/events/title")
        path = render_session_chart(
            bars, events, args.out, title=args.title or title
        )
    except (OSError, ValueError) as exc:
        print(f"chart_921: {exc}", file=sys.stderr)
        return 2
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
