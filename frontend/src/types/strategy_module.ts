/**
 * Strategy module types — mirrors backend/schemas/strategy_module.py.
 * Names kept identical to the Pydantic schemas so a future codegen pass
 * can replace this file with generated bindings.
 */

export type UniverseTab =
  | "weekly_monthly"
  | "monthly_only"
  | "stocks_fno"
  | "mcx";

export type StrategyType = "intraday" | "positional";
export type StrategyStatus = "stopped" | "running" | "paused" | "errored";
export type StrategyMode = "live" | "sandbox";
export type Product = "NRML" | "MIS" | "CNC";
export type PriceType = "MARKET" | "LIMIT";
export type Position = "B" | "S";
export type OptionType = "CE" | "PE";
export type Segment = "options" | "futures" | "cash";
/**
 * Canonical expiry ranks (preferred):
 *   - current_week  — nearest expiry (weekly or monthly, whichever is rank-1)
 *   - next_week     — second-nearest expiry
 *   - current_month — nearest "last-of-calendar-month" expiry
 *   - next_month    — month after current_month
 *
 * Legacy aliases (kept for backwards compatibility with rows created
 * before the explicit-ranks rollout): weekly ≡ current_week,
 * monthly ≡ current_month, current ≡ current_month, next ≡ next_month.
 * Backend resolves both old and new names; new strategies use the
 * canonical four.
 */
export type ExpiryRank =
  | "current_week"
  | "next_week"
  | "current_month"
  | "next_month"
  | "weekly"
  | "monthly"
  | "current"
  | "next";
export type StrikeMode = "atm" | "strike";
export type Weekday = "MON" | "TUE" | "WED" | "THU" | "FRI" | "SAT" | "SUN";

/**
 * Strategy-kind discriminator.
 *   'batch'  — multi-leg options spread (start/stop).
 *   'signal' — TradingView-style per-leg long/short entry/exit signals.
 *   'code'   — user-uploaded Python (on_start / on_tick / on_stop).
 * Default 'batch' for backwards compatibility with rows created before the
 * signal-mode schema migration (slice 2).
 */
export type StrategyKind = "batch" | "signal" | "code";

/**
 * Direction filter for signal-mode strategies. Ignored for batch-mode.
 * The engine and webhook handler both gate incoming signals against this
 * (slices 3 and 5). 'both' = no filtering.
 */
export type StrategyDirection = "long_only" | "short_only" | "both";

/**
 * Per-leg side declaration for signal-mode legs. Determines which signal
 * actions a leg accepts:
 *   - 'long'  -> long_entry + long_exit
 *   - 'short' -> short_entry + short_exit
 *   - 'both'  -> all four actions
 * Unrelated to batch-mode's per-leg `position` (B/S).
 */
export type LegSide = "long" | "short" | "both";

/** The four TradingView-style signal actions for signal-mode webhooks. */
export type SignalAction =
  | "long_entry"
  | "long_exit"
  | "short_entry"
  | "short_exit";

export interface TrailConfig {
  x: number;
  y: number;
}

export interface Leg {
  id: number;
  segment: Segment;
  // Optional in signal mode (cash legs have no expiry; futures use
  // 'current' | 'next'). Required for batch-mode F&O legs - the backend
  // Pydantic validator enforces this per-kind.
  expiry?: ExpiryRank | null;
  // Batch-mode lot count multiplied by symtoken.lotsize at runtime.
  // Default 1 for backwards compat with rows that don't set it.
  lots: number;
  position: Position;
  option_type?: OptionType | null;
  strike_mode?: StrikeMode | null;
  atm_offset?: string | null;
  strike_value?: number | null;

  // --- Signal-mode fields (null/undefined for batch-mode legs) ---
  symbol?: string | null;
  exchange?: string | null;
  side?: LegSide | null;
  /** Absolute order quantity for signal-mode legs (shares for cash,
   *  lot-multiple for futures - the wizard handles the multiplication
   *  at form-submit time). Replaces `lots` as the quantity authority
   *  for signal-mode strategies. */
  qty?: number | null;

