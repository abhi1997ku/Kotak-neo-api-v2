"""Paper-only background worker. Start explicitly with python -m backend.intraday_paper_worker."""
import json
import sqlite3
import time
import csv
import io
import copy
import requests
import pandas as pd
from backend.indstocks_data import client
from backend.intraday_stock_store import ROOT, dashboard
from backend.intraday_stock_mapping import build
from backend.indstocks_monitor import completed_bars
from screener.intraday_stocks import rank, entry_signals
from screener.intraday_execution import new_account, queue, process, equity


def write(path, payload):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(payload))
    temporary.replace(path)


def refresh_mapping(now):
    path = ROOT/'universe.json'
    if path.exists():
        saved = json.loads(path.read_text())
        if saved['as_of'] == str(now.date()) and saved.get('universe_filter') == 'NSE_FNO_ONLY':
            return
    for source in ('equity', 'index', 'fno'):
        response = requests.get('https://api.indstocks.com/market/instruments', params={'source': source},
                                headers={'Authorization': client.token()}, timeout=(5, 20), allow_redirects=False)
        if response.status_code != 200:
            raise ValueError('Instrument master unavailable')
        rows = list(csv.DictReader(io.StringIO(response.text.lstrip('\ufeff'))))
        if not rows or 'SECURITY_ID' not in rows[0]:
            raise ValueError('Invalid instrument master')
        write(ROOT/(source+'_master.json'), rows)
    build()


def update_frames(mapping, symbols, frames, now, persist=True):
    cash_codes = dict(mapping['stocks'])
    # An existing position must still be managed after eligibility changes.
    if any(s not in cash_codes for s in symbols):
        master = json.loads((ROOT/'equity_master.json').read_text())
        for symbol in symbols:
            if symbol not in cash_codes:
                matches = [r for r in master if r.get('EXCH') == 'NSE' and r.get('SERIES') == 'EQ' and r.get('TRADING_SYMBOL') == symbol]
                if len(matches) != 1:
                    raise ValueError('Cannot resolve existing position')
                cash_codes[symbol] = 'NSE_'+matches[0]['SECURITY_ID']
    codes = {mapping['benchmark']: '__benchmark__', **{cash_codes[s]: s for s in symbols}}
    start = now.normalize()+pd.Timedelta(hours=9, minutes=15)
    for offset in range(0, len(codes), 5):
        batch = list(codes)[offset:offset+5]
        starts = [max(start, frames[codes[c]].index[-1]-pd.Timedelta(minutes=2))
                  if codes[c] in frames and len(frames[codes[c]]) else start for c in batch]
        response = client.history(batch, int(min(starts).timestamp()*1000), int(now.timestamp()*1000))
        for code in batch:
            symbol = codes[code]
            candles = response['data'].get(code, {}).get('candles', [])
            if not candles:
                raise ValueError('Missing current candles')
            current, _ = completed_bars(candles, now)
            old = frames.get(symbol)
            if old is None:
                path = ROOT/'history'/(code+'.json')
                if path.exists():
                    old, _ = completed_bars(json.loads(path.read_text()), now)
            merged = pd.concat([old, current]) if old is not None else current
            frames[symbol] = merged[~merged.index.duplicated(keep='last')].sort_index()
            if not persist:
                continue
            saved = frames[symbol]
            export = saved[['Open','High','Low','Close','Volume']].rename(columns=dict(Open='o',High='h',Low='l',Close='c',Volume='v')).copy()
            export['ts'] = saved.index.as_unit('s').asi8
            candles = export.to_dict('records')
            write(ROOT/'history'/(code+'.json'), candles)


