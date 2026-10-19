import { useEffect, useMemo, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { ScrollArea } from "@/components/ui/scroll-area";
import { cn } from "@/lib/utils";
import { getStrategyMonitor, type StrategyMonitorLog } from "@/api/strategy_module";
import type { Strategy } from "@/types/strategy_module";
import type { StrategySnapshot } from "@/hooks/useStrategyWebSocket";

const PHASE_LABEL: Record<string, string> = {
  start: "Start",
  scan: "Scan",
  entry: "Entry",
  execute: "Order",
  pnl: "P&L",
  exit: "Exit",
  skip: "Skip",
  info: "Info",
};

const PHASE_CLASS: Record<string, string> = {
  start: "bg-sky-500/15 text-sky-700 dark:text-sky-300",
  scan: "bg-muted text-muted-foreground",
  entry: "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300",
  execute: "bg-indigo-500/15 text-indigo-700 dark:text-indigo-300",
  pnl: "bg-amber-500/15 text-amber-700 dark:text-amber-300",
  exit: "bg-rose-500/15 text-rose-700 dark:text-rose-300",
  skip: "bg-zinc-500/15 text-zinc-600 dark:text-zinc-300",
  info: "bg-muted text-muted-foreground",
};

function logKey(log: StrategyMonitorLog): string {
  return `${log.ts_ist}|${log.phase}|${log.message}`;
}

export function mergeLogs(
  rest: StrategyMonitorLog[],
  live: StrategyMonitorLog[],
): StrategyMonitorLog[] {
  const seen = new Set(rest.map(logKey));
  const extra = live.filter((l) => !seen.has(logKey(l)));
  return [...rest, ...extra].slice(-500);
}

function fmtPnl(value: number | null | undefined): string {
  if (value == null) return "—";
  const sign = value > 0 ? "+" : "";
  return `${sign}${value.toFixed(2)}`;
}

function clock(ts: string): string {
  try {
    return new Date(ts).toLocaleTimeString("en-IN", {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
      timeZone: "Asia/Kolkata",
    });
  } catch {
    return ts;
  }
}

export function LogsPanel({
  logs,
  liveState,
  running,
}: {
  logs: StrategyMonitorLog[];
  liveState: StrategySnapshot | null;
  running: boolean;
}) {
  const endRef = useRef<HTMLDivElement | null>(null);
  const last = logs[logs.length - 1];

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [logs.length]);

  const activity = useMemo(() => {
    if (!running) return "Idle — start the strategy to watch market checks and orders.";
    if (!last) return "Run is live — waiting for the first market check.";
    switch (last.phase) {
      case "scan":
        return "Checking the closed candle against EMA 9 for a cross, then EMA 5 for an exit.";
      case "entry":
        return "Entry condition hit — sizing lots and sending a MARKET buy.";
      case "execute":
        return "Order is with the broker (or sandbox). Watching fill and running P&L.";
      case "exit":
        return "Exit rule fired — flattening the option MARKET.";
      case "skip":
        return "Setup seen but the trade was skipped (size, cash, or filter).";
      default:
        return "Watching ticks, building bars, and waiting for the next closed candle.";
    }
  }, [last, running]);

  const pnl = liveState?.mtm_total;
  const unreal = liveState?.mtm_unrealized;
  const realized = liveState?.mtm_realized;
  const openLeg = liveState?.legs?.find((l) => l.status === "open");

  return (
    <Card className="overflow-hidden">
      <CardHeader className="space-y-3">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <CardTitle>Runtime logs</CardTitle>
            <CardDescription>
              How the system is reading the market, placing orders, tracking P&amp;L, and exiting.
            </CardDescription>
          </div>
          <Badge variant={running ? "default" : "outline"}>
            {running ? "live" : "idle"}
          </Badge>
        </div>
        <p className="rounded-md border bg-muted/40 px-3 py-2 text-sm">{activity}</p>
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          <MiniStat
            label="Total P&L"
            value={fmtPnl(pnl)}
            tone={pnl != null && pnl > 0 ? "up" : pnl != null && pnl < 0 ? "down" : "flat"}
          />
          <MiniStat label="Unrealized" value={fmtPnl(unreal)} />
          <MiniStat label="Realized" value={fmtPnl(realized)} />
          <MiniStat
            label="Open"
            value={
              openLeg
                ? `${String(openLeg.symbol ?? "option")} × ${String(openLeg.qty ?? "—")}`
                : "flat"
            }
          />
        </div>
      </CardHeader>
      <CardContent>
        <ScrollArea className="h-[28rem] rounded-md border bg-zinc-950/95 text-zinc-100 dark:bg-black">
          <div className="space-y-1 p-3 font-mono text-[12px] leading-5">
            {logs.length === 0 ? (
              <p className="py-10 text-center text-zinc-400">
                No runtime lines yet. Start the Python strategy to see scans, entries, fills, and exits.
              </p>
            ) : (
              logs.map((log, i) => (
                <div key={`${logKey(log)}:${i}`} className="flex gap-2">
                  <span className="shrink-0 text-zinc-500">{clock(log.ts_ist)}</span>
                  <span
                    className={cn(
                      "mt-0.5 h-5 shrink-0 rounded px-1.5 text-[10px] font-sans font-semibold uppercase tracking-wide",
                      PHASE_CLASS[log.phase] ?? PHASE_CLASS.info,
                    )}
                  >
                    {PHASE_LABEL[log.phase] ?? log.phase}
                  </span>
                  <span className="min-w-0 whitespace-pre-wrap break-words text-zinc-200">
                    {log.message}
                  </span>
                </div>
              ))
            )}
            <div ref={endRef} />
          </div>
        </ScrollArea>
      </CardContent>
    </Card>
  );
}

function MiniStat({
  label,
  value,
  tone = "flat",
}: {
  label: string;
  value: string;
  tone?: "up" | "down" | "flat";
}) {
  return (
    <div className="rounded-md border bg-muted/30 px-3 py-2">
      <p className="text-[10px] uppercase tracking-wider text-muted-foreground">
        {label}
      </p>
      <p
        className={cn(
          "mt-0.5 font-mono text-sm font-semibold",
          tone === "up" && "text-emerald-600",
          tone === "down" && "text-rose-600",
        )}
      >
        {value}
      </p>
    </div>
  );
}

export function StrategyLogsTab({
  strategy,
  wsLogs,
  liveState,
}: {
  strategy: Strategy;
  wsLogs: StrategyMonitorLog[];
  liveState: StrategySnapshot | null;
}) {
  const monitorQuery = useQuery({
    queryKey: ["strategy-monitor", strategy.id],
    queryFn: () => getStrategyMonitor(strategy.id),
    enabled: strategy.strategy_kind === "code",
    refetchInterval: strategy.status === "running" ? 8_000 : false,
  });
  const statusRef = useRef(strategy.status);
  useEffect(() => {
    const previous = statusRef.current;
    statusRef.current = strategy.status;
    if (strategy.strategy_kind !== "code" || previous === strategy.status) return;
    if (strategy.status === "running" || previous === "running") {
      void monitorQuery.refetch();
    }
  }, [strategy.status, strategy.strategy_kind, monitorQuery]);
  const logs = useMemo(
    () => mergeLogs(monitorQuery.data?.logs ?? [], wsLogs),
    [monitorQuery.data?.logs, wsLogs],
  );
  return (
    <LogsPanel
      logs={logs}
      liveState={liveState}
      running={strategy.status === "running"}
    />
  );
}