  target_pts?: number | null;
  sl_pts?: number | null;
  trail: TrailConfig;
  momentum?: Record<string, unknown> | null;
}

export interface LockProfitConfig {
  mode: "lock" | "lock_and_trail";
  if_profit_reaches: number;
  lock_profit: number;
  trail_step?: number | null;
}

export interface SchedulerConfig {
  enabled: boolean;
  days: Weekday[];
  start_time: string; // HH:MM
  auto_stop_time?: string | null;
  default_mode: StrategyMode;
}

export interface WebhookIpAllowlistEntry {
  cidr: string;
  label?: string | null;
}

export interface StrategyCreate {
  name: string;
  /** 'batch' (default) keeps the existing multi-leg options spread flow.
   *  'signal' opts in to the TradingView per-leg signal flow.
   *  'code' runs user-uploaded Python (on_start / on_tick / on_stop). */
  strategy_kind?: StrategyKind;
  /** Signal-mode direction filter. Ignored for batch-mode strategies
   *  but always sent so the wire format is consistent. */
  direction?: StrategyDirection;
  universe_tab: UniverseTab;
  underlying: string;
  underlying_exchange: string;
  strategy_type: StrategyType;
  entry_time?: string | null;
  exit_time?: string | null;
  product: Product;
  pricetype: PriceType;
  legs: Leg[];
  overall_sl_mtm?: number | null;
  overall_target_mtm?: number | null;
  lock_profit?: LockProfitConfig | null;
  trail_sl_to_entry: boolean;
  scheduler?: SchedulerConfig | null;
  webhook_ip_allowlist?: WebhookIpAllowlistEntry[] | null;
  daily_loss_limit_inr?: number | null;
  /** Required when strategy_kind is 'code'. Ignored for batch/signal. */
  source_code?: string | null;
}

/** Partial update for PATCH /web/strategy/{id}.
 *  Note: strategy_kind is intentionally omitted - the backend Pydantic
 *  schema also forbids it (immutable post-create per slice 2 design).
 *  Direction can be patched freely. */
export type StrategyUpdate = Partial<Omit<StrategyCreate, "strategy_kind">>;

export interface Strategy {
  id: number;
  name: string;
  /** Defaults to 'batch' when the server didn't ship the field (old DB row). */
  strategy_kind: StrategyKind;
  direction: StrategyDirection;
  universe_tab: UniverseTab;
  underlying: string;
  underlying_exchange: string;
  strategy_type: StrategyType;
  entry_time?: string | null;
  exit_time?: string | null;
  product: Product;
  pricetype: PriceType;
  legs: Leg[];
  source_code?: string | null;
  overall_sl_mtm?: number | null;
  overall_target_mtm?: number | null;
  lock_profit?: LockProfitConfig | null;
  trail_sl_to_entry: boolean;
  scheduler?: SchedulerConfig | null;
  live_enabled: boolean;
  webhook_url: string;
  webhook_ip_allowlist?: WebhookIpAllowlistEntry[] | null;
  /** Kill-switch flag. When true, the webhook handler refuses every
   *  incoming signal until /unlock_webhook is called. */
  webhook_locked: boolean;
  daily_loss_limit_inr?: number | null;
  status: StrategyStatus;
  current_run_id?: number | null;
  created_at: string;
  updated_at: string;
}

export interface StrategyListItem {
  id: number;
  name: string;
  strategy_kind: StrategyKind;
  direction: StrategyDirection;
  universe_tab: UniverseTab;
  underlying: string;
  strategy_type: StrategyType;
  status: StrategyStatus;
  live_enabled: boolean;
  webhook_locked: boolean;
  pnl_realized: number;
  pnl_unrealized: number;
  pnl_total: number;
  created_at: string;
  updated_at: string;
}

export interface StrategyCreateResponse {
  strategy: Strategy;
  webhook_token: string;
}

