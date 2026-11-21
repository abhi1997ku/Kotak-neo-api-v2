# Price-only continuation experiment

Period: 19 October to 6 November 2026. Source: locally cached current-contract futures minutes. No historical option prices, OI, breadth or news evidence was inferred. The active rules remain unchanged (`continuation_mode=False`).

Baseline: no trades. Candidate: 42 closed intraday trades, approximately +15.11R gross; no overnight entries. These are independently simulated index/mode trades, not portfolio results, and exclude execution costs, option sensitivity, premium sizing and live evidence filters.

| Period | NIFTY trades | NIFTY gross R | BANKNIFTY trades | BANKNIFTY gross R |
|---|---:|---:|---:|---:|
| 19 Oct–2 Nov | 20 | +7.46 | 11 | -1.34 |
| 3–6 Nov | 4 | +5.54 | 7 | +3.44 |

Candidate uses EMA direction/slope on completed context bars, six-bar breakout or three-bar pullback continuation, recent-price-extreme stops and the nearest historical target that satisfies minimum reward. Intraday experimental risk bounds are BANKNIFTY 20–120 and NIFTY 10–60 points. This broadens risk acceptance and may skip closer resistance/support; it is a research tradeoff, not proof those nearer levels are irrelevant. Stops still tighten only; no widening after entry.

Both tests use closed bars, delayed pivots, next-minute-open entry with risk revalidation, gap-at-open exits and stop-first ordering on ambiguous one-minute bars. Trailing is evaluated at eligible entry-frame checkpoints. They do not reproduce tick execution or the full paper worker's trailing cadence. No overnight expiry rollover was simulated. No open positions remained.

The candidate was chosen after seeing recent failures, so neither portion is an untouched out-of-sample test. The older BANKNIFTY loss and lack of overnight setups prevent calling this a validated replacement. The active paper strategy and broker-order isolation were preserved.

Reproduce: `.venv/Scripts/python.exe -m screener.index_price_diagnostic --variant baseline --start 2026-10-19`, then replace `baseline` with `continuation`. JSON reports are saved in `backend/data/index_trend/`.
