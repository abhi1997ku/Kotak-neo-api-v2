"""Stream-to-signal integration with no sockets, credentials or production data."""
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock

import pandas as pd
import pytest

from backend.indstocks_data import INDstocksError
from backend.paper_ticks import PaperQuotes, PaperTicks
from backend.supertrend_options import PaperFillError
from backend.supertrend_paper import Config, INDEX_CODES, Journal, Portfolio
from backend.supertrend_worker import SupertrendWorker


DAY = "2026-11-27"
START = pd.Timestamp(f"{DAY} 09:20", tz="Asia/Kolkata")


def candle(at, opening=100., high=101., low=99., close=100.):
    return dict(ts=int(at.timestamp()), o=opening, h=high, l=low, c=close, v=0)


def warm_history():
    previous = pd.date_range("2026-11-26 09:15", periods=375, freq="min", tz="Asia/Kolkata")
    today = pd.date_range(f"{DAY} 09:15", periods=5, freq="min", tz="Asia/Kolkata")
    return [candle(at) for at in previous.append(today)]


@pytest.fixture
def setup_worker(tmp_path):
    clock = [START]
    provider = Mock()
    provider.history.side_effect = AssertionError("Unexpected REST history request")
    provider.quotes.side_effect = AssertionError("REST depth cannot substitute provider time")
    provider.stream.side_effect = AssertionError("No network or background receiver in tests")

    def tick_factory(code):
        receiver = PaperTicks(code, provider=provider, clock=lambda: clock[0], autostart=False)
        receiver.connected_at = START.isoformat()
        receiver.attempts = 1
        return receiver

    def quote_factory(code):
        return PaperQuotes(code, provider=provider, clock=lambda: clock[0], autostart=False)

    worker = SupertrendWorker(tmp_path, provider=provider, clock=lambda: clock[0],
                              tick_factory=tick_factory, quote_factory=quote_factory,
                              option_tick_factory=tick_factory, background_history=False,
                              config=Config(quote_time_policy="provider_event_required"))
    worker.portfolio = Portfolio(Journal(tmp_path / "paper.sqlite"))
    for name in worker.config.symbols:
        worker.commit_candles(name, warm_history(), clock[0], source="REST_REPAIR")
        worker.rest_initialized.add(name)
        worker.ticks[name] = tick_factory(INDEX_CODES[name])
    return worker, provider, clock


def feed_minute(receiver, *, first=0, last=60):
    """A complete strong green minute closes when the 09:21 tick arrives."""
    for seconds in range(first, last + 1, 5):
        at = START + pd.Timedelta(seconds=seconds)
        price = 100. if seconds == 0 else 120.
        event = dict(raw=dict(mode="ltp", instrument=receiver.code.replace("_", ":"),
                              timestamp=int(at.timestamp() * 1000), data={"ltp": price}),
                     connected_at=receiver.connected_at,
                     received_at=(at + pd.Timedelta(milliseconds=100)).isoformat())
        assert receiver.accept(event)


def option_contract():
    return dict(index="NIFTY", code="NFO_123", symbol="NIFTY-TEST-CE", quantity=195,
                lot_size=65, lots=3, option_type="CE", side="CE", strike=100., expiry="2026-12-01")


def option_event(now):
    at = now - pd.Timedelta(milliseconds=500)
    return dict(received_at=(at + pd.Timedelta(milliseconds=100)).isoformat(),
                raw=dict(mode="quote", instrument="NFO:123", timestamp=int(at.timestamp() * 1000),
                         data={"market_depth": {"depth": [
                             {"buy": {"price": "99", "quantity": "195"},
                              "sell": {"price": "100", "quantity": "195"}}]}}))