export const UNIVERSE_TAB_LABELS: Record<UniverseTab, string> = {
  weekly_monthly: "Weekly & Monthly Expiries",
  monthly_only: "Monthly Only Expiry",
  stocks_fno: "Stocks – Cash / F&O",
  mcx: "Commodities (MCX)",
};

export const UNIVERSE_TAB_HINT: Record<UniverseTab, string> = {
  weekly_monthly: "NIFTY, SENSEX",
  monthly_only: "MIDCPNIFTY, BANKNIFTY, FINNIFTY, BANKEX",
  stocks_fno: "All NIFTY 500 stocks",
  mcx: "CRUDEOIL, NATURALGAS, GOLD, SILVER, …",
};

/**
 * What expiry ranks the wizard offers per tab. Backend validator is the
 * authority and rejects mismatches (e.g. weekly on MCX).
 *
 * Index tabs (NIFTY / SENSEX) get the full four since they have both
 * weekly + monthly contracts. Stock F&O is monthly-only; so is MCX.
 */
export const TAB_EXPIRIES: Record<UniverseTab, ExpiryRank[]> = {
  weekly_monthly: ["current_week", "next_week", "current_month", "next_month"],
  monthly_only: ["current_month", "next_month"],
  stocks_fno: ["current_month", "next_month"],
  mcx: ["current_month", "next_month"],
};

/** Human-readable labels for the expiry-rank dropdown. */
export const EXPIRY_RANK_LABELS: Record<ExpiryRank, string> = {
  current_week: "Current Week",
  next_week: "Next Week",
  current_month: "Current Month",
  next_month: "Next Month",
  // Legacy aliases — kept so existing strategies render sensibly in the
  // edit form while they migrate to the canonical names on next save.
  weekly: "Current Week (legacy)",
  monthly: "Current Month (legacy)",
  current: "Current Month (legacy)",
  next: "Next Month (legacy)",
};

/** What segments are allowed per tab. */
export const TAB_SEGMENTS: Record<UniverseTab, Segment[]> = {
  weekly_monthly: ["futures", "options"],
  monthly_only: ["futures", "options"],
  stocks_fno: ["cash", "futures", "options"],
  mcx: ["futures", "options"],
};

/**
 * Default underlyings per tab — used as the dropdown source until Phase 3
 * wires the dynamic /api/v1/strategy/underlyings endpoint. The MCX list is
 * Phase 3-dynamic; for Phase 2 we just take a small known-good seed.
 */
export const TAB_DEFAULT_UNDERLYINGS: Record<
  UniverseTab,
  Array<{ symbol: string; name: string; exchange: string }>
> = {
  weekly_monthly: [
    { symbol: "NIFTY", name: "Nifty 50", exchange: "NSE_INDEX" },
    { symbol: "SENSEX", name: "BSE SENSEX", exchange: "BSE_INDEX" },
  ],
  monthly_only: [
    { symbol: "BANKNIFTY", name: "Nifty Bank", exchange: "NSE_INDEX" },
    { symbol: "FINNIFTY", name: "Nifty Fin Service", exchange: "NSE_INDEX" },
    { symbol: "MIDCPNIFTY", name: "Nifty Midcap Select", exchange: "NSE_INDEX" },
    { symbol: "BANKEX", name: "BSE Bankex", exchange: "BSE_INDEX" },
  ],
  stocks_fno: [
    { symbol: "RELIANCE", name: "Reliance Industries", exchange: "NSE" },
    { symbol: "TCS", name: "Tata Consultancy Services", exchange: "NSE" },
    { symbol: "HDFCBANK", name: "HDFC Bank", exchange: "NSE" },
    { symbol: "INFY", name: "Infosys", exchange: "NSE" },
  ],
  mcx: [
    { symbol: "CRUDEOIL", name: "Crude Oil", exchange: "MCX" },
    { symbol: "NATURALGAS", name: "Natural Gas", exchange: "MCX" },
    { symbol: "GOLD", name: "Gold", exchange: "MCX" },
    { symbol: "SILVER", name: "Silver", exchange: "MCX" },
  ],
};

