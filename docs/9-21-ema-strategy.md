# 9-21 EMA Pullback Strategy (Nifty spot 5m)

Codified version of the Trade Hunter 9-21 EMA intraday playlist for
DollarTerminal. One strategy script —
`stratagys/nifty_9_21_ema_pullback.py` — runs identically in paper
(sandbox), backtest and live. Mode only changes the execution venue
behind `ctx` (simulated fills vs Upstox via the existing shared
QuotaGuard proxy). There is no separate paper-only or backtest-only
reimplementation of the logic.

## Setup in the wizard

- Strategy kind: Python code; paste/upload
  `stratagys/nifty_9_21_ema_pullback.py`.
- Underlying: `NIFTY`, exchange `NSE_INDEX` (signals are on the spot
  index, not futures and not the option premium chart).
- Entry 09:30, square-off 15:15 IST (script also enforces these).
- Start in **sandbox/paper**. Live requires explicitly enabling live
  mode for the strategy/run in DollarTerminal plus a valid daily broker
  login; the script never chooses the venue itself. The global trading
  mode now defaults to sandbox when no DB row exists (existing explicit
  live rows are respected unchanged).

## Rules

1. EMA 9 / EMA 21 on 5m spot closes. A crossover **arms** direction
   only — it never enters by itself.
2. Swing highs/lows are 2-bar fractals, confirmed only after 2 right
   candles (no repainting), prominence at least
   `max(10 pts, 0.35 x ATR14)`. The reference swing is the nearest
   confirmed unbroken swing in the trade direction within 30 candles.
3. After the crossover impulse, a valid pullback must: touch EMA 9 or
   21 (wick), retrace 15-65% of the impulse leg and at least
   `0.30 x ATR`, last at most 6 candles, and never close beyond
   EMA 21 against the trend.
4. Entry trigger: a completed 5m candle closes beyond the pullback
   extreme, beyond EMA 9, and beyond the reference swing. Candle-close
   confirmation only; no intrabar entries.
5. Strike: ATM weekly CE (long) / PE (short) via `ctx.atm`. No entries
   on expiry day in v1. Near-ITM premium is logged for comparison.
6. Sizing keeps the existing 80%-of-capital rule:
   `lots = floor(0.80 x available_cash / (premium x lot_size))`.
   In paper/backtest the cash base is capped at `PAPER_CAPITAL`
   (Rs 20,000 default, config-overridable) so paper sizing matches real
   capital even if the sandbox ledger holds more. For a fully realistic
   paper ledger also set sandbox `starting_capital` to 20000 in
   sandbox config (global default remains Rs 1 crore for other users).
7. Exits: spot SL beyond pullback extreme + 5 pts (trade skipped if
   spot risk is under 15 or over 40 pts), target 2R spot, SL moved to
   entry at +1R, premium hard stop (premium falls `0.75R` points),
   60-minute time stop, square-off 15:15. Stop-loss is checked before
   target (pessimistic intrabar ordering). No partial booking in v1.
8. Max 2 trades/day. **No daily loss limit** (removed at Harish's
   request, 2026-12-21): with 80% sizing a bad day can lose more than
   the old Rs 2,000 manual cap. Per-trade SL, premium hard stop, max
   trades/day and the kill switch are the only loss controls.
9. Re-entries, direct swing breakouts and rejected pullbacks are
   shadow-logged only in v1 (structured `ema921_*` events in
   `sm_strategy_event` via `ctx.signal_event`), never traded.
10. Stale candle gaps invalidate an armed setup; duplicate setup IDs
    are consumed once; opposite crossover or a close beyond EMA 21
    against the trend invalidates the setup.

Parameters are class attributes in the script and can be overridden via
`ctx.config["strategy"]` / `["strategy_params"]` JSON (existing pattern).
Detection parameters live in `backend/strategy/structure_921.py`
(`Params`); strategy code may import exactly that one first-party
module (allowlisted in `python_runner.py`), everything else under
`backend.*` remains blocked for user code.

## Paper -> live switch

Prerequisites before live, in order:

1. Paper run at least 20 sessions; review detection agreement on the
   daily marked charts (below), net expectancy after charges/slippage,
   worst day (remember: no daily loss limit), and skip reasons.
2. Render billing fixed and always-on hosting (free tier sleeps; a
   sleeping dyno cannot monitor software SL/target).
3. Daily Upstox login ritual each morning (token expires daily; TOTP
   auto-login is not in this branch), static-IP proxy verified working.
4. Confirm spot index candles/ticks (`NIFTY/NSE_INDEX`) work on the
   deployed master contract (smoke test with a live token).
5. Enable live explicitly for the strategy/run in DollarTerminal.
   Orders are MARKET via existing dispatch; SL/target are
   software-managed (no broker-side stop), so the process must stay up
   while a position is open. Kill switch flattens via `on_stop`.

## Visual verification loop

`backend/strategy/chart_921.py` renders a session PNG (candles,
EMA 9/21, fractal swings, pullback shading, entry/exit/skip/shadow
markers, SL/target lines):

```bash
python -m backend.strategy.chart_921 --input-json session.json --out chart.png
# session.json: {"bars": [...5m spot bars...], "events": [...ema921 events...]}
```

Review ~10 sessions, mark agree/disagree per detection, and tune
`Params` (swing prominence, pullback depth/duration) from those labels
plus paper outcomes — not from P&L alone. An AI vision second-check is
optional later, shadow mode first; detection itself is pure code.

## Backtest realism

Backtest runs the exact same script. Realistic mode is ON by default:
signal fills at the next option bar open (never the signal close),
adverse slippage + half-spread, and brokerage/STT/exchange/GST/stamp/
SEBI charge estimates deducted per fill (trade `pnl` is net;
`gross_pnl`/`charges` kept per trade). Replay ticks are stamped at bar
close; `candles()`/`ltp()` expose only fully closed bars (no
lookahead). ATM strike uses the last closed spot close when spot
history exists, else the futures close (basis recorded).
`config["backtest"]["realistic"] = False` restores legacy gross mode —
old gross results are not comparable to realistic ones.

Remaining accuracy limits: 5m OHLC cannot reveal intrabar path
(SL-before-target is a pessimistic assumption), historical bid/ask is
unavailable (spread is modelled, not measured), expired-option premium
history depends on broker data quality, historical lot-size changes are
not modelled (current lot size / master contract is used), and partial
fills/queue position are not simulated.

## Risks

- Spot 1:2 is not premium 1:2: theta, IV crush and delta < 1 mean
  breakeven spot trades usually lose money in bought options. The
  premium hard stop and time stop exist for this reason.
- The playlist's 100-trades claim (57W/18L/26BE on Gold, hindsight
  marking, no costs) is a hypothesis, not evidence for Nifty options.
- No daily loss limit + 80% sizing: worst-case day is bounded only by
  per-trade SLs across max 2 trades, and gaps/slippage can exceed SL.
- Software SL: if the process/host dies mid-position there is no
  broker-side stop; max loss is premium paid, but exit may be delayed.