def test_healthy_stream_completes_bar_and_drives_colour_flip_without_rest(setup_worker):
    worker, provider, clock = setup_worker
    worker.execute_all = Mock()  # Inspect the signal, independently of option liquidity.
    for receiver in worker.ticks.values():
        feed_minute(receiver)
    clock[0] = START + pd.Timedelta(seconds=60.2)
    worker.cycle()
    provider.history.assert_not_called()
    provider.quotes.assert_not_called()
    provider.stream.assert_not_called()
    for name in worker.config.symbols:
        item = worker.portfolio.state["symbols"][name]
        assert item["last_bar"] == (START + pd.Timedelta(minutes=1)).isoformat()
        assert item["colour"] == "GREEN"
        assert item["signal_source"] == "STREAM"
        assert item["pending"]["side"] == "CE"
        assert item["data_error"] is None
        assert worker.candles[name][-1]["source"] == "stream"
        assert worker.candles[name][-1]["c"] == 120


def test_stream_batch_clock_is_sampled_after_each_index_drain(setup_worker):
    worker, provider, clock = setup_worker
    for receiver in worker.ticks.values():
        feed_minute(receiver)
    clock[0] = START + pd.Timedelta(seconds=60.2)
    old_cycle_clock = clock[0]
    bank = worker.ticks["BANKNIFTY"]
    drain = bank.drain_snapshot

    def arriving_during_other_index_work():
        # This frame arrives after the cycle starts, before BANKNIFTY's drain.
        # A stale shared clock would incorrectly classify its receipt as future.
        at = START + pd.Timedelta(seconds=60.5)
        assert bank.accept(dict(
            raw=dict(mode="ltp", instrument=bank.code.replace("_", ":"),
                     timestamp=int(at.timestamp() * 1000), data={"ltp": 121.}),
            connected_at=bank.connected_at,
            received_at=(at + pd.Timedelta(milliseconds=100)).isoformat()))
        clock[0] = START + pd.Timedelta(seconds=60.7)
        return drain()

    bank.drain_snapshot = arriving_during_other_index_work
    worker.consume_streams(old_cycle_clock)
    for item in worker.portfolio.state["symbols"].values():
        assert item["last_bar"] == (START + pd.Timedelta(minutes=1)).isoformat()
        assert item["stream"]["candle_issues"] == []
        assert item["pending"]["side"] == "CE"
        assert item["data_error"] is None
    provider.history.assert_not_called()


def test_post_drain_clock_does_not_accept_actually_future_receipts(setup_worker):
    worker, provider, clock = setup_worker
    for receiver in worker.ticks.values():
        feed_minute(receiver)
    # The batch contains receipts through 09:21:00.100 but even the fresh
    # post-drain clock remains earlier. This is a real future-time anomaly.
    clock[0] = START + pd.Timedelta(seconds=59.9)
    worker.consume_streams(clock[0] - pd.Timedelta(seconds=1))
    for item in worker.portfolio.state["symbols"].values():
        assert "FUTURE_STREAM_TIME" in item["stream"]["candle_issues"]
        assert item["pending"] is None
        assert item["data_error"] == "STREAM_GAP_WAITING_REPAIR"
        assert item["last_bar"] == START.isoformat()
    provider.history.assert_not_called()


def test_entry_spot_uses_post_snapshot_clock_for_newly_arrived_tick(setup_worker):
    worker, provider, clock = setup_worker
    receiver = worker.ticks['NIFTY']
    earlier = clock[0]
    actual = receiver.latest_tick
    def arrived():
        clock[0] += pd.Timedelta(milliseconds=200)
        assert receiver.accept(dict(
            raw=dict(mode='ltp', instrument=receiver.code.replace('_', ':'),
                     timestamp=int((clock[0]-pd.Timedelta(milliseconds=100)).timestamp()*1000), data={'ltp': 123.}),
            received_at=clock[0].isoformat(), connected_at=receiver.connected_at))
        return actual()
    receiver.latest_tick = arrived
    assert worker.fresh_spot('NIFTY', earlier) == 123.