def cycle(frames, account):
    now = pd.Timestamp.now(tz='Asia/Kolkata')
    if now.weekday() >= 5 or not '09:15' <= now.strftime('%H:%M') <= '15:35':
        return dict(state='OUTSIDE SESSION', checked_at=now.isoformat())
    refresh_mapping(now)
    mapping = json.loads((ROOT/'universe.json').read_text())
    dashboard()
    # Warm disk history and current-session candles ahead of the fixed deadline.
    for slot in ('09:45', '11:00'):
        cutoff = pd.Timestamp(str(now.date())+' '+slot, tz='Asia/Kolkata')
        key = '_warmed_'+cutoff.isoformat()
        if cutoff-pd.Timedelta(minutes=10) <= now < cutoff and key not in frames:
            write(ROOT/'worker_status.json', dict(state='PREPARING', checked_at=now.isoformat(), slot=slot))
            update_frames(mapping, list(mapping['stocks']), frames, now)
            frames[key] = True
            now = pd.Timestamp.now(tz='Asia/Kolkata')
    with sqlite3.connect(ROOT/'journal.sqlite') as db:
        snapshots = [json.loads(r[0]) for r in db.execute('SELECT payload FROM snapshots WHERE day=? ORDER BY slot', (str(now.date()),))]
        for slot in ('09:45', '11:00'):
            cutoff = pd.Timestamp(str(now.date())+' '+slot, tz='Asia/Kolkata')
            if cutoff > now or any(s['slot'] == slot for s in snapshots):
                continue
            started = time.monotonic()
            update_frames(mapping, list(mapping['stocks']), frames, now, persist=False)
            rows, excluded = rank({s: frames[s] for s in mapping['stocks']}, frames['__benchmark__'], cutoff)
            observed = pd.Timestamp.now(tz='Asia/Kolkata')
            snapshot = dict(day=str(now.date()), slot=slot, rows=rows, excluded=excluded,
                            processing_seconds=round(time.monotonic()-started, 3),
                            observed_at=observed.isoformat(), historical_reconstruction=observed-cutoff > pd.Timedelta(minutes=2),
                            universe_count=len(mapping['stocks']), status='WATCH' if rows else 'NO TRADE')
            db.execute('INSERT OR IGNORE INTO snapshots VALUES (?,?,?)', (str(now.date()), slot, json.dumps(snapshot)))
            snapshots.append(snapshot)
    eligible = [s for s in snapshots if not s['historical_reconstruction']]
    chosen = [r for r in eligible[-1]['rows'] if r['symbol'] in mapping['stocks']] if eligible else []
    for order in account['orders']:
        if order['status'] == 'QUEUED' and order['symbol'] not in mapping['stocks']:
            order.update(status='SKIPPED', reason='NO_LONGER_FNO_ELIGIBLE')
    active = {t['symbol'] for t in account['trades'] if t['status'] == 'OPEN'}
    pending = {o['symbol'] for o in account['orders'] if o['status'] == 'QUEUED'}
    symbols = sorted(active | pending | {r['symbol'] for r in chosen})
    now = pd.Timestamp.now(tz='Asia/Kolkata')
    if symbols:
        update_frames(mapping, symbols, frames, now)
        cutoff = now.floor('min')-pd.Timedelta(minutes=1)
        first = pd.Timestamp(account['last_bar'])+pd.Timedelta(minutes=1) if account['last_bar'] and active else cutoff
        for stamp in pd.date_range(first, cutoff, freq='min'):
            bars = {s: frames[s].loc[stamp].to_dict() for s in symbols if stamp in frames[s].index}
            process(account, bars, stamp)
        # New signals use actual observation time; historical confirmations cannot fill.
        for signal in entry_signals(frames, frames['__benchmark__'], chosen, now):
            queue(account, signal, pd.Timestamp.now(tz='Asia/Kolkata'))
    account['equity'] = equity(account)
    write(ROOT/'paper_account.json', account)
    return dict(state='RUNNING', checked_at=pd.Timestamp.now(tz='Asia/Kolkata').isoformat(),
                shortlist=len(chosen), message='No timely shortlist today' if not chosen else 'Monitoring confirmed setups')


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    lock = sqlite3.connect(ROOT/'worker_lock.sqlite', timeout=0)
    lock.execute('CREATE TABLE IF NOT EXISTS worker(id INTEGER)')
    lock.commit()
    lock.execute('BEGIN EXCLUSIVE')
    path = ROOT/'paper_account.json'
    account = json.loads(path.read_text()) if path.exists() else new_account()
    frames = {}
    while True:
        try:
            updated = copy.deepcopy(account)
            status = cycle(frames, updated)
            account = updated
        except Exception as exc:
            status = dict(state='PAUSED', error_type=type(exc).__name__, checked_at=pd.Timestamp.now(tz='Asia/Kolkata').isoformat())
        write(ROOT/'worker_status.json', status)
        time.sleep(5)


if __name__ == '__main__':
    main()
