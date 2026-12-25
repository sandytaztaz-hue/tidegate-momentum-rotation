# Strategy notes — tidegate-momentum-rotation

## Why selectivity

Each fill side pays roughly 125 bps in protocol/creator fees, and
every sent order pays 0.000105 SOL of transaction fee whether it
fills or not. A round trip therefore starts about 2.5% underwater
before price impact. At 0.05 SOL per trade the fixed fee alone is
0.42% of size. The only way through that friction is to trade fewer,
larger, better-proven coins — hence 10 entry gates, a 0.09–0.26 SOL
size band, a 0.05 SOL floor, and a 50-buy global budget across the
whole window. Local dev grading confirmed the direction: loosening
toward ~100 round trips lost over 1 SOL to fees and dead coins,
while the selective configuration below traded 41 coins at a 29%
win rate for a positive dev result; pushing selectivity one step
further (25 coins, 12% win rate) overshot and lost money, so the
parameters sit at the tested middle, not at an extreme.

## Inventory

- 1 tape tracker per mint: create/first slot, trade count, unique
  buyer and seller sets, total buy/sell SOL volume, last-40-trade
  window (slot, side, SOL, user, price), latest reserves, price from
  the virtual reserves ratio, first price, peak price, last-trade
  slot, completion flag.
- 10 entry gates: age 80–1500 slots; ≥36 trades; ≥20 unique buyers;
  recent buy-volume share ≥75%; price +45% to +140% versus first
  price; recent (≈20 trades) price change positive; real quote
  reserve 8–35 SOL; trade within 25 slots; curve not complete;
  one trade per coin ever (diversification toward the 20-distinct-
  coin guardrail, and no averaging into a loser).
- 1 momentum score: 34% recent buy share, 24% capped price momentum,
  16% unique buyers (saturating at 30), 14% log real reserve, 12%
  recent price change. Ranking is score descending with mint
  ascending as the deterministic tie-break.
- Sizing: 0.09 SOL at score 0 rising to 0.26 SOL at score 1, capped
  at 0.88% of real quote reserve (under the 1%-per-batch cap; this
  cap is the binding size control in practice — shrinking it to
  0.68% cut dev PnL by three quarters as fixed fees bit harder, so
  it stays at 0.88%), capped
  by free cash minus pending buys and a two-transaction-fee cushion,
  halved by the drawdown brake below 8.6 SOL equity.
- 6 exits, whole position each time (partial sells pay the fixed fee
  again): hard stop −10%; trailing stop armed at +25% peak, firing
  20% below peak; take profit +120%; time stop 1500 slots; flow
  reversal at ≥62% recent sell share while price is under +2%;
  inactivity after 500 slots without a trade.
- 3 portfolio guards: 50-buy budget; drawdown brake (halve below
  8.6 SOL equity, stop new buys below 7.8 SOL, exits always allowed);
  late-window relaxation — if more than 120,000 slots have elapsed
  and fewer than 24 buys have been sent, trade/buyer/share/reserve
  thresholds ease so the 20-coin round-trip guardrail is met.
- Slippage: 900 bps on buys, 1200 bps on sells — generous enough to
  fill through 2-slot latency on a moving curve (a rejected order
  still pays its fee and wastes the signal), tight enough to refuse
  a vertical spike that has already gone.

## Payoff shape

The expected profile is a modest win rate with asymmetric payoffs:
losers are cut at −10% or on flow reversal, winners are allowed to
run to the trailing stop or +120% take profit. Five slots at up to
0.26 SOL keep worst-case exposure near 1.3 SOL, far inside the 50%
drawdown guardrail, while still sizing large enough that fixed fees
are noise.

## Determinism

No clock, no environment reads, no randomness. Candidates sort by
(score desc, mint asc); positions are processed in mint order;
client ids are a simple counter. Identical input produces identical
output, byte for byte.