def test_partial_stream_minute_repairs_from_rest_without_backfilled_entry(setup_worker):
    worker, provider, clock = setup_worker
    worker.execute_all = Mock()
    for receiver in worker.ticks.values():
        feed_minute(receiver, first=20)
    repaired = warm_history() + [candle(START, 100., 120., 100., 120.)]
    provider.history.side_effect = None
    provider.history.return_value = {"data": {code: {"candles": repaired} for code in INDEX_CODES.values()}}
    clock[0] = START + pd.Timedelta(seconds=64)
    worker.cycle()
    provider.history.assert_called_once()
    for item in worker.portfolio.state["symbols"].values():
        assert item["last_bar"] == (START + pd.Timedelta(minutes=1)).isoformat()
        assert item["colour"] == "GREEN"
        assert item["signal_source"] == "REST_REPAIR"
        assert item["pending"] is None and item["position"] is None
        assert item.get("last_signal") is None
    assert worker.portfolio.state["trades"] == []


def test_one_index_repair_failure_does_not_block_other_healthy_stream(setup_worker):
    worker, provider, clock = setup_worker
    worker.execute_all = Mock()
    feed_minute(worker.ticks["NIFTY"])
    feed_minute(worker.ticks["BANKNIFTY"], first=20)
    provider.history.side_effect = INDstocksError("INDstocks network request failed or timed out")
    clock[0] = START + pd.Timedelta(seconds=64)
    worker.cycle()
    provider.history.assert_called_once()
    assert provider.history.call_args.args[0] == [INDEX_CODES["BANKNIFTY"]]
    nifty = worker.portfolio.state["symbols"]["NIFTY"]
    bank = worker.portfolio.state["symbols"]["BANKNIFTY"]
    assert nifty["last_bar"] == (START + pd.Timedelta(minutes=1)).isoformat()
    assert nifty["signal_source"] == "STREAM" and nifty["data_error"] is None
    assert nifty["pending"]["side"] == "CE"
    assert bank["data_error"] == "INDSTOCKS_DATA_UNAVAILABLE"
    assert bank["pending"] is None


def test_midminute_disconnect_repairs_candle_and_suppresses_recovery_entry(setup_worker):
    worker, provider, clock = setup_worker
    worker.execute_all = Mock()
    for receiver in worker.ticks.values():
        feed_minute(receiver, last=25)
    clock[0] = START + pd.Timedelta(seconds=25.2)
    worker.cycle()
    provider.history.assert_not_called()
    for receiver in worker.ticks.values():
        receiver.gap_generation += 1
        receiver.attempts += 1
        receiver.connected_at = (START + pd.Timedelta(seconds=30)).isoformat()
        feed_minute(receiver, first=30)
    repaired = warm_history() + [candle(START, 100., 120., 100., 120.)]
    provider.history.side_effect = None
    provider.history.return_value = {"data": {code: {"candles": repaired} for code in INDEX_CODES.values()}}
    clock[0] = START + pd.Timedelta(seconds=64)
    worker.cycle()
    provider.history.assert_called_once()
    for item in worker.portfolio.state["symbols"].values():
        assert item["last_bar"] == (START + pd.Timedelta(minutes=1)).isoformat()
        assert item["signal_source"] == "REST_REPAIR"
        assert item["pending"] is None and item["position"] is None
        assert item.get("last_signal") is None


def test_option_quote_uses_timestamped_same_frame_and_never_rest_depth(setup_worker):
    worker, provider, clock = setup_worker
    receiver = worker.quote_factory("NFO_123")
    assert receiver.accept(option_event(clock[0]))
    worker.option_streams["NFO_123"] = receiver
    fill = worker.option_quote(option_contract(), "BUY")
    assert fill["price"] == 100 and fill["quantity"] == 195
    assert fill["provider_time_verified"] is True
    assert fill["exchange_time_verified"] is False
    assert worker.portfolio.state["symbols"]["NIFTY"]["quote_clock"]["status"] == "PROVIDER_TIME_VERIFIED"
    provider.quotes.assert_not_called()
    provider.history.assert_not_called()


def test_missing_option_source_time_blocks_fill_without_rest_fallback(setup_worker):
    worker, provider, clock = setup_worker
    receiver = worker.quote_factory("NFO_123")
    event = option_event(clock[0])
    del event["raw"]["timestamp"]
    assert not receiver.accept(event)
    worker.option_streams["NFO_123"] = receiver
    before = deepcopy(worker.portfolio.state["symbols"]["NIFTY"].get("position"))
    with pytest.raises(PaperFillError, match="UNVERIFIED_OPTION_QUOTE_TIME"):
        worker.option_quote(option_contract(), "BUY")
    assert worker.portfolio.state["symbols"]["NIFTY"].get("position") == before
    assert worker.portfolio.state["symbols"]["NIFTY"]["quote_clock"]["provider_time_verified"] is False
    provider.quotes.assert_not_called()


