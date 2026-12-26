"""Background candle recovery must never own execution or replay saved entries."""
from copy import deepcopy
import threading
from unittest.mock import Mock

import pandas as pd
import pytest

from backend.paper_ticks import PaperTicks
from backend.supertrend_paper import Config, INDEX_CODES, Journal, Portfolio
from backend.supertrend_worker import SupertrendWorker


START = pd.Timestamp("2026-11-27 09:20", tz="Asia/Kolkata")


def candle(at, close=100.):
    return dict(ts=int(at.timestamp()), o=100., h=max(101., close),
                l=99., c=close, v=0)


def opening_candles():
    return [candle(at) for at in pd.date_range(START.normalize() + pd.Timedelta(hours=9, minutes=15),
                                               periods=5, freq="min")]


def response(rows):
    return {"data": {INDEX_CODES["NIFTY"]: {"candles": deepcopy(rows)}}}


@pytest.fixture
def background_worker(tmp_path):
    clock = [START]
    provider = Mock()
    provider.history.side_effect = AssertionError("Unexpected history request")
    provider.quotes.side_effect = AssertionError("Unexpected depth request")
    provider.stream.side_effect = AssertionError("Tests cannot open a network stream")
    config = Config(atr_length=3)

    def tick_factory(code):
        return PaperTicks(code, provider=provider, clock=lambda: clock[0], autostart=False)

    worker = SupertrendWorker(tmp_path, provider=provider, config=config, clock=lambda: clock[0],
                              tick_factory=tick_factory, option_tick_factory=tick_factory,
                              background_history=True)
    worker.portfolio = Portfolio(Journal(tmp_path / "paper.sqlite"), config)
    releases = []

    def blocked_history(payload):
        entered, release = threading.Event(), threading.Event()
        releases.append(release)

        def fetch(*args):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Test did not release the history request")
            return deepcopy(payload)

        provider.history.side_effect = fetch
        return entered, release

    try:
        yield worker, provider, clock, blocked_history
    finally:
        for release in releases:
            release.set()
        if worker.history_executor is not None:
            worker.history_executor.shutdown(wait=True, cancel_futures=True)


def test_blocked_history_does_not_delay_an_owed_market_exit(background_worker):
    worker, provider, clock, blocked_history = background_worker
    entered, release = blocked_history(response(opening_candles()))
    position = dict(id="NIFTY:test", index="NIFTY", code="NFO_123", symbol="NIFTY-CE",
                    side="CE", option_type="CE", quantity=195, premium=100.,
                    entered_at=(START-pd.Timedelta(minutes=1)).isoformat())
    worker.portfolio.apply(lambda state: state["symbols"]["NIFTY"].update(
        position=position, exit_reason="OPPOSITE_COLOUR"), clock[0])
    provider.quotes.side_effect = lambda codes: {
        "received_at": clock[0].isoformat(),
        "data": {"NFO_123": {"market_depth": {"depth": [
            {"buy": {"price": "99", "quantity": "195"},
             "sell": {"price": "100", "quantity": "195"}}]}}},
        "request_timing": {"http_seconds": .01},
    }
    worker.request_history(clock[0], names=["NIFTY"])
    assert entered.wait(1)
    worker.execute_all()
    assert not release.is_set() and not worker.history_job[0].done()
    assert worker.portfolio.state["symbols"]["NIFTY"]["position"] is None
    trade = worker.portfolio.state["trades"][0]
    assert trade["exit_quote"]["order_type"] == "MARKET"
    assert trade["exit_premium"] == 99.
    provider.quotes.assert_called_once_with(["NFO_123"])


def test_opening_history_refetches_cached_prior_close(background_worker):
    worker, _, clock, _ = background_worker
    yesterday = clock[0].normalize() - pd.Timedelta(days=1)
    close = yesterday + pd.Timedelta(hours=15, minutes=15)
    prior = [candle(at) for at in pd.date_range(
        yesterday + pd.Timedelta(hours=9, minutes=15), periods=375, freq="min")]
    worker.candles["NIFTY"] = prior + opening_candles()
    request = worker.history_request(clock[0], ["NIFTY"])
    assert request["start_ms"] == int(close.timestamp() * 1000)
    refreshed = prior[-15:]
    revised = candle(close + pd.Timedelta(minutes=6), close=110.)
    refreshed[6] = revised

    worker.apply_history(response(refreshed[1:] + opening_candles()), clock[0], ["NIFTY"])
    assert "NIFTY" not in worker.rest_initialized
    assert worker.portfolio.state["symbols"]["NIFTY"]["data_error"] == "WAITING_PRIOR_CLOSE_REFRESH"

    worker.apply_history(response(refreshed + opening_candles()), clock[0], ["NIFTY"])
    assert "NIFTY" in worker.rest_initialized
    assert revised in worker.candles["NIFTY"]


