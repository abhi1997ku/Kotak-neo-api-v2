import asyncio
import threading
from collections import deque
from types import SimpleNamespace
from copy import deepcopy
import pandas as pd
import pytest
import backend.paper_ticks as ticks_module


def test_silent_stream_closes_and_reconnects(monkeypatch):
    calls, closed = [], []
    async def stream(*args, **kwargs):
        calls.append(1)
        try:
            await asyncio.Event().wait()
            yield {}
        finally:
            closed.append(1)
    original_wait = asyncio.wait_for
    original_sleep = asyncio.sleep
    async def fast_wait(awaitable, timeout):
        return await original_wait(awaitable, timeout=0.01)
    async def fast_sleep(delay):
        if len(calls) >= 2:
            raise asyncio.CancelledError
        await original_sleep(0)
    monkeypatch.setattr(ticks_module, 'client', SimpleNamespace(stream=stream))
    monkeypatch.setattr(ticks_module.asyncio, 'wait_for', fast_wait)
    monkeypatch.setattr(ticks_module.asyncio, 'sleep', fast_sleep)
    receiver = ticks_module.PaperTicks.__new__(ticks_module.PaperTicks)
    receiver.code = 'NFO_123'
    receiver.lock = threading.Lock()
    receiver.connected = True
    receiver.stopped = threading.Event()
    receiver.attempts = 0
    receiver.last_error = None
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(receiver.run())
    assert len(calls) == len(closed) == 2
    assert receiver.connected is False


def test_stop_marks_disconnected_and_cancels_task():
    from unittest.mock import Mock
    receiver = ticks_module.PaperTicks.__new__(ticks_module.PaperTicks)
    receiver.stopped = threading.Event()
    receiver.lock = threading.Lock()
    receiver.connected = True
    receiver.loop = Mock()
    receiver.loop.is_closed.return_value = False
    receiver.task = Mock()
    receiver.stop()
    assert receiver.stopped.is_set()
    assert not receiver.connected
    receiver.loop.call_soon_threadsafe.assert_called_once_with(receiver.task.cancel)


NOW = pd.Timestamp('2026-11-27 10:00:02', tz='Asia/Kolkata')


def price_event(at=NOW, price=100., received=NOW):
    return {'received_at': received.isoformat(), 'raw': {'mode': 'ltp', 'instrument': 'NIDX:1',
            'timestamp': int(at.timestamp()*1000), 'data': {'ltp': price}}}


def tick_reader():
    reader = ticks_module.PaperTicks('NIDX_1', autostart=False, clock=lambda: NOW)
    reader.attempts = 1
    reader.connected_at = (NOW - pd.Timedelta(seconds=2)).isoformat()
    return reader


def test_timestamped_tick_source_age_and_snapshot_does_not_consume_candles():
    reader = tick_reader()
    assert reader.accept(price_event())
    latest, fresh = reader.latest_tick(NOW)
    assert fresh and latest['provider_at'] == NOW.tz_convert('UTC').isoformat()
    assert len(reader.pending) == 1
    assert not reader.latest_tick(NOW + pd.Timedelta(seconds=4))[1]
    assert len(reader.drain()[0]) == 1
    assert reader.drain()[0] == []


def test_option_ltp_mark_does_not_accumulate_an_unused_candle_buffer():
    reader = ticks_module.PaperTicks('NIDX_1', autostart=False, clock=lambda: NOW, buffer_ticks=False)
    reader.pending = deque(maxlen=1)
    for milliseconds in (100, 50, 0):
        at = NOW - pd.Timedelta(milliseconds=milliseconds)
        assert reader.accept(price_event(at=at, received=at))
    latest, fresh = reader.latest_tick()
    assert fresh and latest['code'] == 'NIDX_1'
    assert not reader.pending and not reader.overflow