def receipt_quote(now, units=195):
    """Observed REST shape; deliberately contains no provider timestamp."""
    return dict(received_at=now.isoformat(), data={"NFO_123": {"market_depth": {"NFO_123": {"depth": [
        {"buy": {"price": "99", "quantity": str(units)}, "sell": {"price": "100", "quantity": str(units)}}]}}}})


def test_receipt_estimate_uses_depth_and_never_claims_provider_time(setup_worker):
    worker, provider, clock = setup_worker
    worker.config = replace(worker.config, quote_time_policy="receipt_estimate")
    provider.quotes.side_effect = None
    provider.quotes.return_value = receipt_quote(clock[0])
    fill = worker.option_quote(option_contract(), "BUY")
    assert fill['price'] == 100 and fill['quantity'] == 195
    assert fill['provider_time_verified'] is False and fill['exchange_time_verified'] is False
    assert fill['market_data_at'] is None and fill['execution_source'] == 'RECEIVED_OPTION_DEPTH_ESTIMATE'
    quality = worker.portfolio.state['symbols']['NIFTY']['quote_clock']
    assert quality['status'] == 'RECEIPT_ONLY_ESTIMATE' and quality['receipt_time_verified'] is True
    assert quality['received_at'] == clock[0].isoformat()
    assert not worker.option_streams
    provider.stream.assert_not_called()


@pytest.mark.parametrize('kind,reason', [('stale', 'STALE_OPTION_QUOTE'), ('thin', 'INSUFFICIENT_OPTION_DEPTH'),
                                        ('missing', 'INVALID_OPTION_DEPTH')])
def test_receipt_mode_still_blocks_unusable_depth_and_preserves_open_position(setup_worker, kind, reason):
    worker, provider, clock = setup_worker
    worker.config = replace(worker.config, quote_time_policy='receipt_estimate')
    response = receipt_quote(clock[0], units=1 if kind == 'thin' else 195)
    if kind == 'stale': response['received_at'] = (clock[0] - pd.Timedelta(seconds=4)).isoformat()
    if kind == 'missing': response['data']['NFO_123'] = {'live_price': 100}
    provider.quotes.side_effect = None
    provider.quotes.return_value = response
    old = dict(option_contract(), id='outage-entry', premium=100., entered_at=START.isoformat())
    worker.portfolio.state['symbols']['NIFTY'].update(position=old, exit_reason='SESSION_SQUARE_OFF')
    worker.execute('NIFTY')
    item = worker.portfolio.state['symbols']['NIFTY']
    assert item['position'] == old and item['error'] == reason
    assert worker.portfolio.state['trades'] == []


def test_receipt_mode_does_not_use_response_finishing_after_market_close(setup_worker):
    worker, provider, clock = setup_worker
    worker.config = replace(worker.config, quote_time_policy='receipt_estimate')
    clock[0] = pd.Timestamp(f'{DAY} 15:29:59', tz='Asia/Kolkata')
    def delayed(codes):
        clock[0] += pd.Timedelta(seconds=2)
        return receipt_quote(clock[0])
    provider.quotes.side_effect = delayed
    with pytest.raises(PaperFillError, match='OUTSIDE_MARKET_SESSION'):
        worker.option_quote(option_contract(), 'SELL')


def test_receipt_mode_keeps_request_duration_limit(setup_worker, monkeypatch):
    worker, provider, clock = setup_worker
    worker.config = replace(worker.config, quote_time_policy='receipt_estimate')
    provider.quotes.side_effect = None
    provider.quotes.return_value = receipt_quote(clock[0])
    monkeypatch.setattr('backend.supertrend_worker.time.monotonic', Mock(side_effect=[1., 5.]))
    with pytest.raises(PaperFillError, match='SLOW_QUOTE_RESPONSE'):
        worker.option_quote(option_contract(), 'BUY')


