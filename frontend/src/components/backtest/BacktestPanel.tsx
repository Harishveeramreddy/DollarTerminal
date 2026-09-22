import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { cn } from "@/lib/utils";
import {
  getStrategyBacktest,
  startStrategyBacktest,
  type BacktestJob,
  type BacktestSummary,
} from "@/api/strategy_module";
import type { Strategy } from "@/types/strategy_module";
import { EquityChart } from "./EquityChart";

const MONTHS = [1, 2, 3, 6, 12] as const;

function fmtInr(n: number | null | undefined): string {
  if (n == null || Number.isNaN(n)) return "—";
  const sign = n > 0 ? "+" : "";
  return `${sign}${n.toLocaleString("en-IN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function fmtPct(n: number | null | undefined): string {
  if (n == null) return "—";
  const sign = n > 0 ? "+" : "";
  return `${sign}${n.toFixed(2)}%`;
}

function fmtWhen(ts: number | null | undefined): string | null {
  if (ts == null || !Number.isFinite(ts)) return null;
  const ms = ts > 1e12 ? ts : ts * 1000;
  return new Date(ms).toLocaleString("en-IN", {
    dateStyle: "medium",
    timeStyle: "short",
  });
}

export function BacktestPanel({ strategy }: { strategy: Strategy }) {
  const [months, setMonths] = useState<number>(3);
  const [cash, setCash] = useState("200000");
  const queryClient = useQueryClient();

  const jobQuery = useQuery({
    queryKey: ["strategy-backtest", strategy.id],
    queryFn: () => getStrategyBacktest(strategy.id),
    refetchInterval: (q) =>
      q.state.data?.state === "running" ? 1000 : false,
  });
  const job = jobQuery.data;
  const running = job?.state === "running";
  const result = job?.ok && job.summary ? job : null;
  const restored = useRef(false);
  const startedJobId = useRef<string | null>(null);
  useEffect(() => {
    if (restored.current || !job || job.state === "running") return;
    if (job.months && MONTHS.includes(job.months as (typeof MONTHS)[number])) {
      setMonths(job.months);
    }
    if (job.starting_cash && Number.isFinite(job.starting_cash)) {
      setCash(String(Math.round(job.starting_cash)));
    }
    restored.current = true;
  }, [job]);

  useEffect(() => {
    if (!job?.job_id) return;
    if (job.state === "running") {
      startedJobId.current = job.job_id;
      return;
    }
    if (startedJobId.current !== job.job_id) return;
    startedJobId.current = null;
    if (job.state === "done" && job.ok) {
      toast.success("Backtest complete");
    } else if (job.state === "error") {
      toast.error(job.error || "Backtest failed");
    }
  }, [job]);

  const mutation = useMutation({
    mutationFn: () => {
      const starting = Number(cash);
      if (!Number.isFinite(starting) || starting <= 0) {
        throw new Error("Starting cash must be a positive number");
      }
      return startStrategyBacktest(strategy.id, months, starting);
    },
    onSuccess: (data) => {
      queryClient.setQueryData(["strategy-backtest", strategy.id], data);
      toast.success("Backtest is running");
    },
    onError: (err: Error & { response?: { data?: { detail?: string } } }) => {
      const detail = err.response?.data?.detail;
      toast.error(
        (typeof detail === "string" && detail) ||
          err.message ||
          "Could not start backtest",
      );
    },
  });

  const summary = result?.summary;
  const isCode = strategy.strategy_kind === "code";
  const busy = running || mutation.isPending;

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader>
          <CardTitle>Backtest</CardTitle>
          <CardDescription>
            Replay the uploaded script on historical bars. Missing data is
            skipped, never invented.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {!isCode ? (
            <p className="text-sm text-muted-foreground">
              Backtest runs the Python script. Switch this strategy to the
              Python kind (or create a code strategy) to replay it.
            </p>
          ) : (
            <>
              <div className="flex flex-wrap items-end gap-4">
                <div className="space-y-1.5">
                  <Label>Lookback</Label>
                  <div className="flex overflow-hidden rounded-md border border-input">
                    {MONTHS.map((m) => (
                      <button
                        key={m}
                        type="button"
                        onClick={() => setMonths(m)}
                        disabled={busy}
                        className={cn(
                          "px-3 py-2 text-sm font-medium transition-colors",
                          months === m
                            ? "bg-primary text-primary-foreground"
                            : "bg-background hover:bg-muted",
                        )}
                      >
                        {m}m
                      </button>
                    ))}
                  </div>
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="bt-cash">Starting cash (₹)</Label>
                  <Input
                    id="bt-cash"
                    type="number"
                    min={1000}
                    step={1000}
                    value={cash}
                    disabled={busy}
                    onChange={(e) => setCash(e.target.value)}
                    className="w-40 font-mono"
                  />
                </div>
                <Button
                  disabled={busy || !strategy.source_code}
                  onClick={() => mutation.mutate()}
                >
                  {running
                    ? "Running…"
                    : mutation.isPending
                      ? "Starting…"
                      : "Run backtest"}
                </Button>
              </div>
              {running && (
                <div className="space-y-2 rounded-md border bg-muted/30 p-3">
                  <div className="flex items-center justify-between gap-3 text-sm">
                    <span>{job?.phase || "Backtest is running…"}</span>
                    <span className="font-mono text-xs text-muted-foreground">
                      {Math.round(job?.progress ?? 0)}%
                    </span>
                  </div>
                  <div className="h-2 overflow-hidden rounded-full bg-muted">
                    <div
                      className="h-full bg-primary transition-all duration-300"
                      style={{ width: `${Math.min(100, job?.progress ?? 4)}%` }}
                    />
                  </div>
                  <p className="text-xs text-muted-foreground">
                    This stays on the server. You can leave the tab — progress
                    will keep updating here.
                  </p>
                </div>
              )}
              {job?.state === "error" && job.error && (
                <p className="text-sm text-rose-600">{job.error}</p>
              )}
              <p className="text-xs text-muted-foreground">
                {months} month{months === 1 ? "" : "s"} of {strategy.underlying}{" "}
                monthly futures. History fetches run in the background so the
                page does not time out.
              </p>
              {!running && fmtWhen(job?.finished_at) && (
                <p className="text-xs text-muted-foreground">
                  Last backtest saved {fmtWhen(job?.finished_at)}
                  {job?.persisted ? " and restored from the database." : "."}
                </p>
              )}
            </>
          )}
        </CardContent>
      </Card>

      <MethodologyCard
        methodology={job?.methodology ?? result?.methodology}
        interval={job?.interval ?? result?.interval}
      />

      {result?.ok && summary && (
        <Results
          result={result}
          summary={summary}
        />
      )}
    </div>
  );
}

function MethodologyCard({
  methodology,
  interval,
}: {
  methodology?: Record<string, string | number>;
  interval?: string;
}) {
  const items = [
    {
      title: "Fill",
      body:
        (methodology?.fill as string) ||
        `MARKET at the next ${interval ?? "5m"} open of the option. No bar → no fill.`,
    },
    {
      title: "Strike",
      body:
        (methodology?.oi as string) ||
        "Always strictly ITM. nearest_itm() takes the closest priced strike; highest_oi() takes the largest previous-session OI.",
    },
    {
      title: "Costs",
      body:
        (methodology?.costs as string) ||
        "Gross P&L. Charges and extra slippage are not included.",
    },
    {
      title: "Session",
      body:
        (methodology?.session as string) ||
        "No new entries before 09:30 IST or after 14:30 IST. Open lots are flattened at 15:00 IST.",
    },
    {
      title: "Look-ahead",
      body:
        (methodology?.look_ahead as string) ||
        "The script never sees a future bar for candles, LTP, OI, or fills.",
    },
  ];
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">How this is calculated</CardTitle>
        <CardDescription>
          These constraints are why a quiet result is preferred over a pretty one.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <div className="grid gap-3 sm:grid-cols-2">
          {items.map((it) => (
            <div key={it.title} className="rounded-md border bg-muted/30 p-3">
              <p className="text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
                {it.title}
              </p>
              <p className="mt-1 text-sm leading-5">{it.body}</p>
            </div>
          ))}
        </div>
      </CardContent>
    </Card>
  );
}

function Results({
  result,
  summary,
}: {
  result: BacktestJob;
  summary: BacktestSummary;
}) {
  const skipEntries = useMemo(
    () => Object.entries(summary.skip_counts || {}),
    [summary.skip_counts],
  );

  return (
    <>
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Kpi
          label="Net P&L"
          value={fmtInr(summary.net_pnl)}
          tone={summary.net_pnl > 0 ? "up" : summary.net_pnl < 0 ? "down" : "flat"}
        />
        <Kpi label="Return" value={fmtPct(summary.return_pct)} />
        <Kpi
          label="Win rate"
          value={
            summary.win_rate_pct == null
              ? "—"
              : `${summary.win_rate_pct.toFixed(1)}%`
          }
          hint={`${summary.wins}W / ${summary.losses}L of ${summary.closed_trades}`}
        />
        <Kpi
          label="Max drawdown"
          value={fmtPct(-Math.abs(summary.max_drawdown_pct))}
          hint={fmtInr(-Math.abs(summary.max_drawdown))}
        />
      </div>
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Kpi
          label="Profit factor"
          value={
            summary.profit_factor == null
              ? summary.losses === 0 && summary.wins > 0
                ? "n/a (no losses)"
                : "—"
              : summary.profit_factor.toFixed(2)
          }
        />
        <Kpi label="Avg win" value={fmtInr(summary.avg_win)} />
        <Kpi label="Avg loss" value={fmtInr(summary.avg_loss)} />
        <Kpi
          label="Skipped"
          value={String(summary.skipped)}
          hint="signals that could not be filled honestly"
        />
      </div>

      <Card>
        <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2 space-y-0">
          <div>
            <CardTitle>Equity</CardTitle>
            <CardDescription>
              {result.window_start} → {result.window_end} · cash + open MTM ·{" "}
              {result.interval} bars
            </CardDescription>
          </div>
          <div className="flex flex-wrap gap-1">
            {(result.contracts || []).map((c) => (
              <Badge key={c.symbol} variant="outline">
                {c.symbol} ({c.bars})
              </Badge>
            ))}
          </div>
        </CardHeader>
        <CardContent>
          <EquityChart points={result.equity ?? []} />
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle>Trades</CardTitle>
          <CardDescription>
            Closed round-trips only. P&amp;L is premium change × qty, gross.
          </CardDescription>
        </CardHeader>
        <CardContent>
          {(result.trades?.length ?? 0) === 0 ? (
            <p className="py-8 text-center text-sm text-muted-foreground">
              No filled round-trips. Check skips — the script may have signaled
              but history could not price the option.
            </p>
          ) : (
            <div className="overflow-x-auto">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>Entry</TableHead>
                    <TableHead>Exit</TableHead>
                    <TableHead>Symbol</TableHead>
                    <TableHead className="text-right">Qty</TableHead>
                    <TableHead className="text-right">Entry</TableHead>
                    <TableHead className="text-right">Exit</TableHead>
                    <TableHead className="text-right">P&L</TableHead>
                    <TableHead className="text-right">%</TableHead>
                    <TableHead>Why exit</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {result.trades!.map((t, i) => (
                    <TableRow key={`${t.symbol}:${t.entry_ts ?? i}:${i}`}>
                      <TableCell className="whitespace-nowrap text-xs">
                        {fmtClock(t.entry_ist)}
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-xs">
                        {fmtClock(t.exit_ist)}
                      </TableCell>
                      <TableCell className="font-mono text-xs">
                        {t.symbol}
                      </TableCell>
                      <TableCell className="text-right font-mono">{t.qty}</TableCell>
                      <TableCell className="text-right font-mono">
                        {t.entry_price.toFixed(2)}
                      </TableCell>
                      <TableCell className="text-right font-mono">
                        {t.exit_price.toFixed(2)}
                      </TableCell>
                      <TableCell
                        className={cn(
                          "text-right font-mono",
                          t.pnl > 0 && "text-emerald-600",
                          t.pnl < 0 && "text-rose-600",
                        )}
                      >
                        {fmtInr(t.pnl)}
                      </TableCell>
                      <TableCell
                        className={cn(
                          "text-right font-mono",
                          t.pnl_pct > 0 && "text-emerald-600",
                          t.pnl_pct < 0 && "text-rose-600",
                        )}
                      >
                        {fmtPct(t.pnl_pct)}
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        {t.exit_reason}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )}
        </CardContent>
      </Card>

      {skipEntries.length > 0 && (
        <Card>
          <CardHeader>
            <CardTitle>Skipped signals</CardTitle>
            <CardDescription>
              Counted against the strategy as “not traded”, not as wins or losses.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="flex flex-wrap gap-2">
              {skipEntries.map(([reason, n]) => (
                <Badge key={reason} variant="outline">
                  {reason.replace(/_/g, " ")} · {n}
                </Badge>
              ))}
            </div>
            <div className="max-h-56 overflow-y-auto rounded-md border bg-muted/20 p-3 font-mono text-[11px] leading-5">
              {(result.skips || []).slice(-40).map((s, i) => (
                <div key={`${s.ts}:${i}`}>
                  <span className="text-muted-foreground">{fmtClock(s.ts_ist)} </span>
                  {s.message}
                </div>
              ))}
            </div>
          </CardContent>
        </Card>
      )}

      {(result.missing_series?.length ?? 0) > 0 && (
        <p className="text-xs text-muted-foreground">
          History missing for {result.missing_series!.length} series (first
          few): {result.missing_series!.slice(0, 8).join(", ")}
          {(result.missing_series!.length ?? 0) > 8 ? "…" : ""}
        </p>
      )}
    </>
  );
}

function fmtClock(iso: string | null | undefined): string {
  if (!iso) return "—";
  try {
    return new Date(iso).toLocaleString("en-IN", {
      day: "2-digit",
      month: "short",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
      timeZone: "Asia/Kolkata",
    });
  } catch {
    return iso;
  }
}

function Kpi({
  label,
  value,
  hint,
  tone = "flat",
}: {
  label: string;
  value: string;
  hint?: string;
  tone?: "up" | "down" | "flat";
}) {
  return (
    <div className="rounded-lg border bg-muted/30 p-4">
      <p className="text-[10px] uppercase tracking-wider text-muted-foreground">
        {label}
      </p>
      <p
        className={cn(
          "mt-1 font-mono text-xl font-semibold",
          tone === "up" && "text-emerald-600",
          tone === "down" && "text-rose-600",
        )}
      >
        {value}
      </p>
      {hint && <p className="mt-1 text-xs text-muted-foreground">{hint}</p>}
    </div>
  );
}
