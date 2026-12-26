"""Event wake-ups reduce local delay without evaluating every price tick."""
from dataclasses import replace
import threading
from unittest.mock import Mock

import pandas as pd
import pytest

from backend.paper_ticks import PaperTicks
from backend.supertrend_paper import Config, Journal, Portfolio
from backend.supertrend_worker import SupertrendWorker


NOW = pd.Timestamp("2026-12-02 10:00:00", tz="Asia/Kolkata")


class ObservedEvent(threading.Event):
    """Expose entry into the worker wait without relying on arbitrary sleeps."""

    def __init__(self):
        super().__init__()
        self.waiting = threading.Event()

    def wait(self, timeout=None):
        self.waiting.set()
        return super().wait(timeout)


@pytest.fixture
def worker(tmp_path):
    provider = Mock()
    provider.history.side_effect = AssertionError("Unexpected history request")
    provider.quotes.side_effect = AssertionError("Unexpected depth request")
    provider.stream.side_effect = AssertionError("Tests cannot open a network stream")
    item = SupertrendWorker(tmp_path, provider=provider, clock=lambda: NOW,
                            config=Config(poll_seconds=10))
    try:
        yield item
    finally:
        item.stopped.set()
        if hasattr(item, "wakeup"):
            item.wakeup.set()
        if item.thread:
            item.thread.join(timeout=2)
            assert not item.thread.is_alive()
        if item.history_executor:
            item.history_executor.shutdown(wait=True, cancel_futures=True)


@pytest.mark.parametrize("reason", ["MINUTE_BOUNDARY", "STREAM_GAP", "CONNECTED"])
def test_important_feed_events_wake_and_coalesce(worker, reason):
    assert not worker.wakeup.is_set()
    worker.notify_feed(reason)
    worker.notify_feed(reason)
    assert worker.wakeup.is_set()
    worker.wakeup.clear()
    assert not worker.wakeup.is_set()


def test_ordinary_tick_notifications_do_not_schedule_full_worker_cycles(worker):
    for _ in range(100):
        worker.notify_feed("TICK")
    assert not worker.wakeup.is_set()


def test_gap_burst_is_debounced_without_delaying_a_minute_boundary(worker, monkeypatch):
    clock = [1.]
    monkeypatch.setattr("backend.supertrend_worker.time.monotonic", lambda: clock[0])
    worker.notify_feed("STREAM_GAP")
    assert worker.wakeup.is_set()
    worker.wakeup.clear()
    clock[0] = 1.1
    worker.notify_feed("STREAM_GAP")
    assert not worker.wakeup.is_set()
    worker.notify_feed("MINUTE_BOUNDARY")
    assert worker.wakeup.is_set()
    worker.wakeup.clear()
    clock[0] = 1.6
    worker.notify_feed("STREAM_GAP")
    assert worker.wakeup.is_set()


def test_closed_minute_wakes_worker_before_periodic_timeout(worker):
    worker.wakeup = ObservedEvent()
    first, second = threading.Event(), threading.Event()

    def cycle():
        if not first.is_set():
            first.set()
        else:
            second.set()
            worker.stopped.set()
            worker.wakeup.set()

    worker.cycle = cycle
    worker.start()
    assert first.wait(1)
    assert worker.wakeup.waiting.wait(1)
    worker.notify_feed("MINUTE_BOUNDARY")
    assert second.wait(1), "A closed minute remained behind the ten-second fallback wait"
    worker.thread.join(timeout=1)
    assert not worker.thread.is_alive()
    worker.provider.stream.assert_not_called()
    worker.provider.quotes.assert_not_called()


def test_update_arriving_during_cycle_is_not_cleared_before_wait(worker):
    second = threading.Event()
    calls = []

    def cycle():
        calls.append(1)
        if len(calls) == 1:
            # This is the race that clearing the event AFTER cycle() would lose.
            worker.notify_feed("MINUTE_BOUNDARY")
        else:
            second.set()
            worker.stopped.set()
            worker.wakeup.set()

    worker.cycle = cycle
    worker.start()
    assert second.wait(1), "A notification arriving during cycle() was lost"
    worker.thread.join(timeout=1)
    assert len(calls) == 2 and not worker.thread.is_alive()


