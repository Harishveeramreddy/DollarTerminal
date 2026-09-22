/**
 * Strategy module API client (matches backend /web/strategy/* router).
 * Session-cookie authed via the shared axios instance.
 */

import api from "@/config/api";
import type {
  ExpiryRank,
  OptionType,
  Strategy,
  StrategyCreate,
  StrategyCreateResponse,
  StrategyListItem,
  StrategyMode,
  StrategyStatus,
  StrategyUpdate,
  UniverseTab,
} from "@/types/strategy_module";

interface ListResponse {
  status: "success";
  strategies: StrategyListItem[];
}

interface SingleResponse {
  status: "success";
  strategy: Strategy;
}

export interface ListFilters {
  status?: StrategyStatus;
  universe_tab?: UniverseTab;
}

export async function listStrategies(
  filters: ListFilters = {},
): Promise<StrategyListItem[]> {
  const response = await api.get<ListResponse>("/web/strategy", {
    params: filters,
  });
  return response.data.strategies;
}

export async function getStrategy(id: number): Promise<Strategy> {
  const response = await api.get<SingleResponse>(`/web/strategy/${id}`);
  return response.data.strategy;
}

export interface StrategyMonitorCandle {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
}

export interface StrategyMonitorPoint {
  time: number;
  value: number;
}

export interface StrategyMonitorLog {
  ts_ist: string;
  phase: string;
  message: string;
}

export interface StrategyMonitorOiStrike {
  strike: number;
  ce_oi: number;
  pe_oi: number;
}

export interface StrategyMonitorOi {
  underlying: string;
  spot_price: number;
  futures_price: number | null;
  lot_size: number;
  pcr_oi: number;
  pcr_volume: number;
  total_ce_oi: number;
  total_pe_oi: number;
  atm_strike: number;
  expiry_date: string;
  chain: StrategyMonitorOiStrike[];
}

export interface StrategyMonitorPosition {
  mtm_realized: number;
  mtm_unrealized: number;
  mtm_total: number;
  peak: number;
  trough: number;
  legs: Array<Record<string, unknown>>;
}

export interface StrategyMonitorOverlay {
  id: string;
  label: string;
  pane: "price" | "osc";
  color: string;
  points: StrategyMonitorPoint[];
}

export interface StrategyMonitor {
  status: "success";
  strategy_id: number;
  kind: string;
  interval: string;
  interval_minutes: number;
  ema_fast: number;
  ema_slow: number;
  expiry: string;
  futures: {
    symbol: string;
    exchange: string;
    lotsize: number;
    expiry?: string;
    expiry_compact?: string;
    expiry_rank?: string;
  } | null;
  ltp: number | null;
  candles: StrategyMonitorCandle[];
  ema_fast_series: StrategyMonitorPoint[];
  ema_slow_series: StrategyMonitorPoint[];
  overlays?: StrategyMonitorOverlay[];
  oi: StrategyMonitorOi | null;
  logs: StrategyMonitorLog[];
  position: StrategyMonitorPosition | null;
}

export async function getStrategyMonitor(
  id: number,
): Promise<StrategyMonitor> {
  const response = await api.get<StrategyMonitor>(
    `/web/strategy/${id}/monitor`,
  );
  return response.data;
}

export async function createStrategy(
  payload: StrategyCreate,
): Promise<StrategyCreateResponse> {
  const response = await api.post<StrategyCreateResponse>(
    "/web/strategy",
    payload,
  );
  return response.data;
}

export async function updateStrategy(
  id: number,
  payload: StrategyUpdate,
): Promise<Strategy> {
  const response = await api.patch<SingleResponse>(
    `/web/strategy/${id}`,
    payload,
  );
  return response.data.strategy;
}

export async function deleteStrategy(id: number): Promise<void> {
  await api.delete(`/web/strategy/${id}`);
}