def test_receipt_estimate_evidence_persists_after_recovery_exit(setup_worker):
    worker, provider, clock = setup_worker
    worker.config = replace(worker.config, quote_time_policy='receipt_estimate')
    provider.quotes.side_effect = None
    provider.quotes.return_value = receipt_quote(clock[0])
    previous = dict(option_contract(), id='saved-old-entry', premium=100., entered_at='2026-11-26T10:00:00+05:30',
                    management_gap_since='2026-11-26T11:00:00+05:30')
    worker.portfolio.state['symbols']['NIFTY']['position'] = previous
    worker.execute('NIFTY')
    trade = worker.portfolio.state['trades'][0]
    assert trade['id'] == previous['id'] and trade['entered_at'] == previous['entered_at']
    assert trade['management_gap_since'] == previous['management_gap_since']
    assert trade['mark_time_basis'] == 'RECEIPT_ONLY'
    assert trade['mark_execution_source'] == 'RECEIVED_OPTION_DEPTH_ESTIMATE'
    assert trade['exit_quote']['provider_time_verified'] is False
    assert worker.portfolio.state['symbols']['NIFTY']['position'] is None


def test_session_square_off_closes_using_fresh_timestamped_quote_without_reverse(setup_worker):
    worker, provider, clock = setup_worker
    contract = option_contract()
    item = worker.portfolio.state["symbols"]["NIFTY"]
    item["position"] = dict(contract, id="test-entry", premium=100., entered_at=START.isoformat())
    item["pending"] = dict(side="PE", timestamp=START.isoformat())
    clock[0] = pd.Timestamp(f"{DAY} 15:15", tz="Asia/Kolkata")
    receiver = worker.quote_factory(contract["code"])
    assert receiver.accept(option_event(clock[0]))
    worker.option_streams[contract["code"]] = receiver
    worker.execute("NIFTY")
    assert worker.portfolio.state["symbols"]["NIFTY"]["position"] is None
    assert worker.portfolio.state["symbols"]["NIFTY"]["pending"] is None
    trade = worker.portfolio.state["trades"][0]
    assert trade["exit_reason"] == "SESSION_SQUARE_OFF"
    assert trade["exit_premium"] == 99
    assert trade["exit_quote"]["provider_time_verified"] is True
    provider.quotes.assert_not_called()


def test_after_session_stops_all_streams_and_preserves_unfilled_square_off(setup_worker):
    worker, provider, clock = setup_worker
    item = worker.portfolio.state["symbols"]["NIFTY"]
    item["position"] = dict(option_contract(), id="test-entry", premium=100., entered_at=START.isoformat())
    clock[0] = pd.Timestamp(f"{DAY} 15:31", tz="Asia/Kolkata")
    worker.last_history_minute = clock[0].normalize() + pd.Timedelta(hours=15, minutes=30)
    quote_receiver = worker.quote_factory("NFO_123")
    worker.option_streams["NFO_123"] = quote_receiver
    receivers = [*worker.ticks.values(), quote_receiver]
    worker.cycle()
    assert all(receiver.stopped.is_set() for receiver in receivers)
    assert worker.ticks == {} and worker.option_streams == {}
    item = worker.portfolio.state["symbols"]["NIFTY"]
    assert item["position"]["id"] == "test-entry"
    assert item["exit_reason"] == "SESSION_SQUARE_OFF"
    assert worker.portfolio.state["trades"] == []
    provider.quotes.assert_not_called()
    provider.history.assert_not_called()


