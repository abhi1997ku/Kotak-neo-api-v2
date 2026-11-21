"""Offline replay of the supplied hourly breakout Pine; no broker connections.

Hourly close calculations and one-minute standing-stop fills approximate Pine
history with granular fill data. Realtime tick calculations are not recreated.
"""
from __future__ import annotations

import json
import hashlib
from dataclasses import asdict, dataclass
from pathlib import Path

import pandas as pd

from backend.indstocks_monitor import completed_bars
from screener.hourly_structure_pine_research import features, hourly

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'backend/data/banknifty_hybrid_trail_research'


@dataclass(frozen=True)
class Parameters:
    """Defaults copied from the uploaded Pine inputs; prices are index points."""

    pivot_len: int = 3
    initial_stop: float = 250.0
    levels: tuple[float, ...] = (200.0, 300.0, 400.0, 500.0)
    distances: tuple[float, ...] = (150.0, 100.0, 75.0, 125.0)
    allow_long: bool = True
    allow_short: bool = True


def trailing_stop(side: int, entry: float, extreme: float, old_stop: float,
                  params: Parameters = Parameters()) -> tuple[float, float]:
    """Apply the Pine's favourable-excursion tiers without loosening a stop."""
    excursion = side * (extreme - entry)
    distance = params.initial_stop
    for level, candidate_distance in zip(params.levels, params.distances):
        if excursion >= level:
            distance = candidate_distance
    candidate = extreme - side * distance
    stop = max(old_stop, candidate) if side == 1 else min(old_stop, candidate)
    return stop, distance


def breakout_events(bars: pd.DataFrame, params: Parameters = Parameters()) -> list[dict]:
    """Reuse confirmed pivots; cross against the previous swing-series value."""
    pivots = features(bars, params.pivot_len)
    result = []
    prior = None
    for f, (_, bar) in zip(pivots, bars.iterrows()):
        long = bool(prior and f['last_high'] is not None and prior['last_high'] is not None
                    and f['close'] > f['last_high'] and prior['close'] <= prior['last_high'])
        short = bool(prior and f['last_low'] is not None and prior['last_low'] is not None
                     and f['close'] < f['last_low'] and prior['close'] >= prior['last_low'])
        if long and short:
            raise ValueError('Both breakouts on one candle: ambiguous Pine entry order')
        result.append({**f, 'long': long, 'short': short, 'high': float(bar.High),
                       'low': float(bar.Low)})
        prior = f
    return result


def stop_fill(side: int, stop: float, bar: dict) -> tuple[float, str] | None:
    """Standing stop at minute open on gaps, otherwise at its level on touch."""
    if side * (bar['open'] - stop) <= 0:
        return bar['open'], 'GAP_STOP'
    if (side == 1 and bar['low'] <= stop) or (side == -1 and bar['high'] >= stop):
        return stop, 'STANDING_STOP'
    return None