export async function rotateWebhookToken(
  id: number,
): Promise<StrategyCreateResponse> {
  const response = await api.post<StrategyCreateResponse>(
    `/web/strategy/${id}/rotate_webhook_token`,
  );
  return response.data;
}

// ---------------------------------------------------------------------------
// Phase 3 helper endpoints — wizard pickers
// ---------------------------------------------------------------------------

export interface UnderlyingChoice {
  symbol: string;
  name: string;
  exchange: string;
}

interface UnderlyingsResponse {
  status: "success";
  underlyings: UnderlyingChoice[];
}

export async function listUnderlyings(
  universe_tab: UniverseTab,
): Promise<UnderlyingChoice[]> {
  const response = await api.get<UnderlyingsResponse>(
    "/web/strategy/underlyings",
    { params: { universe_tab } },
  );
  return response.data.underlyings;
}

interface ExpiriesResponse {
  status: "success";
  data: string[]; // DD-MMM-YY
}

export async function listExpiries(
  underlying: string,
  underlying_exchange: string,
  instrument: "options" | "futures" = "options",
): Promise<string[]> {
  const response = await api.get<ExpiriesResponse>("/web/strategy/expiries", {
    params: { underlying, underlying_exchange, instrument },
  });
  return response.data.data;
}

interface StrikesResponse {
  status: "success";
  strikes: number[];
  underlying: string;
  exchange: string;
  expiry: string;
  option_type: string;
}

export async function listStrikes(params: {
  underlying: string;
  underlying_exchange: string;
  option_type: OptionType;
  expiry_rank?: ExpiryRank;
  expiry?: string;
}): Promise<StrikesResponse> {
  const response = await api.get<StrikesResponse>("/web/strategy/strikes", {
    params,
  });
  return response.data;
}

// ---------------------------------------------------------------------------
// Phase 4 — lifecycle + scoped views
// ---------------------------------------------------------------------------

export interface StrategyRun {
  id: number;
  strategy_id: number;
  mode: StrategyMode;
  broker: string;
  started_at: string;
  stopped_at: string | null;
  stop_reason: string | null;
  pnl_realized: number;
  pnl_peak: number;
  pnl_trough: number;
  trigger_source: string;
}

export interface StrategyOrder {
  id: number;
  run_id: number;
  leg_id: number;
  kind: string;
  broker_order_id: string | null;
  symbol: string;
  exchange: string;
  action: string;
  qty: number;
  pricetype: string;
  price: number;
  trigger_price: number;
  status: string;
  placed_at: string;
  filled_at: string | null;
  avg_fill_price: number | null;
  filled_qty: number | null;
  reject_reason: string | null;
}

export interface StrategyEvent {
  id: number;
  run_id: number | null;
  ts: string;
  kind: string;
  severity: "info" | "warn" | "critical";
  leg_id: number | null;
  message: string;
  payload: Record<string, unknown> | null;
}

export interface StartRunResponse {
  status: "success";
  run: StrategyRun;
  legs: Array<{
    leg_id: number;
    symbol: string;
    exchange: string;
    lotsize: number;
    broker_order_id: string | null;
    status: string;
    reject_reason: string | null;
  }>;
}

export interface ExitResponse {
  status: "success";
  run_id: number;
  stop_reason?: string;
  /** True when /legs/{id}/close also finalized the run (last open leg). */
  auto_stopped?: boolean;
  legs: Array<{
    leg_id: number;
    status: string;
    reason?: string;
    broker_order_id?: string | null;
  }>;
}

export async function startRun(
  id: number,
  mode: StrategyMode,
): Promise<StartRunResponse> {
  const response = await api.post<StartRunResponse>(`/web/strategy/${id}/start`, { mode });
  return response.data;
}

export async function stopRun(id: number): Promise<ExitResponse> {
  const response = await api.post<ExitResponse>(`/web/strategy/${id}/stop`);
  return response.data;
}