def test_only_one_history_job_can_be_in_flight_or_waiting_for_commit(background_worker):
    worker, provider, clock, blocked_history = background_worker
    entered, release = blocked_history(response(opening_candles()))
    worker.apply_history = Mock()
    worker.request_history(clock[0], names=["NIFTY"])
    assert entered.wait(1)
    job = worker.history_job
    worker.request_history(clock[0], names=["BANKNIFTY"])
    assert worker.history_job is job
    provider.history.assert_called_once()
    release.set()
    job[0].result(timeout=1)
    # A completed response still belongs to the owner until it is polled.
    worker.request_history(clock[0], names=["BANKNIFTY"])
    assert worker.history_job is job
    provider.history.assert_called_once()
    worker.poll_history()
    assert worker.history_job is None
    worker.apply_history.assert_called_once()


def test_future_completion_cannot_mutate_portfolio_until_owner_polls(background_worker):
    worker, _, clock, blocked_history = background_worker
    owner = threading.get_ident()
    entered, release = blocked_history(response(opening_candles()))
    before = deepcopy(worker.portfolio.state)
    applied_threads = []
    actual_apply = worker.apply_history

    def apply_on_owner(*args):
        applied_threads.append(threading.get_ident())
        actual_apply(*args)

    worker.apply_history = Mock(side_effect=apply_on_owner)
    worker.request_history(clock[0], names=["NIFTY"])
    assert entered.wait(1)
    worker.poll_history()
    assert worker.portfolio.state == before
    worker.apply_history.assert_not_called()
    release.set()
    worker.history_job[0].result(timeout=1)
    assert worker.portfolio.state == before
    worker.apply_history.assert_not_called()
    worker.poll_history()
    assert applied_threads == [owner]
    assert worker.portfolio.state["symbols"]["NIFTY"]["last_bar"] == clock[0].isoformat()


def test_delayed_history_merges_with_newer_stream_bar_without_rolling_signal_back(background_worker):
    worker, _, clock, blocked_history = background_worker
    old_rows = opening_candles()
    worker.commit_candles("NIFTY", old_rows, clock[0], source="REST_REPAIR")
    entered, release = blocked_history(response(old_rows))
    worker.request_history(clock[0], names=["NIFTY"])
    assert entered.wait(1)
    clock[0] += pd.Timedelta(minutes=1)
    current_rows = old_rows + [candle(START, close=120.)]
    worker.commit_candles("NIFTY", current_rows, clock[0], source="STREAM")
    latest = deepcopy(worker.portfolio.state["symbols"]["NIFTY"])
    assert latest["colour"] == "GREEN" and latest["pending"]["side"] == "CE"
    release.set()
    worker.history_job[0].result(timeout=1)
    worker.poll_history()
    saved = worker.portfolio.state["symbols"]["NIFTY"]
    assert worker.candles["NIFTY"] == current_rows
    assert saved["last_bar"] == latest["last_bar"]
    assert saved["colour"] == latest["colour"] and saved["line"] == latest["line"]
    assert saved["last_signal"] == latest["last_signal"]
    assert saved["pending"] == latest["pending"] and saved["data_error"] is None
    assert worker.last_history_minute == clock[0]


def test_restored_pending_market_entry_cannot_fill_before_async_recovery(background_worker):
    worker, provider, clock, blocked_history = background_worker
    rows = opening_candles()
    worker.commit_candles("NIFTY", rows, clock[0], source="REST_REPAIR")
    clock[0] += pd.Timedelta(minutes=1)
    rows += [candle(START, close=120.)]
    worker.commit_candles("NIFTY", rows, clock[0], source="STREAM")
    contract = dict(index="NIFTY", option_type="CE", code="NFO_123", symbol="NIFTY-CE",
                    quantity=195, lot_size=65, lots=3, expiry="2026-12-01", strike=25000.)
    worker.portfolio.select_entry_contract("NIFTY", contract, clock[0])
    worker.portfolio = Portfolio(worker.portfolio.journal, worker.config)
    assert worker.portfolio.state["symbols"]["NIFTY"]["pending"]["order_type"] == "MARKET"
    worker.instruments = Mock(side_effect=AssertionError("No metadata before signal recovery"))
    entered, release = blocked_history(response(rows))
    worker.request_history(clock[0], names=["NIFTY"])
    assert entered.wait(1)
    worker.execute_all()
    item = worker.portfolio.state["symbols"]["NIFTY"]
    assert item["position"] is None and item["pending"]["order_type"] == "MARKET"
    assert item["error"] == "WAITING_SIGNAL_RECOVERY"
    provider.quotes.assert_not_called()
    worker.instruments.assert_not_called()
    assert worker.option_ticks == {}
    release.set()
    worker.history_job[0].result(timeout=1)
    worker.poll_history()
    assert worker.portfolio.state["symbols"]["NIFTY"]["pending"] is None
    assert worker.portfolio.state["symbols"]["NIFTY"]["position"] is None
    assert "NIFTY" in worker.portfolio.armed
    provider.quotes.assert_not_called()