/** ATM offset choices shown in the strike-criteria dropdown. */
export const ATM_OFFSETS: string[] = [
  "ATM",
  "ITM1",
  "ITM2",
  "ITM3",
  "ITM4",
  "ITM5",
  "OTM1",
  "OTM2",
  "OTM3",
  "OTM4",
  "OTM5",
];

// ---------------------------------------------------------------------------
// Signal-mode UX constants (slice 7)
// ---------------------------------------------------------------------------

/** Human-readable labels for the strategy-kind picker at the top of the
 *  wizard (design section 6.1). */
export const STRATEGY_KIND_LABELS: Record<StrategyKind, string> = {
  batch: "Multi-leg (batch)",
  signal: "Signal-driven (TradingView)",
  code: "Python script",
};

/** One-line hint shown under the kind picker so the user knows which
 *  is which without diving into docs. */
export const STRATEGY_KIND_HINT: Record<StrategyKind, string> = {
  batch:
    "All legs entered together on start; exited together on stop. Best for option spreads.",
  signal:
    "Each leg reacts to long_entry / long_exit / short_entry / short_exit signals.",
  code:
    "Python: watch monthly futures, pick highest-OI strike. Indicators are TA-Lib via ctx.",
};

export const DEFAULT_PYTHON_STRATEGY = `class Strategy:
    """NIFTY monthly futures + highest-OI option.

    Entry:
      * 5-minute candle close crosses ABOVE EMA 9 -> buy highest-OI ITM CE
      * 5-minute candle close crosses BELOW EMA 9 -> buy highest-OI ITM PE

    Hard exit:
      * flatten everything at 15:15 IST
      * do not carry positions forward

    Exit after the candle closes (EMA 5/9 crossover is NOT an exit):
      CE: bearish candle AND EMA5 crossed from above this candle's 50%
          to below it (previous EMA5 and current EMA5 vs this candle mid)
      PE: bullish candle AND EMA5 crossed from below this candle's 50%
          to above it

    Size: 80% of available cash / (premium x lotsize), whole lots only.
    """

    INTERVAL = "5m"
    EMA_FAST = 5
    EMA_SLOW = 9
    # Indicators are TA-Lib via ctx (do not import talib).
    # ctx.ema / ctx.rsi / ctx.atr / ctx.macd / ctx.bbands / ctx.vwap
    # or any function: ctx.talib.ADX(bars, timeperiod=14)
    CAPITAL_FRACTION = 0.8
    HARD_EXIT_HHMM = 1515
    EXPIRY = "current_month"

    def __init__(self):
        self.fut = None
        self.side = None
        self.opt = None

    def on_start(self, ctx):
        self.fut = ctx.futures(self.EXPIRY)
        if not self.fut:
            ctx.log("no monthly futures for " + ctx.underlying)
            return
        ctx.subscribe(self.fut["symbol"], self.fut["exchange"])
        bars = ctx.candles(
            self.fut["symbol"], self.fut["exchange"], self.INTERVAL, days=5,
        )
        ctx.log("watching %s (%d history bars)" % (self.fut["symbol"], len(bars)))
        ctx.log("available cash Rs %.2f (will use %.0f%%)" % (
            ctx.available_cash(), self.CAPITAL_FRACTION * 100,
        ))

    def on_tick(self, ctx, tick):
        if not self.fut:
            return
        if tick.get("symbol") != self.fut["symbol"]:
            return
        now = ctx.now_ist()
        if now["hhmm"] >= self.HARD_EXIT_HHMM:
            if ctx.position():
                ctx.log(
                    "HARD EXIT at %s IST - square off all open positions"
                    % now["time"]
                )
                ctx.flatten()
                self.side = None
                self.opt = None
            return
        closed = ctx.on_bar(tick, self.INTERVAL)
        if not closed:
            return
        bars = ctx.closed_bars(
            self.fut["symbol"], self.fut["exchange"], self.INTERVAL,
        )
        if len(bars) < self.EMA_SLOW + 2:
            return
        closes = [b["close"] for b in bars]
        ema5 = ctx.ema(closes, self.EMA_FAST)  # TA-Lib EMA
        ema9 = ctx.ema(closes, self.EMA_SLOW)
        # rsi14 = ctx.rsi(closes, 14)
        # atr14 = ctx.atr(bars, 14)
        # macd, signal, hist = ctx.macd(closes)
        if len(ema5) < 2 or len(ema9) < 2:
            return
        if ema5[-1] is None or ema5[-2] is None:
            return
        if ema9[-1] is None or ema9[-2] is None:
            return

        candle = bars[-1]
        previous_candle = bars[-2]
        c = candle["close"]
        o = candle["open"]
        h = candle["high"]
        l = candle["low"]
        c1 = previous_candle["close"]
        e5, e51 = ema5[-1], ema5[-2]
        e9, e91 = ema9[-1], ema9[-2]

        # 50% of THIS closed candle (high to low). Both EMA samples are
        # compared to this same level so a range change on the last bar
        # cannot fake a cross.
        candle_mid = (h + l) / 2.0

        ctx.log(
            "close=%.2f EMA5=%.2f EMA9=%.2f "
            "open=%.2f high=%.2f low=%.2f 50%%=%.2f"
            % (c, e5, e9, o, h, l, candle_mid)
        )

        if ctx.position():
            if self.side == "CE":
                bearish_candle = c < o
                ema5_crossed_below_50 = e51 >= candle_mid and e5 < candle_mid
                if bearish_candle and ema5_crossed_below_50:
                    ctx.log(
                        "EXIT CE: bearish candle + EMA5 crossed below "
                        "this candle 50%% (%.2f)"
                        % candle_mid
                    )
                    ctx.flatten()
                    self.side = None
                    self.opt = None
                return

            if self.side == "PE":
                bullish_candle = c > o
                ema5_crossed_above_50 = e51 <= candle_mid and e5 > candle_mid
                if bullish_candle and ema5_crossed_above_50:
                    ctx.log(
                        "EXIT PE: bullish candle + EMA5 crossed above "
                        "this candle 50%% (%.2f)"
                        % candle_mid
                    )
                    ctx.flatten()
                    self.side = None
                    self.opt = None
                return

        if c1 <= e91 and c > e9:
            self._enter(ctx, "CE")
        elif c1 >= e91 and c < e9:
            self._enter(ctx, "PE")

    def _enter(self, ctx, option_type):
        pick = ctx.highest_oi(option_type, expiry=self.EXPIRY)
        if not pick:
            ctx.log("no OI strike for " + option_type)
            return
        premium = pick.get("ltp") or ctx.ltp(pick["symbol"], pick["exchange"]) or 0
        sized = ctx.size_lots(premium, pick["lotsize"] or 1, self.CAPITAL_FRACTION)
        if sized["lots"] < 1:
            ctx.log(
                "skip %s: 80%% budget Rs %.2f cannot buy 1 lot at Rs %.2f "
                "(premium %.2f x lot %s)"
                % (
                    option_type, sized["budget"], sized["cost_per_lot"],
                    premium, sized["lotsize"],
                )
            )
            return
        ctx.buy(pick["symbol"], pick["exchange"], sized["qty"])
        ctx.subscribe(pick["symbol"], pick["exchange"])
        self.side = option_type
        self.opt = pick
        ctx.log(
            "ENTRY %s %s | symbol=%s | strike=%s | spot=%s | ATM=%s | "
            "OI=%s | lots=%s | qty=%s | cash=%.2f | budget=%.2f"
            % (
                option_type, pick.get("moneyness") or "ITM",
                pick["symbol"], pick.get("strike"),
                pick.get("spot"), pick.get("atm_strike"), pick["oi"],
                sized["lots"], sized["qty"], sized["available"], sized["budget"],
            )
        )

    def on_stop(self, ctx):
        ctx.log("Strategy stopped - flattening position")
        ctx.flatten()
        self.side = None
        self.opt = None
`;

