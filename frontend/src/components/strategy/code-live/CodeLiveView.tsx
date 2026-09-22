import { useEffect, useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
  getStrategyMonitor,
  type StrategyMonitorCandle,
  type StrategyMonitorOverlay,
} from "@/api/strategy_module";
import type { Strategy } from "@/types/strategy_module";
import type { StrategyWsQuote } from "@/hooks/useStrategyWebSocket";
import { FuturesChart } from "./FuturesChart";
import { OiPanel } from "./OiPanel";
import { floorBarUnix } from "./math";

function applyQuote(
  candles: StrategyMonitorCandle[],
  quote: StrategyWsQuote,
  intervalMin: number,
): StrategyMonitorCandle[] {
  const t = floorBarUnix(
    quote.timestamp > 1e12 ? quote.timestamp / 1000 : quote.timestamp,
    intervalMin,
  );
  const last = candles[candles.length - 1];
  if (!last) {
    return [{ time: t, open: quote.ltp, high: quote.ltp, low: quote.ltp, close: quote.ltp }];
  }
  if (last.time === t) {
    return [
      ...candles.slice(0, -1),
      {
        ...last,
        high: Math.max(last.high, quote.ltp),
        low: Math.min(last.low, quote.ltp),
        close: quote.ltp,
      },
    ];
  }
  if (t > last.time) {
    return [
      ...candles,
      { time: t, open: quote.ltp, high: quote.ltp, low: quote.ltp, close: quote.ltp },
    ];
  }
  return candles;
}

function fallbackOverlays(
  monitor:
    | {
        ema_fast?: number;
        ema_slow?: number;
        ema_fast_series?: StrategyMonitorOverlay["points"];
        ema_slow_series?: StrategyMonitorOverlay["points"];
      }
    | undefined,
): StrategyMonitorOverlay[] {
  const out: StrategyMonitorOverlay[] = [];
  if (monitor?.ema_fast_series?.length) {
    out.push({
      id: "ema_fast",
      label: `EMA ${monitor.ema_fast ?? 5}`,
      pane: "price",
      color: "#f59e0b",
      points: monitor.ema_fast_series,
    });
  }
  if (monitor?.ema_slow_series?.length) {
    out.push({
      id: "ema_slow",
      label: `EMA ${monitor.ema_slow ?? 9}`,
      pane: "price",
      color: "#3b82f6",
      points: monitor.ema_slow_series,
    });
  }
  return out;
}

export function CodeLiveView({
  strategy,
  quote,
}: {
  strategy: Strategy;
  quote: StrategyWsQuote | null;
}) {
  const monitorQuery = useQuery({
    queryKey: ["strategy-monitor", strategy.id],
    queryFn: () => getStrategyMonitor(strategy.id),
    refetchInterval: strategy.status === "running" ? 8_000 : 30_000,
  });
  const monitor = monitorQuery.data;
  const [candles, setCandles] = useState<StrategyMonitorCandle[]>([]);

  useEffect(() => {
    if (monitor?.candles) setCandles(monitor.candles);
  }, [monitor?.candles]);

  useEffect(() => {
    if (!quote || !monitor?.futures) return;
    if (quote.symbol !== monitor.futures.symbol) return;
    setCandles((prev) => applyQuote(prev, quote, monitor.interval_minutes));
  }, [quote, monitor?.futures, monitor?.interval_minutes]);

  const overlays = useMemo(
    () =>
      monitor?.overlays?.length ? monitor.overlays : fallbackOverlays(monitor),
    [monitor],
  );

  const last = candles[candles.length - 1];
  const ltp = quote?.ltp ?? monitor?.ltp ?? last?.close ?? null;
  const change =
    last && last.open ? ((last.close - last.open) / last.open) * 100 : null;
  const overlayLabels = overlays.map((o) => o.label).join(" · ") || "TA-Lib overlays";

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-3 space-y-0">
          <div>
            <CardTitle>Live futures</CardTitle>
            <CardDescription>
              {monitor?.futures
                ? `${monitor.futures.symbol} · ${monitor.interval} candles · ${overlayLabels}`
                : "Resolving the monthly futures contract used by this script."}
            </CardDescription>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="outline">{monitor?.interval ?? "5m"}</Badge>
            {monitor?.futures && (
              <Badge variant="outline">{monitor.futures.exchange}</Badge>
            )}
            {ltp != null && (
              <span
                className={`font-mono text-lg font-semibold ${
                  change != null && change > 0
                    ? "text-emerald-600"
                    : change != null && change < 0
                      ? "text-rose-600"
                      : ""
                }`}
              >
                {ltp.toFixed(2)}
                {change != null && (
                  <span className="ml-2 text-xs font-normal">
                    {change > 0 ? "+" : ""}
                    {change.toFixed(2)}%
                  </span>
                )}
              </span>
            )}
          </div>
        </CardHeader>
        <CardContent>
          {monitorQuery.isError ? (
            <p className="py-10 text-center text-sm text-muted-foreground">
              Could not load candles. Confirm broker login, then refresh.
            </p>
          ) : candles.length === 0 ? (
            <p className="py-10 text-center text-sm text-muted-foreground">
              {monitorQuery.isLoading
                ? "Loading candles…"
                : "No candle history yet for this contract."}
            </p>
          ) : (
            <FuturesChart candles={candles} overlays={overlays} />
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Options open interest</CardTitle>
          <CardDescription>
            Same monthly expiry the script uses to pick the highest-OI ITM CE / PE.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <OiPanel oi={monitor?.oi ?? null} />
        </CardContent>
      </Card>
    </div>
  );
}
