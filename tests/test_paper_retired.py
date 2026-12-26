import asyncio

import pytest
from fastapi import HTTPException


def test_retired_agent_cannot_start():
    from backend import paper_agent
    agent=paper_agent.PaperAgent()
    result=agent.start(object())
    assert result['strategy_retired'] is True
    assert result['running'] is False
    assert agent.task is None
    assert result['fills_enabled'] is False
    assert not hasattr(agent, '_run')


def test_retired_route_rejects_without_login():
    from backend.routes.paper_trading import start
    with pytest.raises(HTTPException) as error:
        asyncio.run(start())
    assert error.value.status_code==410


@pytest.mark.parametrize('path', [
    '/api/paper-trading/start', '/api/index-swing/live/start',
    '/api/screener/paper/scan', '/api/screener/paper/config',
    '/api/paper/intraday-stocks/scan',
])
def test_all_legacy_paper_activation_routes_reject(path):
    from fastapi import FastAPI
    from backend.routes import paper_trading, index_swing, live_swing, screener, intraday_stocks
    app = FastAPI()
    for module in (paper_trading, index_swing, live_swing, screener, intraday_stocks):
        app.include_router(module.router, prefix='/api')
    async def request(method, target):
        messages = []
        async def receive():
            return {'type': 'http.request', 'body': b'{}', 'more_body': False}
        async def send(message):
            messages.append(message)
        await app({'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1',
                   'method': method, 'scheme': 'http', 'path': target,
                   'raw_path': target.encode(), 'query_string': b'', 'root_path': '',
                   'headers': [(b'content-type', b'application/json')],
                   'client': ('127.0.0.1', 1234), 'server': ('test', 80)}, receive, send)
        return next(message['status'] for message in messages if message['type'] == 'http.response.start')
    assert asyncio.run(request('POST', path)) == 410
    assert asyncio.run(request('GET', '/api/index-swing/scan')) == 410


def test_stock_history_reads_preserve_pending_and_open_records(tmp_path):
    import json
    import sqlite3
    from screener.swing_store import SwingStore
    path = tmp_path / 'history.sqlite'
    saved = {'enabled': True, 'cash': 99000, 'orders': [{'status': 'QUEUED'}],
             'trades': [{'status': 'OPEN', 'quantity': 10, 'mark': 100, 'cost': 1000}],
             'events': [], 'equity_history': []}
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE account(id INTEGER, payload TEXT)')
        db.execute('INSERT INTO account VALUES(1,?)', (json.dumps(saved),))
    before = path.read_bytes()
    store = SwingStore(path)
    result = store.summary(store.read())
    assert result['mode'] == 'archive' and result['enabled'] is False
    assert result['trades'] == saved['trades'] and result['orders'] == saved['orders']
    assert not result['fills_enabled'] and not hasattr(store, 'scan')
    assert path.read_bytes() == before


def test_archive_reads_do_not_create_or_alter_journals(tmp_path):
    from backend.paper_journal import PaperJournal
    from backend.intraday_stock_store import dashboard
    path = tmp_path / 'paper.db'
    assert PaperJournal(path, readonly=True).report()['trade_count'] == 0
    assert not path.exists()
    assert dashboard(tmp_path)['state'] == 'STRATEGY_REMOVED'
    assert list(tmp_path.iterdir()) == []
    journal = PaperJournal(path)
    journal.close_trade({'opened_at': '2026-11-01', 'symbol': 'TEST', 'unrealized_pnl': 20})
    before = path.read_bytes()
    archive = PaperJournal(path, readonly=True)
    assert archive.report()['total_pnl'] == 20
    assert 'TEST' in archive.csv()
    archive.day_audit('2026-11-01')
    assert path.read_bytes() == before


def test_startup_has_no_paper_strategy_worker():
    from pathlib import Path
    from backend.stock_paper_service import service
    assert not hasattr(service, 'start') and not hasattr(service, 'daily_loop')
    root = Path(__file__).resolve().parents[1]
    assert not (root / 'backend/intraday_paper_worker.py').exists()
    launcher = (root / 'run_servers.ps1').read_text(encoding='utf-8')
    startup = launcher.split('function Start-Servers')[1].split('function Stop-Servers')[0]
    assert 'stock-worker' not in startup and 'intraday_paper_worker' not in startup