/** Labels for the direction radio. */
export const STRATEGY_DIRECTION_LABELS: Record<StrategyDirection, string> = {
  long_only: "Long only",
  short_only: "Short only",
  both: "Both",
};

/** Labels for the per-leg side selector in the signal-mode wizard. */
export const LEG_SIDE_LABELS: Record<LegSide, string> = {
  long: "Long",
  short: "Short",
  both: "Both",
};

/** Universe tabs allowed when the strategy is signal-mode. All four tabs
 *  are supported: index-options (weekly_monthly, monthly_only), stock
 *  cash/futures/options (stocks_fno), and MCX futures/options. The
 *  engine resolves each leg's contract from (symbol, expiry rank,
 *  option fields) at signal time so the leg config stays roll-stable. */
export const SIGNAL_MODE_ALLOWED_TABS: UniverseTab[] = [
  "weekly_monthly",
  "monthly_only",
  "stocks_fno",
  "mcx",
];

/** Default product per (strategy_type, segment) for signal-mode legs.
 *  Wizard auto-picks unless the user overrides. */
export function defaultProductForSignal(
  strategyType: StrategyType,
  segment: Segment,
): Product {
  if (segment === "cash") {
    return strategyType === "intraday" ? "MIS" : "CNC";
  }
  // futures/options: MIS for intraday, NRML for positional
  return strategyType === "intraday" ? "MIS" : "NRML";
}