export async function closeAll(id: number): Promise<ExitResponse> {
  const response = await api.post<ExitResponse>(`/web/strategy/${id}/close_all`);
  return response.data;
}

export async function closeLeg(
  strategy_id: number,
  leg_id: number,
): Promise<ExitResponse> {
  const response = await api.post<ExitResponse>(
    `/web/strategy/${strategy_id}/legs/${leg_id}/close`,
  );
  return response.data;
}

export interface KillSwitchResponse {
  status: "success";
  strategy_id: number;
  webhook_locked: true;
  cancelled_orders: Array<{
    order_id: number;
    broker_order_id?: string | null;
    outcome: string;
    note?: string | null;
  }>;
  flatten: { outcome: string; stop_reason?: string; note?: string };
  triggered_by: string;
}

export async function killSwitch(id: number): Promise<KillSwitchResponse> {
  const response = await api.post<KillSwitchResponse>(
    `/web/strategy/${id}/kill_switch`,
  );
  return response.data;
}

export interface UnlockWebhookResponse {
  status: "success";
  strategy_id: number;
  webhook_locked: false;
  noop: boolean;
}

export async function unlockWebhook(
  id: number,
): Promise<UnlockWebhookResponse> {
  const response = await api.post<UnlockWebhookResponse>(
    `/web/strategy/${id}/unlock_webhook`,
  );
  return response.data;
}

export async function listOrders(
  strategy_id: number,
  run_id?: number,
): Promise<StrategyOrder[]> {
  const response = await api.get<{ status: "success"; orders: StrategyOrder[] }>(
    `/web/strategy/${strategy_id}/orders`,
    { params: run_id ? { run_id } : {} },
  );
  return response.data.orders;
}

export async function listRuns(strategy_id: number): Promise<StrategyRun[]> {
  const response = await api.get<{ status: "success"; runs: StrategyRun[] }>(
    `/web/strategy/${strategy_id}/runs`,
  );
  return response.data.runs;
}

export async function listEvents(
  strategy_id: number,
  run_id?: number,
  limit = 200,
): Promise<StrategyEvent[]> {
  const params: Record<string, number> = { limit };
  if (run_id) params.run_id = run_id;
  const response = await api.get<{ status: "success"; events: StrategyEvent[] }>(
    `/web/strategy/${strategy_id}/events`,
    { params },
  );
  return response.data.events;
}

export interface StrategyPosition {
  symbol: string;
  exchange: string;
  product: string;
  net_qty: number;
  side: "long" | "short" | "flat";
  avg_entry_price: number;
  avg_exit_price: number | null;
  ltp: number | null;
  unrealized_pnl: number;
  /** Realized P&L from closed round-trips in the CURRENT run only. */
  realized_pnl: number;
  /** Realized P&L on this (symbol, exchange) across every run of the
   *  strategy — what the Positions tab actually shows in the "Realized"
   *  column so an open position with prior closed round-trips reads
   *  the operator's total earned/lost on that contract. */
  realized_pnl_lifetime?: number;
  last_kind: string;
}

export interface StrategyPositionsResponse {
  status: "success";
  run_id: number | null;
  positions: StrategyPosition[];
  summary?: {
    realized: number;
    unrealized: number;
    total: number;
    /** Sum of pnl_realized across every previous closed run of this
     *  strategy (excludes the run currently being viewed). */
    historical_realized?: number;
    /** Lifetime cumulative realized = historical_realized + this run's
     *  in-flight realized. The number the operator looks at when they've
     *  been running the same strategy for months or years. */
    cumulative_realized?: number;
  };
}

export async function listPositions(
  strategy_id: number,
  run_id?: number,
): Promise<StrategyPositionsResponse> {
  const response = await api.get<StrategyPositionsResponse>(
    `/web/strategy/${strategy_id}/positions`,
    { params: run_id ? { run_id } : {} },
  );
  return response.data;
}

