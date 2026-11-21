# Hourly Structure Swing: local six-month diagnostic

This is a causal Python approximation of the supplied script, not an execution in TradingView Strategy Tester. The original attachment was not edited; a hashed copy is saved beside the results.

Period: 7 May?6 November 2026. INDstocks futures, 127 observed regular sessions per index. Hourly bars anchored at 09:15, including the final 15-minute session bar. The script itself does not enforce chart timeframe.

| Index | Entries | Fully closed | Win rate | Closed weighted points | Closed R | Closed profit factor |
|---|---:|---:|---:|---:|---:|---:|
| NIFTY | 16 | 13 | 38.46% | +1085.15 | +5.26 | 2.157 |
| BANKNIFTY | 8 | 5 | 20.0% | -799.73 | -1.22 | 0.703 |

Weighted points account for the 50% partial. Example: half exits at +100 and half at +200 gives +150 weighted points, not +300. Win rate counts complete positions, unlike TradingView reports which may list separate exit legs.

| Index | Contract-end open positions | Partial points already booked on those positions | Remaining marked points |
|---|---:|---:|---:|
| NIFTY | 3 | +474.45 | +593.85 |
| BANKNIFTY | 3 | +692.68 | +2803.70 |

These marks are sums from separate contract segments, NOT the current open portfolio. Each segment starts flat, warms up on 30 preceding calendar days of the same contract, and ends without inventing rollover fills. No automatic overnight duration limit or daily exit was added.

## Replay limitations

- 60-minute session-anchored candles, including final 15-minute session bar
- Pivots NIFTY 3/BANKNIFTY 4, ATR14 Wilder, buffer .25ATR, risk .5%, partial .5 at 2R
- Close entries; minute-resolution exits, stop first on ambiguous minute
- One-time partial; no fill-triggered historical recalculation or repeated fill-triggered re-entry
- Synthetic pointvalue=1, whole-unit entries; theoretical exact half-unit exits; initial cash 1m per contract segment; reject notional above equity; margin liquidation not replicated
- Same-contract 30-day warmup; independent contract segments; open ends marked, no rollover or forced daily exit
- Zero fees/slippage; no options, exchange lot sizing or TradingView data parity

The source reissues both strategy.exit calls and enables calc_on_order_fills. This replay models the intended single partial plus runner, not exact Pine order reservations, quantity rounding, fill-triggered recalculation or potential repeated same-bar executions. TradingView documents that historical fill recalculations can access final bar values; the local replay does not use those values before the hourly close. Confirm exact results with the source script on the intended TradingView symbol/timeframe.

Reference: https://www.tradingview.com/pine-script-docs/concepts/strategies/

NIFTY had one rejected synthetic entry because its notional exceeded the independent segment equity. No exchange lot-size or option-premium return is implied. Raw figures exclude costs. No strategy was installed in the paper worker.

Reproduce: `.venv/Scripts/python.exe -m screener.hourly_structure_pine_research`. Full fills: `backend/data/hourly_structure_research/six_month_result.json`.