# Active strategy price-only replay: 1 October?6 November 2026

25 observed sessions per index; all 375 regular-session minutes present. September candles used for warm-up. Current-contract futures history, not a rolled front-month series.

OI, breadth, news, option premiums, costs, slippage and portfolio competition are excluded. Intraday and overnight are simulated independently. These are diagnostic price results, not expected live option returns.

| Index | Mode | Entries | Closed | Wins / losses / flat | Win rate | Closed points | Closed R | Open marked points | Closed-trade max drawdown R | Risk-budget-ineligible entries |
|---|---|---:|---:|---|---:|---:|---:|---:|---:|---:|
| NIFTY | intraday | 47 | 47 | 23/24/0 | 48.9% | +1008.80 | +22.62 | +0.00 | 1.85 | 0 |
| NIFTY | overnight | 7 | 6 | 1/5/0 | 16.7% | -895.76 | -3.41 | +2067.50 | 3.41 | 7 |
| BANKNIFTY | intraday | 46 | 46 | 14/32/0 | 30.4% | -289.27 | +0.10 | +0.00 | 14.53 | 0 |
| BANKNIFTY | overnight | 10 | 9 | 2/7/0 | 22.2% | -1675.43 | -4.23 | +3925.60 | 5.99 | 10 |

Open marks are unrealized as of 6 November 15:30 IST. Risk flags apply current lot sizes (NIFTY 65; BANKNIFTY 30) to the unchanged INR 5,000 underlying-distance risk proxy. They are annotations, not a budget-filtered re-simulation; excluding an entry can change subsequent positions. Both open overnight positions fail that budget. Actual option risk differs.

Closed-trade drawdown omits intra-trade/overnight mark-to-market drawdown. Stop-first OHLC ordering and next-minute-open entry used. Trails update at completed entry-frame checkpoints, not full tick cadence. Overnight maximum hold is 14 calendar days; historical option expiry/rollover is not simulated. This is in-sample research, not independent validation.

## Monthly closed results

| Month | Index | Mode | Closed trades | Points | R |
|---|---|---|---:|---:|---:|
| 2026-10 | NIFTY | intraday | 40 | +772.92 | +17.47 |
| 2026-10 | NIFTY | overnight | 6 | -895.76 | -3.41 |
| 2026-10 | BANKNIFTY | intraday | 39 | -620.39 | -3.34 |
| 2026-10 | BANKNIFTY | overnight | 9 | -1675.43 | -4.23 |
| 2026-11 | NIFTY | intraday | 7 | +235.88 | +5.15 |
| 2026-11 | NIFTY | overnight | 0 | +0.00 | +0.00 |
| 2026-11 | BANKNIFTY | intraday | 7 | +331.12 | +3.44 |
| 2026-11 | BANKNIFTY | overnight | 0 | +0.00 | +0.00 |

Trade details: `backend/data/index_trend/price_diagnostic_active_2026-10-01_to_2026-11-06.json`. Rule snapshot: `backend/data/index_trend/active_rules_october_review.json`.

Reproduce: `.venv/Scripts/python.exe -m screener.index_price_diagnostic --variant active --start 2026-10-01 --end 2026-11-06`.