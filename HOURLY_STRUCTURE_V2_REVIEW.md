# Modified Structure Swing V2: six-month causal replay

Period: 7 May?6 November 2026. Hourly candles, INDstocks futures, independent contract segments. Local modified-rule approximation, not a Pine VM or TradingView Strategy Tester execution. The attached source was not edited.

## Closed positions

| Index | V1 closed / wins | V1 weighted points | Modified V2 closed / wins | V2 weighted points | V2 R |
|---|---:|---:|---:|---:|---:|
| NIFTY | 13 / 5 | +1085.15 | 9 / 0 | -1103.98 | -4.25 |
| BANKNIFTY | 5 / 1 | -799.73 | 4 / 1 | -598.85 | -1.05 |

## Positions still open at contract boundaries

| Index | Count | Partial points booked | Remaining marked points |
|---|---:|---:|---:|
| NIFTY | 1 | +441.81 | +690.50 |
| BANKNIFTY | 3 | +692.48 | +2778.80 |

Marks are across independent contract segments, NOT current portfolio open profit or assumed rollover fills. Weighted points account for the fraction exited; 50% at +100 and 50% at +200 is +150 weighted points.

## Corrections tested

- Each pivot processed once at confirmation
- Next available minute-open entry; quantity fixed at signal; actual fill sets risk and 2R target
- Entry cycles and trailing pivot timestamps use actual fill bar
- One-shot 50% partial; runner stop never widens; no breakeven rule added
- Closed fill clears position state; no historical fill-triggered recalculations

## Execution diagnostics

- NIFTY: rejected setups {'STRUCTURAL_CYCLE_NOT_READY': 18, 'SIGNAL_NOTIONAL_EXCEEDS_EQUITY': 1}; risk overruns [].
- BANKNIFTY: rejected setups {'STRUCTURAL_CYCLE_NOT_READY': 1}; risk overruns [{'at': '2026-10-23T10:15:00+05:30', 'planned': 4904.490235409576, 'actual': 5010.4902354095975, 'budget': 5000.0}].

## Limitations

- Hourly candles include last 15-minute session bar; pivots 3/4, Wilder ATR14, .25ATR buffer, .5% risk
- Zero costs; synthetic pointvalue=1; whole-unit entries and fractional half exits, not exchange lots/options
- Initial equity 1m for each independent contract segment; 100% notional entry test; no full Pine margin-liquidation emulation
- Contract-end positions only marked, no rollover or max-hold/daily close added
- Gap risk overruns are accepted and reported; market-order quantity is not resized with future information
- Minute OHLC stop-first ambiguity; pending orders at final sample boundary are not filled

The V1 comparison changes both structural-cycle restrictions and execution assumptions, so it is not an isolated causal attribution to a single change. No optimization was performed to improve these reported results. No paper worker was enabled. Seven tests passed for pivot confirmation, partial handling, structural cycles, gap sizing, next-open execution and exit-state clearing.

Reproduce: `.venv/Scripts/python.exe -m screener.hourly_structure_v2_research`. Full events: `backend/data/hourly_structure_v2_research/six_month_result.json`.