export interface StrategyTrade {
  order_id: number;
  run_id: number;
  leg_id: number;
  kind: string;
  symbol: string;
  exchange: string;
  action: string;
  filled_qty: number;
  avg_fill_price: number;
  trade_value: number;
  broker_order_id: string | null;
  filled_at: string;
}

export async function listTrades(
  strategy_id: number,
  run_id?: number,
): Promise<StrategyTrade[]> {
  const response = await api.get<{ status: "success"; trades: StrategyTrade[] }>(
    `/web/strategy/${strategy_id}/tradebook`,
    { params: run_id ? { run_id } : {} },
  );
  return response.data.trades;
}

// ---------------------------------------------------------------------------
// Phase 10 — live-mode toggles (password re-auth on enable)
// ---------------------------------------------------------------------------

export async function enableLiveMode(
  id: number,
  password: string,
): Promise<{ status: "success"; live_enabled: true; note?: string }> {
  const response = await api.post(`/web/strategy/${id}/enable_live`, { password });
  return response.data;
}

export async function disableLiveMode(
  id: number,
): Promise<{ status: "success"; live_enabled: false; note?: string }> {
  const response = await api.post(`/web/strategy/${id}/disable_live`);
  return response.data;
}

export interface BacktestTrade {
  symbol: string;
  exchange: string;
  qty: number;
  entry_price: number;
  exit_price: number;
  pnl: number;
  pnl_pct: number;
  entry_ts?: number;
  exit_ts?: number;
  entry_ist: string | null;
  exit_ist: string | null;
  hold_minutes: number;
  exit_reason: string;
}

export interface BacktestSkip {
  ts: number;
  ts_ist: string | null;
  reason: string;
  message: string;
}

export interface BacktestSummary {
  starting_cash: number;
  ending_equity: number;
  net_pnl: number;
  return_pct: number;
  closed_trades: number;
  wins: number;
  losses: number;
  scratches: number;
  win_rate_pct: number | null;
  avg_win: number | null;
  avg_loss: number | null;
  profit_factor: number | null;
  gross_profit: number;
  gross_loss: number;
  max_drawdown: number;
  max_drawdown_pct: number;
  skipped: number;
  skip_counts: Record<string, number>;
  history_fetches: number;
}

export interface BacktestJob {
  status: "success" | "error";
  state: "idle" | "running" | "done" | "error";
  job_id?: string;
  strategy_id?: number;
  phase?: string;
  progress?: number;
  months?: number;
  starting_cash?: number;
  persisted?: boolean;
  started_at?: number;
  finished_at?: number;
  error?: string | null;
  ok?: boolean;
  interval?: string;
  ema_fast?: number;
  ema_slow?: number;
  window_start?: string;
  window_end?: string;
  contracts?: Array<{
    symbol: string;
    expiry: string | null;
    bars: number;
    in_master: boolean;
  }>;
  summary?: BacktestSummary;
  trades?: BacktestTrade[];
  skips?: BacktestSkip[];
  equity?: Array<{ time: number; equity: number; cash: number; mtm: number }>;
  logs?: string[];
  missing_series?: string[];
  methodology?: Record<string, string | number>;
}

/** @deprecated use BacktestJob — kept as an alias for the completed payload. */
export type BacktestResult = BacktestJob;

export async function startStrategyBacktest(
  id: number,
  months: number,
  starting_cash: number,
): Promise<BacktestJob> {
  const response = await api.post<BacktestJob>(
    `/web/strategy/${id}/backtest`,
    { months, starting_cash },
    { timeout: 30_000 },
  );
  return response.data;
}

export async function getStrategyBacktest(
  id: number,
): Promise<BacktestJob> {
  const response = await api.get<BacktestJob>(`/web/strategy/${id}/backtest`, {
    timeout: 30_000,
  });
  return response.data;
}

export async function runStrategyBacktest(
  id: number,
  months: number,
  starting_cash: number,
): Promise<BacktestJob> {
  return startStrategyBacktest(id, months, starting_cash);
}
