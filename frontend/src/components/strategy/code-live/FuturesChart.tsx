import { useEffect, useRef } from "react";
import {
  CandlestickSeries,
  ColorType,
  CrosshairMode,
  LineSeries,
  createChart,
  type IChartApi,
  type ISeriesApi,
  type UTCTimestamp,
} from "lightweight-charts";
import { useTheme } from "@/contexts/ThemeContext";
import type {
  StrategyMonitorCandle,
  StrategyMonitorOverlay,
} from "@/api/strategy_module";

const PRICE_HEIGHT = 380;
const OSC_HEIGHT = 150;

function asTime(t: number): UTCTimestamp {
  return t as UTCTimestamp;
}

function chartOptions(isDark: boolean, height: number) {
  return {
    height,
    layout: {
      background: { type: ColorType.Solid, color: "transparent" as const },
      textColor: isDark ? "#a6adbb" : "#334155",
    },
    grid: {
      vertLines: {
        color: isDark ? "rgba(166,173,187,0.08)" : "rgba(15,23,42,0.06)",
      },
      horzLines: {
        color: isDark ? "rgba(166,173,187,0.08)" : "rgba(15,23,42,0.06)",
      },
    },
    rightPriceScale: {
      borderColor: isDark ? "rgba(166,173,187,0.2)" : "rgba(15,23,42,0.12)",
    },
    timeScale: {
      borderColor: isDark ? "rgba(166,173,187,0.2)" : "rgba(15,23,42,0.12)",
      timeVisible: true,
      secondsVisible: false,
      tickMarkFormatter: (time: number) => {
        const ist = new Date(time * 1000 + 5.5 * 60 * 60 * 1000);
        const hh = ist.getUTCHours().toString().padStart(2, "0");
        const mm = ist.getUTCMinutes().toString().padStart(2, "0");
        const dd = ist.getUTCDate().toString().padStart(2, "0");
        const mo = (ist.getUTCMonth() + 1).toString().padStart(2, "0");
        return `${dd}/${mo} ${hh}:${mm}`;
      },
    },
    localization: {
      timeFormatter: (time: number) => {
        const ist = new Date(time * 1000 + 5.5 * 60 * 60 * 1000);
        const dd = ist.getUTCDate().toString().padStart(2, "0");
        const mo = (ist.getUTCMonth() + 1).toString().padStart(2, "0");
        const yy = ist.getUTCFullYear().toString().slice(-2);
        const hh = ist.getUTCHours().toString().padStart(2, "0");
        const mm = ist.getUTCMinutes().toString().padStart(2, "0");
        return `${dd}/${mo}/${yy} ${hh}:${mm} IST`;
      },
    },
    crosshair: { mode: CrosshairMode.Normal },
  };
}

export function FuturesChart({
  candles,
  overlays,
}: {
  candles: StrategyMonitorCandle[];
  overlays: StrategyMonitorOverlay[];
}) {
  const { theme } = useTheme();
  const isDark = theme === "dark";
  const priceRef = useRef<HTMLDivElement | null>(null);
  const oscRef = useRef<HTMLDivElement | null>(null);
  const priceChartRef = useRef<IChartApi | null>(null);
  const oscChartRef = useRef<IChartApi | null>(null);
  const candleRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const priceLinesRef = useRef<Map<string, ISeriesApi<"Line">>>(new Map());
  const oscLinesRef = useRef<Map<string, ISeriesApi<"Line">>>(new Map());
  const fittedRef = useRef(false);

  const priceOverlays = overlays.filter((o) => o.pane !== "osc");
  const oscOverlays = overlays.filter((o) => o.pane === "osc");
  const overlayKey = overlays.map((o) => o.id).join("|");

  useEffect(() => {
    if (!priceRef.current) return;
    const w = priceRef.current.clientWidth || 640;
    const priceChart = createChart(priceRef.current, {
      width: w,
      ...chartOptions(isDark, PRICE_HEIGHT),
    });
    const candlesSeries = priceChart.addSeries(CandlestickSeries, {
      upColor: "#22c55e",
      downColor: "#ef4444",
      borderVisible: false,
      wickUpColor: "#22c55e",
      wickDownColor: "#ef4444",
    });
    const priceLines = new Map<string, ISeriesApi<"Line">>();
    for (const overlay of priceOverlays) {
      priceLines.set(
        overlay.id,
        priceChart.addSeries(LineSeries, {
          color: overlay.color,
          lineWidth: 2,
          title: overlay.label,
          lastValueVisible: true,
          priceLineVisible: false,
        }),
      );
    }

    let oscChart: IChartApi | null = null;
    const oscLines = new Map<string, ISeriesApi<"Line">>();
    if (oscRef.current && oscOverlays.length) {
      oscChart = createChart(oscRef.current, {
        width: w,
        ...chartOptions(isDark, OSC_HEIGHT),
      });
      for (const overlay of oscOverlays) {
        oscLines.set(
          overlay.id,
          oscChart.addSeries(LineSeries, {
            color: overlay.color,
            lineWidth: 2,
            title: overlay.label,
            lastValueVisible: true,
            priceLineVisible: false,
          }),
        );
      }
      priceChart.timeScale().subscribeVisibleLogicalRangeChange((range) => {
        if (range) oscChart?.timeScale().setVisibleLogicalRange(range);
      });
      oscChart.timeScale().subscribeVisibleLogicalRangeChange((range) => {
        if (range) priceChart.timeScale().setVisibleLogicalRange(range);
      });
    }

    priceChartRef.current = priceChart;
    oscChartRef.current = oscChart;
    candleRef.current = candlesSeries;
    priceLinesRef.current = priceLines;
    oscLinesRef.current = oscLines;
    fittedRef.current = false;

    const ro = new ResizeObserver((entries) => {
      const width = entries[0]?.contentRect.width;
      if (width) {
        priceChart.applyOptions({ width });
        oscChart?.applyOptions({ width });
      }
    });
    ro.observe(priceRef.current);

    return () => {
      ro.disconnect();
      priceChart.remove();
      oscChart?.remove();
      priceChartRef.current = null;
      oscChartRef.current = null;
      candleRef.current = null;
      priceLinesRef.current = new Map();
      oscLinesRef.current = new Map();
    };
    // overlayKey captures which series to build; lists are derived from overlays.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isDark, overlayKey]);

  useEffect(() => {
    if (!candleRef.current) return;
    candleRef.current.setData(
      candles.map((c) => ({
        time: asTime(c.time),
        open: c.open,
        high: c.high,
        low: c.low,
        close: c.close,
      })),
    );
    for (const overlay of priceOverlays) {
      priceLinesRef.current.get(overlay.id)?.setData(
        overlay.points.map((p) => ({ time: asTime(p.time), value: p.value })),
      );
    }
    for (const overlay of oscOverlays) {
      oscLinesRef.current.get(overlay.id)?.setData(
        overlay.points.map((p) => ({ time: asTime(p.time), value: p.value })),
      );
    }
    if (!fittedRef.current && candles.length > 1) {
      priceChartRef.current?.timeScale().fitContent();
      oscChartRef.current?.timeScale().fitContent();
      fittedRef.current = true;
    }
  }, [candles, overlays, priceOverlays, oscOverlays]);

  return (
    <div className="w-full space-y-2">
      <div
        ref={priceRef}
        className="w-full overflow-hidden rounded-lg"
        style={{ height: PRICE_HEIGHT }}
      />
      {oscOverlays.length > 0 && (
        <div
          ref={oscRef}
          className="w-full overflow-hidden rounded-lg"
          style={{ height: OSC_HEIGHT }}
        />
      )}
    </div>
  );
}