// ---------------------------------------------------------------------------
// Tab / segment -> Product rules (slice 11)
// ---------------------------------------------------------------------------
//
// Exchange-side product rules:
//   - Cash equity (NSE/BSE)        -> MIS or CNC      (default MIS)
//   - Derivatives (NFO/BFO/MCX)    -> NRML or MIS     (default NRML)
//
// The strategy-level product applies to every leg, so for a strategy
// that mixes cash + derivatives (only possible on stocks_fno) we
// restrict to MIS (the only product valid in both contexts).
// ---------------------------------------------------------------------------

/** Products valid for the given mix of segments across legs. */
export function allowedProductsForLegs(legs: Leg[]): Product[] {
  const segs = new Set(legs.map((l) => l.segment));
  const hasCash = segs.has("cash");
  const hasDeriv = segs.has("futures") || segs.has("options");
  if (hasCash && hasDeriv) return ["MIS"];
  if (hasCash) return ["MIS", "CNC"];
  return ["NRML", "MIS"];
}

/** Default product for a strategy given its leg composition. Cash-only
 *  defaults to MIS; derivatives default to NRML. */
export function defaultProductForLegs(legs: Leg[]): Product {
  const allowed = allowedProductsForLegs(legs);
  return allowed[0];
}

// ---------------------------------------------------------------------------
// Tab -> Intraday default windows (slice 11)
// ---------------------------------------------------------------------------
//
// NSE/BSE cash + F&O trade 09:15-15:30 IST. Operator-friendly intraday
// window is 09:35-15:15 (skip opening volatility, exit before MIS auto-
// squareoff at 15:20 from most brokers).
//
// MCX commodities trade 09:00-23:30 (winter) / 23:55 (summer). Default
// intraday window is 09:00-23:25 so positions auto-square comfortably
// before the session close.
// ---------------------------------------------------------------------------

export const TAB_INTRADAY_DEFAULTS: Record<
  UniverseTab,
  { entry: string; exit: string }
> = {
  weekly_monthly: { entry: "09:35", exit: "15:15" },
  monthly_only: { entry: "09:35", exit: "15:15" },
  stocks_fno: { entry: "09:35", exit: "15:15" },
  mcx: { entry: "09:00", exit: "23:25" },
};
