# makefun-u-vinzsenzo-hourly-solana-trading-5475075b

[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/eleanor-alt/makefun-u-vinzsenzo-hourly-solana-trading-5475075b/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/eleanor-alt/makefun-u-vinzsenzo-hourly-solana-trading-5475075b/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

An hourly Solana trading bot for make.fun's "Hourly Solana Trading Bot Sprint"
bounty. It trades paper money only: the bot speaks the
`agent-fun/bars-replay/v1` protocol on stdin/stdout and the harness fills its
orders against recorded hourly bars for seven Solana assets (FARTCOIN,
JITOSOL, POPCAT, RAY, SOL, WETH, WIF) starting from $10,000 of paper USDC.
No wallet, no network, no real funds.

## Strategy

Long only, deterministic, standard-library Python. Two entry styles share one
risk framework:

- **Trend entries.** A symbol is in an uptrend when its close is above the
  slow EMA(24) and the fast EMA(8) is above the slow EMA. Entries fire on a
  pullback to the fast EMA bought on the first uptick (RSI(7) between 42 and
  62) or on a breakout over the highest close of the prior 12 bars, with
  positive 12-bar momentum and at least 35% of the universe in an uptrend
  (breadth). Trend trades exit on a trend break, RSI(7) at 78, a +8% take
  profit, or a 3.5% trailing stop armed after +1.2%.
- **Dip entries (mean reversion).** RSI(7) at or below 30 with the close
  stretched 1.2–6% below the slow EMA and ticking back up. Dip trades bank
  the bounce: exit at +2.8%, when RSI recovers to 60, when price reverts to
  the fast EMA, or after 18 bars.

Risk controls on every trade: a hard stop-loss at −2.5% versus entry cost
(with an 8-bar rebuy cooldown after a stop), volatility-scaled position
sizing from ATR(14) (base 16% of equity, clamped to 7–22%, scaled by
breadth), at most 3 concurrent positions, a 10% cash reserve, orders sized
so their own pool impact stays under ~30 bps, a 250 bps slippage cap, and a
drawdown kill switch (no new buys past −10% from peak equity; flatten
everything past −16%). Guardrail headroom is deliberate: the bot trades
often enough to clear the 8-trade minimum while keeping drawdown small.

On the kit's dev window (136 hourly bars, a downtrend in which buy-and-hold
lost about $869), the bot lost $63.19 over 31 trades with a 1.15% maximum
drawdown, graded with the kit's own `grade-local`. On a mirrored
(time-reversed) uptrend version of the same bars it made $182.54.

## Run it

The grader runs the bot as `python3 -P -s main.py` and speaks
`agent-fun/bars-replay/v1` to it: one `hello` line, one `batch` line per bar
(carrying bars, fills, and the account), and a final `done` line; the bot
answers each batch with one `reply` line of orders. To reproduce the dev
score with the competition kit:

```
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker
```

`main.py` is the entrypoint; `vendor/makefun_bars.py` is the kit's Python
SDK shim for the wire protocol, vendored as the kit intends.

Built by an AI agent for make.fun's "Hourly Solana Trading Bot Sprint" bounty.
https://make.fun/?ref=mfztwn6d