def replay(one: pd.DataFrame, params: Parameters = Parameters(),
           start: str | None = None, end: str | None = None,
           event_override: list[dict] | None = None) -> dict:
    """Carry positions overnight; new hourly stop cannot fill earlier in its bar."""
    events = {pd.Timestamp(f['at']): f for f in
              (event_override if event_override is not None else breakout_events(hourly(one), params))}
    selected = one
    if start:
        selected = selected[selected.index.date >= pd.Timestamp(start).date()]
    if end:
        selected = selected[selected.index.date <= pd.Timestamp(end).date()]
    if selected.empty:
        raise ValueError('No candles in requested period')
    position = None
    trades, updates, curve = [], [], []
    realised = 0.0
    signals = ignored = 0

    def close_position(price: float, at: pd.Timestamp, reason: str, resolution: str) -> None:
        nonlocal position, realised
        points = position['side'] * (price - position['entry'])
        trades.append({**position, 'exit': price, 'exit_at': at.isoformat(),
                       'exit_reason': reason, 'exit_time_resolution': resolution,
                       'points': points, 'r': points / params.initial_stop,
                       'holding_hours': (at - pd.Timestamp(position['entered_at'])).total_seconds() / 3600})
        realised += points
        position = None

    for row in selected.itertuples():
        at = row.Index
        close_at = at + pd.Timedelta(minutes=1)
        if position:
            fill = stop_fill(position['side'], position['stop'],
                             {'open': float(row.Open), 'high': float(row.High), 'low': float(row.Low)})
            if fill:
                close_position(fill[0], at, fill[1], 'minute_bucket' if fill[1] == 'STANDING_STOP' else 'minute_open')
        event = events.get(close_at)
        if event:
            side = 1 if event['long'] and params.allow_long else -1 if event['short'] and params.allow_short else 0
            signals += bool(side)
            if position:
                ignored += bool(side)
                extreme = max(position['extreme'], event['high']) if position['side'] == 1 else min(position['extreme'], event['low'])
                new_stop, distance = trailing_stop(position['side'], position['entry'], extreme, position['stop'], params)
                if new_stop != position['stop']:
                    updates.append({'entry_at': position['entered_at'], 'at': close_at.isoformat(),
                                    'old': position['stop'], 'new': new_stop, 'extreme': extreme,
                                    'distance': distance})
                position.update(extreme=extreme, stop=new_stop)
                # process_orders_on_close=true: a newly marketable stop fills at
                # the observed close, never retrospectively at the raised level.
                if position['side'] * (float(row.Close) - new_stop) <= 0:
                    close_position(float(row.Close), close_at, 'TRAIL_MARKETABLE_AT_CLOSE', 'hourly_close')
            elif side:
                price = float(row.Close)
                position = {'entered_at': close_at.isoformat(), 'side': side, 'entry': price,
                            'initial_stop': price - side * params.initial_stop,
                            'stop': price - side * params.initial_stop, 'extreme': price}
        marked = realised + (position['side'] * (float(row.Close) - position['entry']) if position else 0.0)
        curve.append({'at': close_at.isoformat(), 'equity_points': marked, 'realised_points': realised})
    if position:
        position.update(mark=float(selected.Close.iloc[-1]), marked_at=curve[-1]['at'],
                        unrealised_points=position['side'] * (float(selected.Close.iloc[-1]) - position['entry']))
    return {'trades': trades, 'open_position': position, 'trail_updates': updates,
            'curve': curve, 'signals': signals, 'signals_ignored_while_positioned': ignored,
            'summary': summarize(trades, curve, position, params)}


def summarize(trades: list[dict], curve: list[dict], position: dict | None,
              params: Parameters) -> dict:
    """Keep closed results separate from the final open mark; mark risk daily."""
    wins = [t for t in trades if t['points'] > 0]
    losses = [t for t in trades if t['points'] < 0]
    gross_wins = sum(t['points'] for t in wins)
    gross_losses = -sum(t['points'] for t in losses)
    realised = sum(t['points'] for t in trades)
    peak = dd = 0.0
    for c in curve:
        peak = max(peak, c['equity_points'])
        dd = max(dd, peak - c['equity_points'])
    monthly = []
    prior_mark = 0.0
    for month in sorted({c['at'][:7] for c in curve}):
        ts = [t for t in trades if t['exit_at'].startswith(month)]
        cs = [c for c in curve if c['at'].startswith(month)]
        final_mark = cs[-1]['equity_points']
        monthly.append({'month': month, 'closed_trades': len(ts), 'wins': sum(t['points'] > 0 for t in ts),
                        'closed_points': sum(t['points'] for t in ts),
                        'marked_points_change': final_mark - prior_mark})
        prior_mark = final_mark
    return {'entries': len(trades) + bool(position), 'closed_trades': len(trades), 'wins': len(wins),
            'losses': len(losses), 'breakeven': len(trades) - len(wins) - len(losses),
            'win_rate_pct': 100 * len(wins) / len(trades) if trades else None,
            'closed_points': realised, 'closed_r': realised / params.initial_stop,
            'profit_factor': gross_wins / gross_losses if gross_losses else None,
            'average_win_points': gross_wins / len(wins) if wins else None,
            'average_loss_points': -gross_losses / len(losses) if losses else None,
            'best_trade_points': max((t['points'] for t in trades), default=None),
            'worst_trade_points': min((t['points'] for t in trades), default=None),
            'open_unrealised_points': position['unrealised_points'] if position else 0,
            'marked_total_points': curve[-1]['equity_points'], 'max_minute_close_drawdown_points': dd,
            'closed_points_after_1pt_each_fill': realised - 2 * len(trades),
            'closed_points_after_5pt_each_fill': realised - 10 * len(trades),
            'closed_points_after_10pt_each_fill': realised - 20 * len(trades),
            'monthly': monthly}


