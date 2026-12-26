"""Offline Supertrend replay in index points; never option fills or rupee P&L.

Run ``python -m screener.supertrend_backtest`` from the repository root.
Uses the worker's saved, corrected candles and configuration. No provider calls,
worker startup, trading journal writes, parameter search or broker orders.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
from html import escape
import json
from pathlib import Path

import pandas as pd

from backend.indstocks_monitor import completed_bars
from backend.supertrend_paper import Config, ROOT
from backend.supertrend_signals import supertrend
from backend.supertrend_worker import validate_continuity


def replay(calculated: pd.DataFrame, symbol: str, sessions: list[str],
           config: Config = Config()) -> dict:
    """Fill closed-bar flips at the next minute open, with daily square-off.

    CE is represented by a long index proxy, PE by a short index proxy. This
    does not model premium, delta, theta, spread, depth, fees or HTTP latency.
    A partial input returns an open position instead of fabricating an exit.
    """
    if config.timeframe_minutes != 1 or config.exit_mode != "colour_flip":
        raise ValueError("Replay supports the current 1-minute colour-flip rules only")
    if not calculated.index.is_unique or not calculated.index.is_monotonic_increasing:
        raise ValueError("Replay requires unique chronological candles")
    flips = {pd.Timestamp(row.closed_at): row for row in calculated.itertuples()
             if row.signal in {"BUY", "SELL"}}
    selected = calculated[calculated.index.strftime("%Y-%m-%d").isin(sessions)]
    trades, equity = [], []
    position = None
    realized = 0.0
    for row in selected.itertuples():
        at, opening = row.Index, float(row.Open)
        if position and pd.Timestamp(position["entry_at"]).date() != at.date():
            raise ValueError("Missing square-off candle; cannot carry an intraday position")
        signal = flips.get(at)  # Only the bar that has just CLOSED can trigger.
        side = (1 if signal.signal == "BUY" else -1) if signal is not None else 0
        clock = at.strftime("%H:%M")
        reason = None
        if position:
            if clock >= config.square_off:
                reason = "SESSION_SQUARE_OFF"
            elif side == -position["side"]:
                reason = "OPPOSITE_COLOUR"
        if reason:
            points = position["side"] * (opening - position["entry"])
            # Exit-bar OPEN is observable; its later high/low are not owned.
            position["mfe_points"] = max(position["mfe_points"], points)
            position["mae_points"] = min(position["mae_points"], points)
            trades.append(dict(position, exit_at=at.isoformat(), exit=opening,
                               points=points, exit_reason=reason))
            realized += points
            position = None
        if (side and position is None and config.entry_start <= clock < config.entry_end
                and clock < config.square_off):
            position = dict(symbol=symbol, date=at.date().isoformat(),
                            option_direction="CE" if side == 1 else "PE", side=side,
                            signal_at=at.isoformat(), entry_at=at.isoformat(), entry=opening,
                            entry_line=float(signal.line), mfe_points=0.0, mae_points=0.0)
        if position:
            favourable = row.High - position["entry"] if position["side"] == 1 else position["entry"] - row.Low
            adverse = row.Low - position["entry"] if position["side"] == 1 else position["entry"] - row.High
            position["mfe_points"] = max(position["mfe_points"], float(favourable))
            position["mae_points"] = min(position["mae_points"], float(adverse))
        unrealized = position["side"] * (float(row.Close) - position["entry"]) if position else 0.0
        equity.append(dict(at=pd.Timestamp(row.closed_at).isoformat(), points=realized + unrealized))
    return dict(trades=trades, equity=equity, open_position=position)


def summarize(trades: list[dict], equity: list[dict]) -> dict:
    """Report price-only metrics; retain index units and count flat trades."""
    wins = [t["points"] for t in trades if t["points"] > 0]
    losses = [t["points"] for t in trades if t["points"] < 0]
    gross = sum(t["points"] for t in trades)
    peak = drawdown = 0.0
    # Remove the prior days' realized balance when summarizing one day.
    offset = equity[-1]["points"] - gross if equity else 0.0
    for point in equity:
        value = point["points"] - offset
        peak = max(peak, value)
        drawdown = max(drawdown, peak - value)
    return dict(trades=len(trades), wins=len(wins), losses=len(losses),
                flat=len(trades) - len(wins) - len(losses),
                win_rate=round(100 * len(wins) / len(trades), 2) if trades else None,
                gross_index_points=round(gross, 2),
                profit_factor=round(sum(wins) / -sum(losses), 3) if losses else None,
                minute_close_drawdown_points=round(drawdown, 2),
                best_trade_points=round(max((t["points"] for t in trades), default=0), 2),
                worst_trade_points=round(min((t["points"] for t in trades), default=0), 2))


def write_html(result: dict, destination: Path) -> None:
    """Write a standalone report containing all trades and explicit limitations."""
    def table(rows: list[dict], columns: list[tuple[str, str]]) -> str:
        head = "".join(f"<th>{escape(title)}</th>" for _, title in columns)
        body = []
        for row in rows:
            values = []
            for key, _ in columns:
                value = row.get(key)
                text = f"{value:,.2f}" if isinstance(value, float) else str(value) if value is not None else "—"
                values.append(f"<td>{escape(text)}</td>")
            body.append("<tr>" + "".join(values) + "</tr>")
        return "<div class='table'><table><thead><tr>" + head + "</tr></thead><tbody>" + "".join(body) + "</tbody></table></div>"
    metrics = [("symbol", "Index"), ("trades", "Trades"), ("wins", "Wins"), ("losses", "Losses"),
               ("win_rate", "Win %"), ("gross_index_points", "Gross index points"),
               ("profit_factor", "Profit factor"), ("minute_close_drawdown_points", "Close-mark drawdown (points)")]
    latest = result["tested_sessions"][-1]
    latest_trades = [t for t in result["trades"] if t["date"] == latest]
    trade_columns = [("symbol", "Index"), ("date", "Date"), ("option_direction", "Direction proxy"),
                     ("entry_at", "Entry IST"), ("entry", "Index entry"), ("exit_at", "Exit IST"),
                     ("exit", "Index exit"), ("points", "Points"), ("exit_reason", "Exit reason"),
                     ("mfe_points", "Best excursion"), ("mae_points", "Worst excursion")]
    html = """<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Saved-candle Supertrend replay</title><style>body{font:15px system-ui,sans-serif;margin:32px;color:#142536;background:#f5f7fa}main{max-width:1550px;margin:auto}h1{font-size:28px}h2{margin-top:32px}.note{background:#fff3cd;padding:16px;border-left:4px solid #b68200}p,li{line-height:1.6}.table{overflow:auto}table{border-collapse:collapse;width:100%;background:white}th,td{text-align:right;padding:10px;border-bottom:1px solid #dce2e8;white-space:nowrap}th{background:#e5edf4}th:first-child,td:first-child{text-align:left}details{margin:24px 0}summary{cursor:pointer;font-weight:bold}</style><main>
<h1>Supertrend: saved-candle diagnostic</h1>"""
    html += f"<p>Tested sessions: {escape(', '.join(result['tested_sessions']))}. Warmup session: {escape(result['warmup_session'])}.</p>"
    html += "<div class='note'><strong>Index points only — not option P&amp;L.</strong> CE means long-index proxy; PE means short-index proxy. No quantity multiplier is applied. These are hypothetical trades from corrected candles, not executed paper fills.</div>"
    html += "<p>Current rules: 1-minute Supertrend, ATR 10, multiplier 3.2; confirmed colour flips; next-minute open; entries 09:16–15:15 IST; close and reverse on opposite colour; square off at 15:15. No separate trailing stop or target. Prior sessions warm the indicator without resetting it each morning.</p>"
    html += "<p>Assumes uninterrupted data and immediate execution. Excludes fees, spread, slippage, depth limits and provider latency. Finalized candle corrections were unavailable in real time. This short sample does not establish profitability. No live configuration or trade records were changed.</p>"
    html += f"<h2>{escape(latest)}</h2>" + table([d for d in result["daily"] if d["date"] == latest], metrics)
    html += "<h2>All tested sessions</h2>" + table(result["summary"], metrics)
    html += "<h2>Daily results</h2>" + table(result["daily"], [("date", "Date")] + metrics)
    html += f"<h2>{escape(latest)}: every hypothetical trade</h2>" + table(latest_trades, trade_columns)
    html += "<details><summary>Every trade across all tested sessions</summary>" + table(result["trades"], trade_columns) + "</details></main></html>"
    destination.write_text(html, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    config = Config()
    inputs, frames, coverage = {}, {}, []
    for symbol in config.symbols:
        data = (args.source / f"{symbol}_candles.json").read_bytes()
        raw = json.loads(data)
        now = pd.Timestamp(max(row["ts"] for row in raw), unit="s", tz="UTC") + pd.Timedelta(minutes=1)
        bars, _ = completed_bars(raw, now)
        validate_continuity(bars)
        if not (bars.groupby(bars.index.date).size() == 375).all():
            raise ValueError("Replay requires full sessions, including the square-off candle")
        frames[symbol] = supertrend(bars, now, atr_length=config.atr_length, multiplier=config.multiplier)
        inputs[symbol] = data
        coverage.append(dict(symbol=symbol, sha256=hashlib.sha256(data).hexdigest(), raw_rows=len(raw),
                             valid_rows=len(bars), sessions=sorted(set(bars.index.strftime("%Y-%m-%d")))))
    dates = coverage[0]["sessions"]
    if len(dates) < 2 or any(c["sessions"] != dates for c in coverage):
        raise ValueError("Need matching index sessions and a prior full warmup day")
    sessions = dates[1:]
    out = args.output or args.source / "reviews" / sessions[-1] / "backtest"
    out.mkdir(parents=True, exist_ok=True)
    result = dict(scope="CORRECTED_CANDLE_INDEX_POINTS_ONLY", config=asdict(config),
                  tested_sessions=sessions, warmup_session=dates[0], coverage=coverage,
                  option_pnl_available=False, summary=[], daily=[], trades=[], equity={})
    for symbol, calculated in frames.items():
        run = replay(calculated, symbol, sessions, config)
        if run["open_position"]:
            raise ValueError("Unresolved replay position")
        result["summary"].append(dict(symbol=symbol, **summarize(run["trades"], run["equity"])))
        result["trades"].extend(run["trades"])
        result["equity"][symbol] = run["equity"]
        for day in sessions:
            trades = [t for t in run["trades"] if t["date"] == day]
            equity = [p for p in run["equity"] if pd.Timestamp(p["at"]).date().isoformat() == day]
            result["daily"].append(dict(symbol=symbol, date=day, **summarize(trades, equity)))
        (out / f"{symbol}_input.json").write_bytes(inputs[symbol])
    result["trades"].sort(key=lambda t: (t["date"], t["symbol"], t["entry_at"]))
    (out / "result.json").write_text(json.dumps(result, indent=2, allow_nan=False), encoding="utf-8")
    write_html(result, out / "report.html")
    print(json.dumps({k: result[k] for k in ["scope", "tested_sessions", "summary", "daily"]}, indent=2))
    print(f"Report: {out / 'report.html'}")


if __name__ == "__main__":
    main()
