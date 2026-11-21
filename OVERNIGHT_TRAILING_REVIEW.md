# Overnight trailing paper revision

Enabled for NIFTY and BANKNIFTY overnight paper signals: completed hourly context EMA direction/slope, hourly breakout or multi-bar pullback continuation, structural stop, confirmed-hourly-swing trailing. No historical-target requirement and no fixed profit cap. Previous-session profile remains visible but its alignment no longer vetoes overnight entries. Existing OI, breadth, news, quote freshness, expiry management and capital limits remain mandatory. Intraday active rules are unchanged. Original rules remain available as BASELINE_RULES.

Price-only replay starting flat on 3 November, ending 6 November 2026:

| Index | Entry time IST | Futures entry | Initial stop distance | Ending mark | Unrealized points |
|---|---|---:|---:|---:|---:|
| NIFTY | 3 Nov 10:15 | 23666 | 433.06 | 25047 | +1381 |
| BANKNIFTY | 3 Nov 10:15 | 55653 | 893.91 | 59012.8 | +3359.8 |

Both remained open, so these are not realized profits. They exclude option P&L, costs, OI/breadth/news filters and the portfolio risk budget. At cached lot sizes 65 and 30, initial underlying-distance risk proxies are INR 28,148.90 and INR 26,817.30 per lot. Both exceed the unchanged INR 5,000 live paper risk-proxy budget. No claim is made that the full option simulator would have filled these trades. Risk-budget rejection is intentional; the proxy is not actual option delta-adjusted risk.

The broader 19 October–6 November replay had overnight positions entered earlier (NIFTY 29 October, BANKNIFTY 2 November), held through the final date. Their entire marked gains must not be attributed to just 3–6 November. This is an in-sample price diagnostic, not independent validation. Synthetic expiry 2099 in research records means no historical option-expiry simulation; it is never used by the paper selector.

The research swing_trail variant also includes the previously tested experimental intraday changes. Those intraday changes are NOT enabled in the active configuration. Report closed totals should not be mistaken for overnight closed results. Replay trailing checks now include completed bars outside entry hours; older reports used entry-hour checkpoints only.

Artifacts: backend/data/index_trend/price_diagnostic_swing_trail_2026-11-03_to_2026-11-06.json and price_diagnostic_swing_trail_2026-10-19_to_2026-11-06.json.