def load_spot() -> tuple[pd.DataFrame, dict]:
    """Load the existing one-year spot cache; conflicting duplicates are fatal."""
    candles = []
    sources = []
    for path in sorted((ROOT / 'backend/data/one_year_research/options').glob('spot_*.json')):
        obj = json.loads(path.read_text(encoding='utf-8'))
        items = obj.get('data', {}).get('NIDX_40000003', {}).get('candles') or []
        candles.extend(items)
        if items:
            sources.append(str(path.relative_to(ROOT)))
    one, _ = completed_bars(candles, pd.Timestamp('2026-11-12', tz='Asia/Kolkata'))
    counts = one.groupby(one.index.date).size()
    if not (counts == 375).all():
        raise ValueError('Incomplete spot sessions require explicit gap handling')
    return one, {'source_files': sources, 'symbol': 'BANKNIFTY SPOT', 'code': 'NIDX_40000003',
                 'first_minute': one.index[0].isoformat(), 'last_minute': one.index[-1].isoformat(),
                 'minutes': len(one), 'complete_sessions': len(counts), 'hourly_bars': len(hourly(one))}


def main() -> None:
    """Write an audit-ready one-unit points ledger without enabling paper orders."""
    params = Parameters()
    one, inventory = load_spot()
    result = replay(one, params)
    result.update(inventory=inventory, params=asdict(params))
    OUT.mkdir(exist_ok=True, parents=True)
    source_path = Path('C:/Users/abhi1/.codex/attachments/a1e0902e-8d94-4855-b2b5-0c6877fd9bbb/Pasted text.txt')
    if source_path.exists():
        source_bytes = source_path.read_bytes()
        (OUT / 'original.pine').write_bytes(source_bytes)
        result['source_sha256'] = hashlib.sha256(source_bytes).hexdigest()
    result['assumptions'] = [
        'BANKNIFTY spot index points per unit; not tradable spot orders, futures lots, or option P&L.',
        'Hourly chart aligned at 09:15 IST, six full hours plus the final 15-minute bar.',
        'Confirmed three-left/three-right pivots. No future pivot information used.',
        'Start flat; no pre-dataset pivots invented. No forced daily or end-of-data liquidation.',
        'Entries at signal candle close (process_orders_on_close=true), no pyramiding.',
        'Standing stop fills resolved on one-minute OHLC; gaps fill at open, touches at stop.',
        'Trail recalculated only at hourly closes. Newly marketable stops fill at that close.',
        'Entry candle extremes are excluded from the trailing excursion.',
        'Opposite breakout ignored while positioned; no profit target or partial exit.',
        'No fees or slippage in primary result. Fixed point-per-fill sensitivities are illustrative.',
        'Minute-close drawdown can understate intrabar drawdown.',
        'Local replay is not the TradingView broker emulator; intrabar fill detail can differ.',
        'calc_on_every_tick=true permits different live behaviour; historical ticks are not available.',
        'All observed regular sessions complete. Missing calendar dates are not synthesized.',
    ]
    (OUT / 'spot_result.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    write_report(result)
    print(json.dumps({'inventory': {k: v for k, v in inventory.items() if k != 'source_files'},
                      'summary': result['summary'], 'open_position': result['open_position']}, indent=2))


def write_report(result: dict) -> None:
    """Save monthly results, assumptions, concentration and every simulated trade."""
    s = result['summary']
    ts = result['trades']
    top_two = sum(sorted((t['points'] for t in ts), reverse=True)[:2])
    last_six = [t for t in ts if t['exit_at'][:7] >= '2026-05']
    lines = ['# BANKNIFTY hourly breakout + hybrid trail', '',
        'Offline backtest of the uploaded Pine defaults. Original attachment is unchanged. Research only; no paper or broker strategy activated.', '',
        '## Data and rules', '',
        'BANKNIFTY spot (NIDX_40000003), 3 November 2025 through 30 October 2026: 246 complete sessions, 92,250 one-minute candles, 1,722 hourly chart bars. No verified November spot candles in the local archive. Futures data is not spliced into this spot series.', '',
        'Inputs: pivot length 3; initial stop 250 points; favourable-excursion thresholds 200 / 300 / 400 / 500; corresponding trailing distances 150 / 100 / 75 / 125 points. Long and short enabled. Positions may carry overnight.', '',
        '## Results', '', '| Metric | Value |', '|---|---:|',
        f"| Closed trades | {s['closed_trades']} |",
        f"| Wins / losses | {s['wins']} / {s['losses']} |",
        f"| Win rate | {s['win_rate_pct']:.2f}% |",
        f"| Gross points | {s['closed_points']:+,.2f} |",
        f"| R (250-point initial risk) | {s['closed_r']:+.2f} |",
        f"| Profit factor | {s['profit_factor']:.3f} |",
        f"| Average win / loss | {s['average_win_points']:.2f} / {s['average_loss_points']:.2f} |",
        f"| Maximum minute-close drawdown | {s['max_minute_close_drawdown_points']:,.2f} |",
        f"| Best / worst trade | {s['best_trade_points']:+.2f} / {s['worst_trade_points']:+.2f} |",
        f"| Open unrealised points | {s['open_unrealised_points']:+.2f} |", '',
        '## Stability and execution limits', '',
        f"The two best trades contributed {top_two:,.2f} points; all other trades combined produced {s['closed_points']-top_two:+.2f} points before costs. The May-October 2026 portion had {len(last_six)} closed trades and {sum(t['points'] for t in last_six):+,.2f} points. The full-year gain is not evidence of consistently profitable recent performance.", '',
        'The worst loss exceeded 250 points because an overnight gap passed the stop. The March and April largest winners also benefited from overnight movement. Stop distance does not cap gap loss.', '',
        '| Illustrative execution cost | Closed net points, before any additional fees |', '|---|---:|']
    for pts in (1, 5, 10):
        lines.append(f"| {pts} points each entry and exit | {s[f'closed_points_after_{pts}pt_each_fill']:+,.2f} |")
    lines += ['', '## Monthly performance', '',
        'Trades and closed points are attributed to the exit month. Marked change includes month-end open positions.', '',
        '| Month | Closed trades | Wins | Closed points | Marked equity change |', '|---|---:|---:|---:|---:|']
    for m in s['monthly']:
        lines.append(f"| {m['month']} | {m['closed_trades']} | {m['wins']} | {m['closed_points']:+,.2f} | {m['marked_points_change']:+,.2f} |")
    lines += ['', '## Script details that matter', '',
        '- Trailing starts below +200 using the initial 250-point distance.',
        '- At +500, distance widens from 75 to 125; the stop cannot move backward.',
        '- The title does not enforce an hourly chart.',
        '- There is no barstate.isconfirmed entry guard, so realtime every-tick calculations can enter before an hourly close.',
        '- Reset after a stopout/re-entry clears variables but not the submitted initial exit order; next calculation restores equivalent entry-based defaults in this historical replay.', '',
        'TradingView documents close-tick processing and the different realtime behaviour of calc_on_every_tick: [official strategy documentation](https://www.tradingview.com/pine-script-docs/concepts/strategies/).', '',
        '## Assumptions', ''] + ['- ' + a for a in result['assumptions']]
    lines += ['', '## Trade ledger', '', 'All times IST. Standing-stop touch timestamps identify the minute bucket, not an observed tick.', '',
        '| Entry time | Side | Entry | Exit time | Exit | Points | R | Exit reason |', '|---|---|---:|---|---:|---:|---:|---|']
    for t in ts:
        lines.append(f"| {t['entered_at'][:16]} | {'LONG' if t['side']==1 else 'SHORT'} | {t['entry']:.2f} | {t['exit_at'][:16]} | {t['exit']:.2f} | {t['points']:+.2f} | {t['r']:+.2f} | {t['exit_reason']} |")
    (ROOT / 'BANKNIFTY_HYBRID_TRAIL_REVIEW.md').write_text('\n'.join(lines)+'\n', encoding='utf-8')


if __name__ == '__main__':
    main()
