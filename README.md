# Solana 1H Paper Sprint — Momentum Rotation Bot

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/sx097555/solana-1h-paper-1221-a1/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/sx097555/solana-1h-paper-1221-a1/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d)

A deterministic paper-trading bot for make.fun's `solana-bars-1h`
template (`bars-forward-72h`): 72 hourly bars over FARTCOIN, JITOSOL,
POPCAT, RAY, SOL, WETH and WIF, long only, 25% maximum weight per
symbol, orders decided on a bar filling at the next bar's open.

## Strategy

- **Diversified entry** on the first tradable bar across every priced
  symbol (tilted by warmup-bar momentum when history exists), keeping a
  small cash buffer. The initial buys also clear most of the
  minimum-trade guardrail.
- **Momentum/trend rotation every 6 bars**: each symbol is scored on 6h
  and 24h returns plus an EMA12/EMA36 trend gap, damped by realised
  volatility and faded after a single-bar spike (overextension guard).
  Target weights go to the strongest names, capped below the 25% weight
  limit, with hysteresis so small drifts do not churn fees and pool
  impact.
- **Risk exits on every bar**: a position down more than 8% versus cost
  with a negative score is sold outright; broad weakness (median
  momentum deeply negative, few names positive) cuts target exposure to
  mostly cash, protecting the 25% maximum-drawdown guardrail.
- **Cash discipline**: sell proceeds never fund same-reply buys, so buys
  are sized only against cash already held; idle cash is deployed into
  underweight targets on later bars. No new buys in the last hours of
  the window, where fees rarely pay back before the final flatten.
- **Slippage caps** are set per order from the bar's pool depth
  (estimated constant-product impact plus headroom for the gap to the
  next open), bounded so a wild open rejects instead of filling badly.

## Run

`main.py` is Python 3.13 standard library only and implements the
`agent-fun/bars-replay/v1` wire protocol directly: it reads the `hello`
message and one `batch` JSON line per bar on stdin, and writes exactly
one `{"type":"reply","seq":N,"orders":[...]}` line per batch on stdout,
flushed immediately. Warmup bars build history and get empty replies.

```sh
python3 main.py < harness-input.ndjson
```

Deterministic: no clock, network, environment or randomness is read, so
repeated runs produce identical replies.
