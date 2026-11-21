"""Research replay of observed UI labels, not a live indicator implementation."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'backend/data/trendikaterr_research'


def number(value: str) -> float | None:
    return None if value == '∅' else float(value.replace(',', '').replace('−', '-'))


def replay(rows: list[list[str]], entry_pause: tuple[str, str] | None = None,
           start_date: str = '2026-10-01', end_date: str = '2026-11-10') -> dict:
    """Reverse on new opposite labels; daily flat start and 15:15 open exit."""
    days = defaultdict(dict)
    for row in rows:
        at = datetime.strptime(row[0], "%a %d %b '%y %H:%M")
        if not datetime.fromisoformat(start_date) <= at < datetime.fromisoformat(end_date):
            continue
        assert datetime.fromtimestamp(number(row[7]), ZoneInfo('Asia/Kolkata')).replace(tzinfo=None) == at
        assert number(row[12]) == 60
        assert row[14] in ('∅', '0.00', '1.00') and row[15] in ('∅', '0.00', '1.00')
        assert not (number(row[14]) == 1 and number(row[15]) == 1)
        bar = {'at': at, 'open': number(row[1]), 'high': number(row[2]),
               'low': number(row[3]), 'close': number(row[4]),
               'signal': 1 if number(row[14]) == 1 else -1 if number(row[15]) == 1 else 0}
        assert bar['low'] <= min(bar['open'], bar['close']) <= max(bar['open'], bar['close']) <= bar['high']
        if at in days[at.date()]:
            assert days[at.date()][at] == bar
        days[at.date()][at] = bar
    trades, coverage, daily, curve = [], [], [], []
    cumulative = 0.0
    for date, bars in sorted(days.items()):
        start = datetime.combine(date, datetime.min.time()).replace(hour=9, minute=15)
        cutoff = start.replace(hour=15, minute=15)
        expected = [start + timedelta(minutes=i) for i in range(361)]
        missing = [at.strftime('%H:%M') for at in expected if at not in bars]
        coverage.append({'date': str(date), 'rows': len(bars), 'missing_minutes': missing,
                         'included': not missing, 'first': min(bars).isoformat(), 'last': max(bars).isoformat()})
        if missing:
            continue
        position = None
        day_trades = []
        for at in expected:
            bar = bars[at]
            prior = bars.get(at - timedelta(minutes=1)) if at > start else None
            signal = prior['signal'] if prior else 0
            if position and (at == cutoff or (signal and signal != position['side'])):
                points = position['side'] * (bar['open'] - position['entry'])
                trade = {**position, 'exit_at': at.isoformat(), 'exit': bar['open'],
                         'points': round(points, 6), 'reason': 'SESSION_CLOSE' if at == cutoff else 'OPPOSITE_SIGNAL'}
                trades.append(trade)
                day_trades.append(trade)
                cumulative += points
                position = None
            blocked = entry_pause is not None and entry_pause[0] <= at.strftime('%H:%M') < entry_pause[1]
            if at < cutoff and signal and position is None and not blocked:
                position = {'date': str(date), 'signal_at': prior['at'].isoformat(),
                            'entry_at': at.isoformat(), 'side': signal, 'entry': bar['open']}
            marked = cumulative + (position['side'] * (bar['close'] - position['entry']) if position else 0)
            curve.append({'at': at.isoformat(), 'equity_points': marked})
        assert position is None
        daily.append({'date': str(date), 'trades': len(day_trades),
                      'wins': sum(t['points'] > 0 for t in day_trades),
                      'points': round(sum(t['points'] for t in day_trades), 6)})
    summaries = {}
    for month in sorted({str(date)[:7] for date in days}) + ['ALL']:
        ts = [t for t in trades if month == 'ALL' or t['date'].startswith(month)]
        ds = [d for d in daily if month == 'ALL' or d['date'].startswith(month)]
        cs = [c for c in curve if month == 'ALL' or c['at'].startswith(month)]
        gross_win = sum(max(0, t['points']) for t in ts)
        gross_loss = -sum(min(0, t['points']) for t in ts)
        peak = cs[0]['equity_points'] if cs else 0
        drawdown = 0
        for c in cs:
            peak = max(peak, c['equity_points'])
            drawdown = max(drawdown, peak - c['equity_points'])
        summaries[month] = {'sessions': len(ds), 'trades': len(ts),
                            'wins': sum(t['points'] > 0 for t in ts), 'losses': sum(t['points'] < 0 for t in ts),
                            'win_rate': round(100 * sum(t['points'] > 0 for t in ts) / len(ts), 2) if ts else None,
                            'points': round(sum(t['points'] for t in ts), 2),
                            'profit_factor': round(gross_win / gross_loss, 3) if gross_loss else None,
                            'max_close_marked_drawdown_points': round(drawdown, 2),
                            'points_after_1pt_per_fill': round(sum(t['points'] for t in ts) - 2 * len(ts), 2)}
    return {'summaries': summaries, 'daily': daily, 'coverage': coverage, 'trades': trades}


if __name__ == '__main__':
    source = json.loads((DATA / 'nifty_oct_nov_ui.json').read_text(encoding='utf-8'))
    result = replay(source['rows'])
    result['assumptions'] = ['Historical TRENDIKATERR 11 labels; repainting/first-appearance unverified.',
        'NIFTY spot points, not option or futures rupee P&L.',
        '1-minute bars, signal-close confirmation assumed, next minute open fills.',
        'Flat each morning; first new BUY/SELL enters long/short, opposite signal reverses.',
        'Repeated same-side signals ignored; no SL/target; 15:15 open forced close.',
        'Sessions with any missing minute from 09:15 through 15:15 excluded.',
        'Gross results exclude fees/spreads; 1 point per fill is an illustrative sensitivity only.',
        'Drawdown uses minute-close marks and can understate intrabar drawdown.']
    (DATA / 'nifty_oct_nov_result.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    lines = ['# NIFTY TRENDIKATERR historical-label replay', '',
        'Extracted from INDstocks Table View on 10 November 2026. October and November through 9 November; 1-minute NIFTY 50 spot chart, TRENDIKATERR 11.', '',
        '## Assumptions and limits', ''] + ['- ' + x for x in result['assumptions']]
    lines += ['', 'The 8 November partial session (71 displayed bars) is excluded. All 26 included sessions have complete 09:15–15:15 coverage. Dates with no displayed session were not synthesized.', '',
        'This index long/short experiment differs from the proposed independent CE/PE chart strategy. It does not establish option profitability. A new signal is required each morning; an existing trend is not carried into a new trade.', '',
        '## Monthly results', '', '| Period | Sessions | Trades | Wins / losses | Win rate | Gross points | Profit factor | Minute-close drawdown | After 1 point per fill |',
        '|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for month, s in result['summaries'].items():
        lines.append(f"| {month} | {s['sessions']} | {s['trades']} | {s['wins']} / {s['losses']} | {s['win_rate']:.2f}% | {s['points']:+.2f} | {s['profit_factor']:.3f} | {s['max_close_marked_drawdown_points']:.2f} | {s['points_after_1pt_per_fill']:+.2f} |")
    lines += ['', '## Daily results', '', '| Date | Trades | Wins | Gross points |', '|---|---:|---:|---:|']
    for d in result['daily']:
        lines.append(f"| {d['date']} | {d['trades']} | {d['wins']} | {d['points']:+.2f} |")
    lines += ['', '## Trade ledger', '', '| Date | Side | Signal | Entry time | Entry | Exit time | Exit | Points | Exit reason |', '|---|---|---|---|---:|---|---:|---:|---|']
    for t in result['trades']:
        lines.append(f"| {t['date']} | {'LONG' if t['side'] == 1 else 'SHORT'} | {t['signal_at'][11:16]} | {t['entry_at'][11:16]} | {t['entry']:.2f} | {t['exit_at'][11:16]} | {t['exit']:.2f} | {t['points']:+.2f} | {t['reason']} |")
    (ROOT / 'TRENDIKATERR_NIFTY_REVIEW.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    print(json.dumps({'summaries': result['summaries'], 'daily': result['daily'],
        'coverage': [{**c, 'missing_minutes': len(c['missing_minutes'])} for c in result['coverage']]}, indent=2))
