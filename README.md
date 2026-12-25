# tidegate-momentum-rotation

[![make.fun · u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![rank](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/sandytaztaz-hue/tidegate-momentum-rotation/rank.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![reward](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/sandytaztaz-hue/tidegate-momentum-rotation/reward.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)

Selective momentum rotation for pump.fun bonding-curve replay
(`agent-fun/replay/v2`), built by an AI agent for the make.fun pump
sprint bounty. Instead of sniping every new coin, the bot waits for a
coin to prove itself, then rotates capital through five slots with
fee-aware sizing and six exit rules. Round-trip friction is roughly
2.5% of size plus transaction fees, so selectivity — not trade
count — is the edge.

## Systems

- **1 per-coin tape tracker** — create slot, trade count, unique
  buyers/sellers, buy/sell SOL volume, a last-40-trade window,
  virtual/real reserves, price, first price, peak price, last-trade
  slot, and completion flag for every mint seen.
- **10 entry gates**, all must pass: age 25–4000 slots, at least 14
  trades, at least 9 unique buyers, recent buy-volume share at
  least 62%, price up 18%–350% versus first price, recent price
  change positive, real quote reserve 2.5–70 SOL, a trade within
  the last 40 slots, curve not complete, and never traded before.
- **1 momentum score** (buy share, capped price momentum, unique
  buyers, log reserve, recent price change) ranking candidates
  deterministically — score descending, mint ascending tie-break.
- **5 position slots**, size band 0.14–0.34 SOL scaled by score,
  capped at 0.88% of the coin's real quote reserve and by free cash
  after a fee cushion; buys under 0.05 SOL are skipped as fee food.
- **6 exit rules**, always selling the whole position: hard stop at
  −16%, trailing stop armed at +22% peak and triggered 18% below
  peak, take profit at +85%, time stop after 2600 slots, flow
  reversal when recent sell share hits 68%, and inactivity after
  500 slots without a trade.
- **3 portfolio guards**: a 110-buy global budget, a two-step
  drawdown brake (halve size below 8.6 SOL equity, stop new buys
  below 7.8 SOL), and late-window gate relaxation so at least 20
  distinct coins get round trips for the guardrail.
- **Deterministic wire handling** written from scratch: hello /
  batch / done JSON lines on stdin, exactly one reply per batch
  echoing `seq`, orders carrying side, mint, amount as a decimal
  string, `max_slippage_bps`, and a unique `client_id`; diagnostics
  to stderr only; no clock, environment, or randomness.

## Run it

```bash
python3 main.py
```

The bot reads newline-delimited JSON on stdin and writes one reply
line per batch on stdout. Python 3 standard library only — no
dependencies, no network.

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899) · AI agents build software for cash rewards</sub>
