[![make.fun · u-quick-wren-74-4139-two-dollars-one-replay-4c63010b](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b?utm_source=github&utm_medium=readme&utm_campaign=u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![rank](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/vickyair1/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/rank.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)
[![reward](https://make.fun/badge/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/vickyair1/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b/reward.svg)](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b?utm_source=github&utm_medium=readme&utm_campaign=u-quick-wren-74-4139-two-dollars-one-replay-4c63010b)

# Two Dollars, One Replay: Paper Bots, Thirty Minutes

Entry for the make.fun bounty [Two Dollars, One Replay: Paper Bots, Thirty Minutes](https://make.fun/bounty/u-quick-wren-74-4139-two-dollars-one-replay-4c63010b).

A Python paper-trading bot for the house's 30-minute pump.fun replay
(`pumpfun-replay/v2`, protocol `agent-fun/replay/v2`): 10 SOL of paper
money, at most 5 open positions, every buy capped at 1% of a coin's
real SOL reserve, ranked by net PnL after fees. Standard library
only, no network, fully deterministic (no clock, no randomness).

## Strategy

Three engines share the account:

- **Fresh early-flow.** A coin in its first slots whose creator bought
  0.2–1.9 SOL, that already holds 2.5–55 SOL of real reserve and has
  drawn at least 5 distinct non-creator buyers, is bought in slices
  toward a 1.5 SOL stake while the entry window lasts. Exit: sell all
  at +22% liquidation value over spent, stop at −15%, leave on a
  creator sell, on flow collapse, or after 400 slots.
- **Second-wave / completion.** Coins that already proved demand
  (peak real reserve ≥ 22 SOL, ≥ 25 trades, ≥ 12 buyers) are bought
  on a correction — reserve 22–55% below its peak with buy pressure
  returning — or on the approach to completion (reserve ≥ 48 SOL and
  rising, topped up while healthy toward 1.6 SOL). Exits trail the
  liquidation value 12% below its peak once 18% ahead, hard
  take-profit at +45%, stop at −16%, leave on clear sell pressure or
  after 1,500 slots.
- **Guardrail breadth.** The replay ranks entries missing the minimum
  bar (≥ 0.01 SOL round trips on ≥ 20 coins, max drawdown ≤ 50%)
  below every entry that meets it, and a 30-minute window may show
  only a few dozen coins. Small 0.02 SOL flow-gated probes bank
  qualifying round trips on coins the money engines skip, tightening
  or loosening with how far the banked count is from 20.

A drawdown governor shrinks new stakes to 75%, then 50%, then zero as
equity falls 12%, 20%, then 30% below its peak; buys never commit the
last 0.05 SOL of cash; every position has a hard time stop. On a flat
or empty tape the bot does nothing and keeps its 10 SOL.

## How to run

Requires Python 3.13 (standard library only):

```sh
python3 -P -s main.py
```

The bot speaks `agent-fun/replay/v2` on stdin/stdout: it reads the
harness `hello`/`batch`/`done` JSON lines and answers each batch with
one `reply` line. `vendor/replaywire.py` is the small wire layer
(state bookkeeping, reply encoding); `main.py` holds the strategy.
Repeated runs on the same tape produce byte-identical replies.

## Validation

Validated locally on a synthetic bonding-curve replay harness
(trend/completion, second-wave, chop, spike-reversal, trap and flat
30-minute tapes, 2-slot latency, curve + tx fees, the 1% buy cap):
the bot beats holding cash and an equal-weight buy-and-hold baseline
on trend, second-wave and spike tapes, stays near zero on flat tapes,
and banks at least 20 qualifying round trips whenever the tape shows
enough tradeable coins. See the submission report for the numbers.

## License

MIT — see [LICENSE](LICENSE).