def test_timer_fallback_still_checks_session_and_freshness_without_ticks(worker):
    worker.config = replace(worker.config, poll_seconds=.05)
    second = threading.Event()
    calls = []

    def cycle():
        calls.append(1)
        if len(calls) == 2:
            second.set()
            worker.stopped.set()
            worker.wakeup.set()

    worker.cycle = cycle
    worker.start()
    assert second.wait(1)
    worker.thread.join(timeout=1)
    assert len(calls) == 2 and not worker.thread.is_alive()


def test_stop_interrupts_event_wait_promptly(worker):
    worker.wakeup = ObservedEvent()
    worker.cycle = Mock()
    worker.start()
    assert worker.wakeup.waiting.wait(1)
    stopped = threading.Event()

    def stop():
        worker.stop()
        stopped.set()

    stopper = threading.Thread(target=stop, daemon=True)
    stopper.start()
    try:
        assert stopped.wait(1), "stop() waited for the long fallback timeout"
        assert not worker.thread.is_alive()
    finally:
        worker.wakeup.set()
        stopper.join(timeout=1)


def test_stop_between_loop_condition_and_event_clear_cannot_enter_long_wait(worker):
    class StopOnClear(ObservedEvent):
        def clear(self):
            # Model stop() winning the race just after the while condition was
            # checked. Its event set must not be lost to this subsequent clear.
            worker.stopped.set()
            self.set()
            super().clear()

    worker.wakeup = StopOnClear()
    worker.cycle = Mock()
    worker.start()
    worker.thread.join(timeout=1)
    assert not worker.thread.is_alive(), "A cleared stop notification entered the fallback wait"
    assert not worker.wakeup.waiting.is_set()


def test_receiver_notifies_boundary_after_releasing_lock_and_ignores_intrabar_ticks():
    clock = [NOW - pd.Timedelta(milliseconds=500)]
    reasons, lock_results = [], []
    reader = None

    def changed(reason):
        acquired = reader.lock.acquire(blocking=False)
        lock_results.append(acquired)
        if acquired:
            reader.lock.release()
        reasons.append(reason)

    reader = PaperTicks("NIDX_1", autostart=False, clock=lambda: clock[0], on_update=changed)

    def event(at, price):
        return dict(received_at=at.isoformat(), raw=dict(
            mode="ltp", instrument="NIDX:1", timestamp=int(at.timestamp()*1000),
            data={"ltp": price}))

    assert reader.accept(event(clock[0], 100.))
    assert "CONNECTED" in reasons
    reasons.clear()
    clock[0] += pd.Timedelta(milliseconds=100)
    assert reader.accept(event(clock[0], 101.))
    assert not reader.accept(event(clock[0], 101.))
    assert reasons == []
    clock[0] = NOW + pd.Timedelta(milliseconds=100)
    assert reader.accept(event(clock[0], 102.))
    assert reasons == ["MINUTE_BOUNDARY"]
    assert all(lock_results), "Callback ran while the tick receiver lock was held"


def test_history_completion_wakes_worker_without_mutating_state_on_fetch_thread(worker):
    worker.portfolio = Portfolio(Journal(worker.root / "paper.sqlite"), worker.config)
    fetched, release = threading.Event(), threading.Event()
    applied_on = []

    def history(*args):
        fetched.set()
        if not release.wait(2):
            raise AssertionError("Test failed to release fake history")
        return {"data": {}}

    worker.provider.history.side_effect = history
    worker.apply_history = Mock(side_effect=lambda *args: applied_on.append(threading.get_ident()))
    try:
        worker.request_history(NOW, names=["NIFTY"])
        assert fetched.wait(1)
        assert not worker.wakeup.is_set()
        release.set()
        assert worker.wakeup.wait(1), "Finished history did not notify the decision thread"
        worker.apply_history.assert_not_called()
        worker.poll_history()
        assert applied_on == [threading.get_ident()]
        assert worker.history_job is None
    finally:
        release.set()
