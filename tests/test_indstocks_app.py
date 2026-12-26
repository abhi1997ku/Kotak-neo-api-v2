"""Ensure paper UI cannot expose broker auth/order routes."""
import asyncio
from unittest.mock import AsyncMock, Mock
from backend import indstocks_app
from backend.indstocks_app import app


def test_paper_app_has_only_indstocks_routes():
    paths = [path for path in app.openapi()["paths"] if path.startswith('/api/')]
    assert paths
    paper_routes = {
        '/api/paper/intraday-stocks', '/api/paper/intraday-stocks/scan',
        '/api/paper/supertrend', '/api/paper/trendikaterr',
        '/api/paper/vp-sniper', '/api/paper/vp-sniper/show-browser',
    }
    assert all(p.startswith(('/api/paper-data/indstocks/', '/api/screener/')) or p in paper_routes
               for p in paths)
    assert not any('/index-trend' in p for p in paths)
    assert '/api/orders' not in paths
    assert '/api/auth/status' not in paths


def test_lifespan_does_not_start_paper_vp_sniper(monkeypatch):
    supertrend = Mock()
    trend_following = Mock()
    vp_sniper = Mock(thread=None)
    monkeypatch.setattr(indstocks_app, "worker", supertrend)
    monkeypatch.setattr(indstocks_app.trendikaterr_paper, "worker", trend_following)
    monkeypatch.setattr(indstocks_app.vp_sniper_paper, "worker", vp_sniper)
    monkeypatch.setattr(indstocks_app, "client", Mock())

    async def cycle():
        async with indstocks_app.lifespan(app):
            supertrend.start.assert_called_once()
            trend_following.start.assert_called_once()
            vp_sniper.start.assert_not_called()

    asyncio.run(cycle())


def test_closed_session_does_not_open_provider_stream(monkeypatch):
    import pandas as pd
    monkeypatch.setattr(pd.Timestamp, 'now', staticmethod(lambda **kwargs: pd.Timestamp('2026-10-17 12:00', tz='Asia/Kolkata')))
    from backend.routes.indstocks import stream
    ws = AsyncMock()
    asyncio.run(stream(ws))
    ws.send_json.assert_awaited_once_with({'state': 'Outside regular session'})
    ws.close.assert_awaited_once_with(code=1000)


def test_banknifty_strategy_is_disabled():
    from backend.routes.indstocks import monitor
    state = monitor()
    assert state['status']['state'] == 'NO_STRATEGY'
    assert not state['signals'] and not state['fills_enabled'] and not state['orders_enabled']
    assert '/api/paper-data/indstocks/order-block-research' not in app.openapi()["paths"]
