# Hourly Solana Trading Bot — Drawdown-Stop Tilt

[![make.fun bounty](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=bounty-badge)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Fajargh/u-vinzsenzo-hourly-solana-trading-5475075b-001/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=bounty-badge)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/Fajargh/u-vinzsenzo-hourly-solana-trading-5475075b-001/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=bounty-badge)

An automated hourly trading bot for the make.fun bars-replay sprint: it
trades $10,000 of paper money across seven Solana assets (FARTCOIN,
JITOSOL, POPCAT, RAY, SOL, WETH, WIF) on hourly bars replayed after
entries close. Nothing is traded for real. Places go by net PnL, and an
entry must beat equal-weight buy-and-hold to qualify.

## Strategy

The final window is only 72 hourly bars with no warm-up history, hourly
volatility near 1%, a 25% per-symbol weight cap, and roughly 15 bps of
cost per side. Backtests on the published dev window plus Monte-Carlo
paths across down, flat, and up regimes showed that the obvious ideas —
tight per-asset stops and cross-sectional momentum rotation — churn away
the up-regime result in fees and whipsaws. The asymmetry that survived
every regime is downside control at the portfolio level:

- **Mild volatility tilt at entry** (WETH 18%, SOL/WIF 16%, POPCAT 14%,
  FARTCOIN/RAY/JITOSOL 12%): close enough to buy-and-hold to capture a
  rising tape, with less duplicated SOL exposure through JITOSOL.
- **Portfolio drawdown stop**: if equity falls 3.5% from its peak, sell
  everything and sit in cash. This is what beats buy-and-hold by a wide
  margin in a falling tape and rarely triggers in a rising one.
- **Disciplined re-entry**: only on a broad, strong recovery (median 12h
  return across the universe above +3% after a 12-bar cooldown), at most
  once — a V-reversal is not missed, chop does not whipsaw the account.
- **Per-asset disaster stop** at −7% versus cost for idiosyncratic
  crashes, and a **winner trim** when a position grows past the weight
  cap.
- **Guardrail insurance**: two scheduled micro-rebalances guarantee the
  minimum-trades requirement even on a dead-calm tape.

## Implementation

`main.py` is a single Python 3.13 standard-library file speaking the
`agent-fun/bars-replay/v1` line protocol on stdin/stdout directly. It is
fully deterministic (no clock, environment, or randomness), respects the
weight cap and minimum notional from the `hello` message, caps slippage
at 300 bps per order, and re-sends an exit while anything is still held
so a rejected fill cannot strand it.

Entered on [make.fun](https://make.fun/?ref=8cvj6bwy&utm_source=github&utm_medium=readme&utm_campaign=bounty-badge)
