import { useEffect, useMemo, useRef } from "react";
import {
  ColorType,
  LineSeries,
  createChart,
  type IChartApi,
  type UTCTimestamp,
} from "lightweight-charts";
import { useTheme } from "@/contexts/ThemeContext";

function dedupeTimes(
  points: Array<{ time: number; equity: number }>,
): Array<{ time: number; equity: number }> {
  const out: Array<{ time: number; equity: number }> = [];
  for (const p of points) {
    const last = out[out.length - 1];
    if (last && last.time === p.time) {
      last.equity = p.equity;
    } else if (!last || p.time > last.time) {
      out.push({ time: p.time, equity: p.equity });
    }
  }
  return out;
}

export function EquityChart({
  points,
}: {
  points: Array<{ time: number; equity: number }>;
}) {
  const { theme } = useTheme();
  const isDark = theme === "dark";
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);

  const data = useMemo(() => dedupeTimes(points), [points]);

  useEffect(() => {
    if (!containerRef.current || data.length < 2) return;
    const chart = createChart(containerRef.current, {
      width: containerRef.current.clientWidth || 640,
      height: 260,
      layout: {
        background: { type: ColorType.Solid, color: "transparent" },
        textColor: isDark ? "#a6adbb" : "#334155",
      },
      grid: {
        vertLines: { color: isDark ? "rgba(166,173,187,0.08)" : "rgba(15,23,42,0.06)" },
        horzLines: { color: isDark ? "rgba(166,173,187,0.08)" : "rgba(15,23,42,0.06)" },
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
          const dd = ist.getUTCDate().toString().padStart(2, "0");
          const mo = (ist.getUTCMonth() + 1).toString().padStart(2, "0");
          return `${dd}/${mo}`;
        },
      },
    });
    const series = chart.addSeries(LineSeries, {
      color: "#3b82f6",
      lineWidth: 2,
      title: "Equity (₹)",
    });
    series.setData(
      data.map((p) => ({
        time: p.time as UTCTimestamp,
        value: p.equity,
      })),
    );
    chart.timeScale().fitContent();
    chartRef.current = chart;
    const ro = new ResizeObserver((entries) => {
      const w = entries[0]?.contentRect.width;
      if (w) chart.applyOptions({ width: w });
    });
    ro.observe(containerRef.current);
    return () => {
      ro.disconnect();
      chart.remove();
      chartRef.current = null;
    };
  }, [isDark, data]);

  if (data.length < 2) {
    return (
      <p className="py-8 text-center text-sm text-muted-foreground">
        Not enough marked equity points to draw a curve.
      </p>
    );
  }

  return <div ref={containerRef} className="w-full" style={{ height: 260 }} />;
}