def test_shared_heartbeat_proves_transport_only_and_never_refreshes_a_price():
    clock = [NOW]
    reader = ticks_module.PaperTicks('NIDX_1', autostart=False, clock=lambda: clock[0])
    assert reader.accept(price_event())
    before = deepcopy(reader.latest)
    clock[0] += pd.Timedelta(seconds=4)
    assert reader.accept(dict(stream_state='heartbeat', connected=True, connection_generation=1,
                              received_at=clock[0].isoformat(), stream_diagnostics={'upstream_connections': 1}))
    latest, fresh = reader.latest_tick()
    assert latest == before and not fresh and reader.connected
    assert reader.health()['stream_diagnostics']['upstream_connections'] == 1


def test_shared_disconnect_and_reconnect_are_visible_without_fabricating_ticks():
    reader = tick_reader()
    frame = price_event()
    frame['connection_generation'] = 4
    assert reader.accept(frame)
    assert reader.accept(dict(stream_state='disconnected', connection_generation=4,
                              stream_diagnostics={'close_code': 1006, 'reason': 'CONNECTION_CLOSED'}))
    assert not reader.latest_tick()[1] and not reader.connected
    assert reader.gap_generation == 1
    assert reader.accept(dict(stream_state='connected', connection_generation=5))
    assert reader.latest['connection_generation'] == 4
    # A new connection must deliver a new price, not reuse the old one as current.
    assert not reader.latest_tick()[1]


@pytest.mark.parametrize('kind', ['missing', 'stale', 'future', 'fractional', 'boolean_price'])
def test_invalid_stream_times_and_prices_invalidate_freshness(kind):
    reader = tick_reader()
    assert reader.accept(price_event())
    frame = price_event()
    if kind == 'missing': frame['raw'].pop('timestamp')
    if kind == 'stale': frame['raw']['timestamp'] -= 4000
    if kind == 'future': frame['raw']['timestamp'] += 1000
    if kind == 'fractional': frame['raw']['timestamp'] += .5
    if kind == 'boolean_price': frame['raw']['data']['ltp'] = True
    assert not reader.accept(frame)
    assert not reader.latest_tick(NOW)[1]
    assert reader.health()['gap_generation'] == 1


def test_duplicate_does_not_refresh_source_and_out_of_order_tick_flags_gap():
    reader = tick_reader()
    assert reader.accept(price_event())
    assert not reader.accept(price_event(received=NOW + pd.Timedelta(seconds=1)))
    assert len(reader.pending) == 1
    assert pd.Timestamp(reader.latest['received_at']) == NOW
    assert not reader.accept(price_event(NOW - pd.Timedelta(seconds=1)))
    assert reader.health()['last_error']


def quote_event(at=NOW):
    data = {'market_depth': {'NFO_123': {'depth': [
        {'buy': {'price': '99', 'quantity': '100'}, 'sell': {'price': '100', 'quantity': '100'}}]}}}
    return {'received_at': NOW.isoformat(), 'raw': {'mode': 'quote', 'instrument': '123',
            'timestamp': int(at.timestamp()*1000), 'data': data}}


def test_quote_receiver_keeps_same_frame_evidence_and_rejects_conflicting_frames():
    reader = ticks_module.PaperQuotes('NFO_123', autostart=False, clock=lambda: NOW)
    frame = quote_event()
    assert reader.accept(frame)
    snapshot = reader.snapshot(NOW)
    assert snapshot['stream_event'] == frame['raw']
    assert snapshot['data']['NFO_123'] == frame['raw']['data']
    assert not reader.accept(deepcopy(frame))
    frame['raw']['data']['market_depth']['NFO_123']['depth'][0]['buy']['price'] = '98'
    assert not reader.accept(frame)
    from backend.supertrend_options import PaperFillError
    with pytest.raises(PaperFillError): reader.snapshot(NOW)


def test_quote_receiver_requires_depth_and_cannot_fallback_to_ltp():
    reader = ticks_module.PaperQuotes('NFO_123', autostart=False, clock=lambda: NOW)
    frame = quote_event()
    frame['raw']['data'] = {'ltp': 100}
    assert reader.accept(frame)  # Traffic is alive; quote lacks executable depth.
    assert reader.health()['connected']
    from backend.supertrend_options import PaperFillError
    with pytest.raises(PaperFillError, match='OPTION_STREAM_DEPTH_UNAVAILABLE'):
        reader.snapshot(NOW)
