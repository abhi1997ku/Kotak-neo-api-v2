# Six-month price-only index review

Period: 7 May–6 November 2026. 127 observed complete sessions per index; INDstocks one-minute futures candles. Active rules frozen before testing, with no parameter optimization during this run.

| Index | Mode | Closed | Wins / losses | Win rate | Closed points | Closed R | Closed profit factor | Closed drawdown R | Marked positions at segment ends | Sum of segment-end marked points |
|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|
| NIFTY | intraday | 267 | 81/186 | 30.3% | -941.45 | -33.35 | 0.81 | 49.7 | 0 | +0.00 |
| NIFTY | overnight | 37 | 14/23 | 37.8% | -1215.68 | -1.91 | 0.68 | 8.31 | 5 | +2974.30 |
| BANKNIFTY | intraday | 215 | 58/157 | 27.0% | -2683.94 | -27.57 | 0.73 | 36.47 | 0 | +0.00 |
| BANKNIFTY | overnight | 46 | 9/37 | 19.6% | -7702.39 | -18.63 | 0.49 | 21.28 | 7 | +5016.80 |

## Interpretation and boundaries

- Each monthly futures segment starts flat, with 30 calendar days of same-contract warm-up. This avoids unadjusted rollover gaps producing synthetic signals. Positions still open at a segment end are marked, not assumed closed or rolled. The sum of marks is NOT current unrealized portfolio profit and must not be described as booked profit.
- Historical OI, breadth, news, option prices/depth, premiums, costs and execution sizing are excluded. Modes are independent, unlike the live one-position-per-index limit. This is not an options-P&L backtest.
- Stops evaluated from one-minute OHLC, stop first if both levels touched; gap fills at open. Trailing updates at completed signal-frame boundaries. Current active expiry rollover is not simulated. Maximum holding period: 14 calendar days.
- Drawdown and profit factor above use CLOSED trades only, omit segment-end marks and intra-trade drawdown, and are not full portfolio statistics. No parameter sweep was performed.
- Lot/risk annotations use current cached sizes, not historical contract lot sizes. Risk-budget flags do not constitute a separate filtered simulation. Wide overnight stops often exceed the unchanged INR 5,000 risk-proxy budget.
- This review uses each period’s futures contract. The earlier October review used the current November contract throughout, so its prices/results are not directly comparable.

## Risk-budget annotations

- NIFTY intraday: 0 of 267 entries exceed the current one-lot risk-proxy budget.
- NIFTY overnight: 42 of 42 entries exceed the current one-lot risk-proxy budget.
- BANKNIFTY intraday: 0 of 215 entries exceed the current one-lot risk-proxy budget.
- BANKNIFTY overnight: 52 of 53 entries exceed the current one-lot risk-proxy budget.

Full trades, marks and summary: `backend/data/six_month_index_review/summary.json`. Data coverage and rule snapshot are in the same directory.