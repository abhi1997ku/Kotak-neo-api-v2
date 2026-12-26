import pytest
import asyncio
import json
from unittest.mock import Mock
import pandas as pd
from backend.routes import indstocks as routes
from backend.routes.indstocks import index_tick


def test_spot_tick_normalization():
    tick = index_tick({"received_at": "now", "raw": {"mode": "ltp", "instrument": "40000003", "timestamp": 123, "data": {"ltp": 55000}}})
    assert tick["code"] == "NIDX_40000003"
    assert tick["price"] == 55000
    assert not tick["exchange_timestamp_verified"]


@pytest.mark.parametrize("raw", [{}, {"mode": "ltp", "instrument": "48699", "data": {"ltp": 55000}},
    {"mode": "ltp", "instrument": "40000001", "data": {"ltp": float("nan")}},
    {"mode": "ltp", "instrument": "40000001", "data": {"ltp": -1}},
    {"mode": "quote", "instrument": "40000001", "data": {"ltp": 25000}}])
def test_non_index_and_invalid_events_ignored(raw):
    assert index_tick({"raw": raw, "received_at": "now"}) is None


NOW = pd.Timestamp('2026-12-03 10:00:00', tz='Asia/Kolkata')


@pytest.mark.parametrize('lag,fresh', [(0, True), (2, True), (4, False), (-1, False)])
def test_ui_tick_applies_same_provider_and_receipt_age_limit(lag, fresh):
    at = NOW-pd.Timedelta(seconds=lag)
    tick = index_tick(dict(received_at=NOW.isoformat(), raw=dict(mode='ltp', instrument='40000001',
        timestamp=int(at.timestamp()*1000), data={'ltp': 25000})), now=NOW)
    assert tick['freshness']['fresh'] is fresh
    assert tick['freshness']['max_age_seconds'] == 3
    assert not tick['exchange_timestamp_verified']


@pytest.mark.parametrize('state', ['connected', 'disconnected', 'heartbeat'])
def test_control_messages_cannot_renew_the_last_price_timestamp(state, monkeypatch):
    monkeypatch.setattr(routes, 'market_now', lambda: NOW)
    message = routes.index_message(dict(stream_state=state, received_at=NOW.isoformat(), connection_generation=2))
    assert message['state'] == state and message['connection_generation'] == 2
    assert not {'price', 'received_at', 'provider_at', 'freshness'} & message.keys()


def test_outside_session_reference_uses_saved_candles_without_provider(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, 'market_now', lambda: NOW.normalize()+pd.Timedelta(hours=18))
    monkeypatch.setattr('backend.supertrend_paper.ROOT', tmp_path)
    provider = Mock(side_effect=AssertionError('No nighttime provider request'))
    monkeypatch.setattr(routes.client, 'quotes', provider)
    (tmp_path/'NIFTY_candles.json').write_text(json.dumps([dict(ts=int(NOW.timestamp()), c=25000)]))
    response = routes.indices()
    assert response['outside_regular_session'] and response['source'] == 'SAVED_CANDLES'
    assert response['data']['NIDX_40000001']['live_price'] == 25000
    provider.assert_not_called()


def test_outside_session_browser_does_not_subscribe_upstream(monkeypatch):
    monkeypatch.setattr(routes, 'market_now', lambda: NOW.normalize()+pd.Timedelta(hours=18))
    provider = Mock(side_effect=AssertionError('No nighttime subscription'))
    monkeypatch.setattr(routes.client, 'stream', provider)
    messages = []

    class Browser:
        async def accept(self): pass
        async def close(self, **kwargs): pass
        async def send_json(self, value): messages.append(value)

    asyncio.run(routes.indices_stream(Browser()))
    assert messages[0]['state'] == 'outside_session'
    provider.assert_not_called()


def test_quiet_browser_disconnect_releases_subscription_without_waiting_for_price(monkeypatch):
    monkeypatch.setattr(routes, 'market_now', lambda: NOW)

    async def scenario():
        entered, closed = asyncio.Event(), asyncio.Event()

        async def source():
            try:
                entered.set()
                await asyncio.Event().wait()
                yield {}
            finally:
                closed.set()

        class Browser:
            async def receive(self):
                await entered.wait()
                return {'type': 'websocket.disconnect'}

        await asyncio.wait_for(routes.relay(Browser(), source(), lambda event: event), .5)
        assert closed.is_set()

    asyncio.run(scenario())


def test_local_clock_probe_is_answered_without_a_provider_tick(monkeypatch):
    monkeypatch.setattr(routes, 'market_now', lambda: NOW)

    async def scenario():
        entered = asyncio.Event()
        messages = []

        async def source():
            entered.set()
            await asyncio.Event().wait()
            yield {}

        class Browser:
            calls = 0
            async def receive(self):
                await entered.wait()
                self.calls += 1
                if self.calls == 1:
                    return {'type': 'websocket.receive', 'text': json.dumps({'type': 'clock', 'id': 7})}
                return {'type': 'websocket.disconnect'}
            async def send_json(self, value): messages.append(value)

        await asyncio.wait_for(routes.relay(Browser(), source(), lambda event: event), .5)
        assert messages == [dict(state='clock', id=7, server_at=NOW.isoformat())]

    asyncio.run(scenario())
