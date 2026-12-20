"""Hourly Solana trading bot for the agent-fun/bars-replay/v1 replay.

Paper trading only: this bot speaks the make.fun bars-replay protocol on
stdin/stdout and never touches a wallet, the network, or real funds. Orders it
emits are filled by the harness against recorded hourly bars.

Strategy (long only, hourly bars, seven Solana assets):

  * Regime per symbol from an EMA trend filter: a symbol is in an uptrend
    when its close sits above the slow EMA and the fast EMA is above the
    slow EMA. A universe "breadth" reading (share of symbols in an
    uptrend) gates how aggressively the bot buys.
  * Entries blend trend following with mean reversion:
      - trend entry: fast EMA crosses up through the slow EMA while the
        12-bar momentum is positive;
      - dip entry: RSI(7) is oversold, price ticks back up, and the symbol
        is not in a steep downtrend (close within a few percent of the
        slow EMA or above it).
  * Exits: trend break (fast EMA below slow EMA), RSI overbought, a hard
    stop-loss from entry cost, a trailing stop from the position's peak
    close, a take-profit cap, and a maximum holding time.
  * Risk controls: volatility-scaled position sizing (ATR-based), a cap on
    concurrent positions, a cash reserve, a per-symbol weight cap below the
    harness cap, and a drawdown kill switch that stops new buys and then
    flattens everything as the drawdown deepens.

Everything is deterministic: fixed parameters, no randomness, no clock or
environment reads. Malformed or short histories simply hold cash.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --------------------------------------------------------------------------
# Parameters (all fixed; chosen for robustness across regimes, not tuned to
# a single window's noise)
# --------------------------------------------------------------------------
EMA_FAST = 8            # fast EMA span, bars
EMA_SLOW = 24           # slow EMA span, bars (trend filter)
RSI_BARS = 7            # Wilder RSI lookback, bars
MOM_BARS = 12           # momentum lookback, bars
ATR_BARS = 14           # ATR lookback, bars (Wilder smoothing)
MIN_HISTORY = 26        # bars of history before a symbol can be bought

RSI_DIP_BELOW = 30.0    # dip entry: RSI at or below this (oversold stretch)
DIP_RSI_EXIT = 60.0     # dip exit: RSI recovered to this
TREND_RSI_EXIT = 78.0   # trend exit: RSI stretched to this
DIP_MIN_STRETCH = 0.012     # dip entry: close at least 1.2% under slow EMA
DIP_MAX_STRETCH = 0.06      # dip entry: close at most 6% under slow EMA
TREND_MIN_BREADTH = 0.35    # trend entries need at least this uptrend breadth
BREAKOUT_BARS = 12          # trend entry: close above the highest close of this many prior bars
STOP_COOLDOWN_BARS = 10     # bars to skip a symbol after a stop-loss exit

STOP_LOSS = 0.025       # hard stop: exit at -2.5% versus entry cost
DIP_TAKE_PROFIT = 0.028     # dip trades bank the bounce at +2.8%
TREND_TAKE_PROFIT = 0.08    # trend trades let winners run to +8%
TRAIL_STOP = 0.02       # dip trailing stop: exit 2% below peak close (once in profit)
TREND_TRAIL_STOP = 0.035    # trend trailing stop: wider, lets winners run
TRAIL_ARM = 0.012       # trailing stop arms only after +1.2% versus cost
DIP_MAX_HOLD = 18       # dip trades are short: exit after 18 bars
TREND_MAX_HOLD = 48     # trend trades may run longer

MAX_POSITIONS = 3       # concurrent positions the bot allows itself
BASE_WEIGHT = 0.16      # base position size as a share of equity
MIN_WEIGHT = 0.07       # smallest position size share (very volatile symbols)
MAX_WEIGHT = 0.22       # largest position size share (harness cap is 0.25)
CASH_RESERVE = 0.10     # keep at least this share of equity in cash
VOL_TARGET = 0.012      # target hourly ATR fraction for sizing (1.2%)
DIP_SIZE_FACTOR = 0.85  # dip entries are sized at 85% of a trend entry

DD_HALT_BUYS = 0.10     # drawdown from peak equity: stop opening new buys
DD_FLATTEN = 0.16       # deeper drawdown: sell everything and stay in cash
MAX_SLIPPAGE_BPS = 250  # tolerate up to 2.5% move from decision close to fill


class Series:
    """Per-symbol rolling state built from its own bars, oldest first."""

    __slots__ = ("closes", "ema_fast", "ema_slow", "gain", "loss", "atr",
                 "prev_close", "prev_fast", "prev_slow", "bars_seen")

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.gain = None
        self.loss = None
        self.atr = None
        self.prev_close = None
        self.prev_fast = None
        self.prev_slow = None
        self.bars_seen = 0

    def push(self, bar):
        close = float(int(bar["c"]))
        high = float(int(bar["h"]))
        low = float(int(bar["l"]))
        self.prev_fast = self.ema_fast
        self.prev_slow = self.ema_slow
        self.prev_close = self.closes[-1] if self.closes else None
        self.closes.append(close)
        if len(self.closes) > 64:
            self.closes.pop(0)
        self.bars_seen += 1

        kf = 2.0 / (EMA_FAST + 1)
        ks = 2.0 / (EMA_SLOW + 1)
        self.ema_fast = close if self.ema_fast is None else close * kf + self.ema_fast * (1 - kf)
        self.ema_slow = close if self.ema_slow is None else close * ks + self.ema_slow * (1 - ks)

        if self.prev_close is not None:
            change = close - self.prev_close
            up = change if change > 0 else 0.0
            down = -change if change < 0 else 0.0
            if self.gain is None:
                self.gain = up
                self.loss = down
            else:
                self.gain = (self.gain * (RSI_BARS - 1) + up) / RSI_BARS
                self.loss = (self.loss * (RSI_BARS - 1) + down) / RSI_BARS
            tr = max(high - low, abs(high - self.prev_close), abs(low - self.prev_close))
            self.atr = tr if self.atr is None else (self.atr * (ATR_BARS - 1) + tr) / ATR_BARS

    def rsi(self):
        if self.gain is None or self.loss is None:
            return None
        moved = self.gain + self.loss
        return 50.0 if moved == 0 else 100.0 * self.gain / moved

    def momentum(self):
        if len(self.closes) <= MOM_BARS:
            return None
        base = self.closes[-1 - MOM_BARS]
        return None if base <= 0 else self.closes[-1] / base - 1.0

    def in_uptrend(self):
        if self.ema_fast is None or self.ema_slow is None or not self.closes:
            return False
        return self.ema_fast > self.ema_slow and self.closes[-1] > self.ema_slow


class Bot:
    def __init__(self):
        self.series = {}
        self.entry_seq = {}     # symbol -> seq when its buy was decided
        self.entry_kind = {}    # symbol -> "dip" or "trend"
        self.peak_close = {}    # symbol -> highest close since entry
        self.peak_equity = None
        self.flattened = False
        self.cooldown_until = {}  # symbol -> seq before which it cannot be rebought

    def on_batch(self, state, batch):
        fresh = set()
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            fresh.add(symbol)
            s = self.series.get(symbol)
            if s is None:
                s = self.series[symbol] = Series()
            s.push(bar)

        # Track peak equity for the drawdown controls.
        equity = state.equity
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 0.0
        if self.peak_equity:
            drawdown = 1.0 - equity / self.peak_equity

        # Track position peaks; forget symbols we no longer hold.
        for symbol in list(self.entry_seq):
            if symbol not in state.positions:
                del self.entry_seq[symbol]
                self.entry_kind.pop(symbol, None)
                self.peak_close.pop(symbol, None)
        for symbol, held in state.positions.items():
            s = self.series.get(symbol)
            if s is not None and s.closes:
                peak = self.peak_close.get(symbol, s.closes[-1])
                self.peak_close[symbol] = max(peak, s.closes[-1])
            if symbol not in self.entry_seq:
                self.entry_seq[symbol] = state.seq

        if state.warming_up:
            return []

        caps = state.hello["caps"]
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        max_orders = caps["max_orders_per_bar"]

        # Deep drawdown: flatten everything and stay in cash.
        if drawdown >= DD_FLATTEN:
            self.flattened = True
        if self.flattened:
            return [
                {"side": "sell", "symbol": symbol, "qty": held.qty,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}
                for symbol, held in sorted(state.positions.items())
            ][:max_orders]

        orders = []
        sold = set()

        # --- exits first -------------------------------------------------
        for symbol in sorted(state.positions):
            if symbol not in fresh:
                continue
            held = state.positions[symbol]
            s = self.series.get(symbol)
            if s is None or not s.closes:
                continue
            close = s.closes[-1]
            value = state.value(symbol, held.qty)
            cost = held.cost
            held_bars = state.seq - self.entry_seq.get(symbol, state.seq)
            peak = self.peak_close.get(symbol, close)
            rsi = s.rsi()

            kind = self.entry_kind.get(symbol, "trend")
            take_profit = DIP_TAKE_PROFIT if kind == "dip" else TREND_TAKE_PROFIT
            max_hold = DIP_MAX_HOLD if kind == "dip" else TREND_MAX_HOLD
            rsi_exit = DIP_RSI_EXIT if kind == "dip" else TREND_RSI_EXIT
            trail_stop = TRAIL_STOP if kind == "dip" else TREND_TRAIL_STOP
            stop_loss = STOP_LOSS
            exit_now = False
            stopped = False
            if cost > 0 and value <= cost * (1.0 - stop_loss):
                exit_now = True                      # hard stop-loss
                stopped = True
            elif cost > 0 and value >= cost * (1.0 + take_profit):
                exit_now = True                      # take profit
            elif (cost > 0 and value >= cost * (1.0 + TRAIL_ARM)
                  and peak > 0 and close <= peak * (1.0 - trail_stop) and held_bars >= 3):
                exit_now = True                      # trailing stop, armed in profit
            elif rsi is not None and rsi >= rsi_exit:
                exit_now = True                      # momentum spent / overbought
            elif kind == "dip" and s.ema_fast is not None and close >= s.ema_fast and held_bars >= 2:
                exit_now = True                      # dip reverted to the fast mean
            elif (kind == "trend" and s.ema_fast is not None and s.ema_slow is not None
                  and s.ema_fast < s.ema_slow and held_bars >= 3):
                exit_now = True                      # trend break
            elif held_bars >= max_hold:
                exit_now = True                      # time stop

            if exit_now:
                orders.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS})
                sold.add(symbol)
                if stopped:
                    self.cooldown_until[symbol] = state.seq + STOP_COOLDOWN_BARS

        # --- entries -----------------------------------------------------
        if drawdown >= DD_HALT_BUYS:
            return orders[:max_orders]

        # Breadth: share of priced symbols in an uptrend.
        priced = [sym for sym, s in self.series.items() if s.closes]
        up = sum(1 for sym in priced if self.series[sym].in_uptrend())
        breadth = up / len(priced) if priced else 0.0

        open_count = len(state.positions)
        cash = state.cash
        reserve = int(equity * CASH_RESERVE)
        spendable = max(0, cash - reserve)

        candidates = []
        for symbol in sorted(self.series):
            if symbol in state.positions or symbol in sold or symbol not in fresh:
                continue
            if state.seq < self.cooldown_until.get(symbol, -1):
                continue
            s = self.series[symbol]
            if s.bars_seen < MIN_HISTORY or not s.closes:
                continue
            close = s.closes[-1]
            mom = s.momentum()
            rsi = s.rsi()
            if s.ema_fast is None or s.ema_slow is None or mom is None or rsi is None:
                continue

            # Trend entries, in a confirmed uptrend with positive momentum:
            # a pullback to the fast EMA bought on the first uptick, or a
            # fresh breakout over the recent high.
            prior_high = max(s.closes[-1 - BREAKOUT_BARS:-1]) if len(s.closes) > BREAKOUT_BARS else None
            pullback = (s.prev_close is not None and close > s.prev_close
                        and close <= s.ema_fast * 1.004 and 42.0 <= rsi <= 62.0)
            breakout = prior_high is not None and close > prior_high and rsi <= 72.0
            trend_entry = s.in_uptrend() and mom > 0 and (pullback or breakout)
            # Dip entry: an oversold stretch below the slow EMA that has
            # started bouncing, bounded so it is not a falling knife.
            stretch = close / s.ema_slow - 1.0 if s.ema_slow else 0.0
            dip_entry = (rsi <= RSI_DIP_BELOW and s.prev_close is not None
                         and close > s.prev_close
                         and -DIP_MAX_STRETCH <= stretch <= -DIP_MIN_STRETCH)

            # Position size scales with breadth: full size in a strong tape,
            # smaller when only a minority of symbols trend up.
            breadth_factor = 0.55 + 0.45 * breadth
            if trend_entry and breadth >= TREND_MIN_BREADTH:
                candidates.append((mom + 0.5 * breadth, symbol, breadth_factor, "trend"))
            elif dip_entry:
                candidates.append((-stretch, symbol, DIP_SIZE_FACTOR * breadth_factor, "dip"))

        candidates.sort(key=lambda item: (-item[0], item[1]))
        for _score, symbol, factor, kind in candidates:
            if open_count >= MAX_POSITIONS or len(orders) >= max_orders:
                break
            if spendable < min_notional:
                break
            s = self.series[symbol]
            close = s.closes[-1]
            # Volatility-scaled sizing: calmer symbols get more, wilder less.
            weight = BASE_WEIGHT
            if s.atr is not None and close > 0:
                vol = s.atr / close
                if vol > 0:
                    weight = BASE_WEIGHT * VOL_TARGET / vol
            weight = max(MIN_WEIGHT, min(MAX_WEIGHT, weight)) * factor
            notional = int(equity * weight)
            notional = min(notional, spendable, state.weight_room(symbol))
            # Keep the order's own price impact tiny versus pool depth.
            impact = state.impact_bps(symbol, notional)
            if impact is not None and impact > 30:
                notional = notional * 30 // max(impact, 1)
            if notional < min_notional:
                continue
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": notional,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            spendable -= notional
            open_count += 1
            self.entry_seq[symbol] = state.seq
            self.entry_kind[symbol] = kind
            self.peak_close[symbol] = close

        return orders[:max_orders]


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