def test_cycle_stops_obsolete_option_streams_but_retains_position_and_pending(setup_worker):
    worker, provider, clock = setup_worker
    worker.execute_all = Mock()
    item = worker.portfolio.state["symbols"]["NIFTY"]
    item["position"] = dict(option_contract(), id="test-entry", premium=100., entered_at=START.isoformat())
    worker.portfolio.state["symbols"]["BANKNIFTY"]["pending"] = dict(side="PE", timestamp=START.isoformat())
    worker.requested_options["BANKNIFTY"] = "NFO_999"
    for code in ["NFO_123", "NFO_999", "NFO_1000"]:
        worker.option_streams[code] = worker.quote_factory(code)
    obsolete = worker.option_streams["NFO_1000"]
    worker.cycle()
    assert set(worker.option_streams) == {"NFO_123", "NFO_999"}
    assert obsolete.stopped.is_set()
    assert not any(receiver.stopped.is_set() for receiver in worker.option_streams.values())
    provider.quotes.assert_not_called()
    provider.history.assert_not_called()


def test_banknifty_uses_only_completed_fifteen_minute_signals(tmp_path):
    cfg = Config(banknifty_timeframe_minutes=15, banknifty_daily_spot_loss=200,
                 chop_efficiency_min=0.15)
    clock = [START]
    provider = Mock()
    provider.quotes.side_effect = lambda codes: receipt_quote(clock[0])
    worker = SupertrendWorker(tmp_path, provider=provider, config=cfg, clock=lambda: clock[0])
    worker.portfolio = Portfolio(Journal(tmp_path / "paper.sqlite"), cfg)
    worker.commit_candles("BANKNIFTY", warm_history(), clock[0], source="REST_REPAIR")
    opening = START.normalize() + pd.Timedelta(hours=9, minutes=15)
    previous = warm_history()[:-5]
    today = [candle(opening + pd.Timedelta(minutes=i), 120., 121., 119., 120.) for i in range(16)]
    clock[0] = opening + pd.Timedelta(minutes=14)
    result = worker.commit_candles("BANKNIFTY", previous + today[:14], clock[0], source="STREAM")
    assert result.closed_at.iloc[-1].date() < clock[0].date()
    assert worker.portfolio.state["symbols"]["BANKNIFTY"]["pending"] is None
    clock[0] += pd.Timedelta(minutes=1)
    result = worker.commit_candles("BANKNIFTY", previous + today[:15], clock[0], source="STREAM")
    assert result.closed_at.iloc[-1] == clock[0]
    assert worker.portfolio.state["symbols"]["BANKNIFTY"]["pending"]["side"] == "CE"
    contract = dict(option_contract(), index="BANKNIFTY", symbol="BANKNIFTY-TEST-CE")
    worker.portfolio.select_entry_contract("BANKNIFTY", contract, clock[0])
    entry = worker.option_quote(contract, "BUY")
    worker.portfolio.open("BANKNIFTY", contract, entry, clock[0], spot=120.)
    clock[0] += pd.Timedelta(minutes=1)
    worker.commit_candles("BANKNIFTY", previous + today, clock[0], source="STREAM")
    item = worker.portfolio.state["symbols"]["BANKNIFTY"]
    assert item["last_input_bar"] == clock[0].isoformat()
    assert item["last_bar"] == (clock[0] - pd.Timedelta(minutes=1)).isoformat()
    assert item["data_error"] is None

    # Spot drops across the 15-minute bar. A price move within an unfinished
    # signal candle does not request a colour exit.
    today.extend(candle(opening + pd.Timedelta(minutes=i), 90., 91., 89., 90.) for i in range(16, 30))
    clock[0] = opening + pd.Timedelta(minutes=29)
    worker.commit_candles("BANKNIFTY", previous + today[:29], clock[0], source="STREAM")
    assert worker.portfolio.state["symbols"]["BANKNIFTY"]["exit_reason"] is None
    clock[0] += pd.Timedelta(minutes=1)
    worker.commit_candles("BANKNIFTY", previous + today, clock[0], source="STREAM")
    assert worker.portfolio.state["symbols"]["BANKNIFTY"]["exit_reason"] == "OPPOSITE_COLOUR"
    worker.fresh_spot = Mock(return_value=90.)
    worker.execute("BANKNIFTY", exits_only=True)
    assert worker.portfolio.state["symbols"]["BANKNIFTY"]["position"] is None
    assert worker.portfolio.state["trades"][0]["exit_reason"] == "OPPOSITE_COLOUR"
    assert worker.portfolio.state["trades"][0]["exit_premium"] == 99
