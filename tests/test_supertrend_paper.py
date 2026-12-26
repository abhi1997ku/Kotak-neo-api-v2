"""Paper execution lifecycle, recovery and persistence; no external calls."""
from copy import deepcopy
import json
from unittest.mock import Mock

import pandas as pd
import pytest

from backend.supertrend_paper import Config, Journal, Portfolio, dashboard
from backend.supertrend_options import PaperFillError
from backend.supertrend_worker import SupertrendWorker, WorkerLock, merge_candles, validate_continuity

START = pd.Timestamp("2026-11-27 09:20", tz="Asia/Kolkata")


def rows(directions=(1, -1, 1), start=START):
    closes = pd.date_range(start, periods=len(directions), freq="min")
    return pd.DataFrame({"direction": directions, "line": [100.] * len(directions),
                         "color": ["GREEN" if d == -1 else "RED" for d in directions],
                         "signal": [None] + [None if d == directions[i-1] else "BUY" if d == -1 else "SELL"
                                              for i, d in enumerate(directions[1:], 1)],
                         "closed_at": closes}, index=closes - pd.Timedelta(minutes=1))


def contract(name="NIFTY", side="CE"):
    return dict(code=f"NFO_{'123' if side == 'CE' else '456'}", index=name, symbol=f"{name}-{side}",
                option_type=side, quantity=195, lot_size=65, lots=3, expiry="2026-12-01", strike=25000)


def fill(option=None, price=100., at=START + pd.Timedelta(minutes=1), side="BUY"):
    option = option or contract()
    return dict(code=option["code"], quantity=option["quantity"], price=price, side=side,
                received_at=at.isoformat(), timestamp_verified=False, levels=[dict(price=price, quantity=195)],
                order_type="MARKET", limit_price=None)


def option_tick(option=None, price=110., at=START + pd.Timedelta(minutes=1)):
    option = option or contract()
    return dict(code=option["code"], price=price, provider_at=at.isoformat(), received_at=at.isoformat(),
                provider_time_verified=True, exchange_time_verified=False)


def plan(portfolio, option=None, at=START + pd.Timedelta(minutes=1), price=None):
    option = option or contract()
    portfolio.select_entry_contract(option["index"], option, at)


def option_tick_factory(clock, price=110.):
    def factory(code):
        stream = Mock()
        def snapshot():
            tick = option_tick({"code": code}, price, clock())
            return tick, True
        stream.latest_tick.side_effect = snapshot
        stream.drain_snapshot.side_effect = lambda: ([], *snapshot(), {"connected": True})
        return stream
    return factory


@pytest.fixture
def portfolio(tmp_path):
    return Portfolio(Journal(tmp_path / "paper.sqlite"))


def enter(portfolio, name="NIFTY"):
    bars = rows()
    portfolio.observe(name, bars.iloc[:1], START)
    portfolio.observe(name, bars.iloc[:2], START + pd.Timedelta(minutes=1))
    plan(portfolio, contract(name))
    portfolio.open(name, contract(name), fill(contract(name)), START + pd.Timedelta(minutes=1))
    return bars


def test_initial_colour_and_repeated_bars_do_not_create_entries(portfolio):
    bars = rows()
    portfolio.observe("NIFTY", bars.iloc[:2], START + pd.Timedelta(minutes=1))
    assert portfolio.state["symbols"]["NIFTY"]["pending"] is None
    portfolio.observe("NIFTY", bars, START + pd.Timedelta(minutes=2))
    assert portfolio.state["symbols"]["NIFTY"]["pending"]["side"] == "PE"
    plan(portfolio, contract(side="PE"), START + pd.Timedelta(minutes=2))
    portfolio.open("NIFTY", contract(side="PE"), fill(contract(side="PE"), at=START + pd.Timedelta(minutes=2)), START + pd.Timedelta(minutes=2))
    portfolio.observe("NIFTY", bars, START + pd.Timedelta(minutes=2, seconds=2))
    assert portfolio.state["symbols"]["NIFTY"]["pending"] is None
    with pytest.raises(ValueError):
        portfolio.open("NIFTY", contract(side="PE"), fill(contract(side="PE")), START + pd.Timedelta(minutes=2))


def test_opposite_colour_requires_exit_before_reverse_and_persists(portfolio):
    bars = enter(portfolio)
    now = START + pd.Timedelta(minutes=2)
    portfolio.observe("NIFTY", bars, now)
    item = portfolio.state["symbols"]["NIFTY"]
    assert item["exit_reason"] == "OPPOSITE_COLOUR" and item["pending"]["side"] == "PE"
    with pytest.raises(ValueError):
        portfolio.open("NIFTY", contract(side="PE"), fill(contract(side="PE")), now)
    portfolio.mark_or_close("NIFTY", fill(price=110, at=now, side="SELL"), now)
    plan(portfolio, contract(side="PE"), now)
    portfolio.open("NIFTY", contract(side="PE"), fill(contract(side="PE"), at=now), now)
    result = dashboard(portfolio.journal.path)
    assert result["summary"] == dict(closed=1, wins=1, losses=0, gross_pnl=1950)
    assert result["symbols"]["NIFTY"]["position"]["side"] == "PE"
    assert "entry_quote" not in result["trades"][0]
    restored = Portfolio(portfolio.journal)
    assert restored.state["symbols"]["NIFTY"]["position"]["side"] == "PE"
    portfolio.heartbeat(now, "RUNNING")
    assert dashboard(portfolio.journal.path)["summary"]["closed"] == 1


def test_each_index_is_independent(portfolio):
    enter(portfolio, "NIFTY")
    enter(portfolio, "BANKNIFTY")
    portfolio.observe("NIFTY", rows(), START + pd.Timedelta(minutes=2))
    assert portfolio.state["symbols"]["BANKNIFTY"]["exit_reason"] is None
    assert all(item["position"] for item in portfolio.state["symbols"].values())


def test_outage_flip_back_exits_existing_but_never_replays_new_entry(portfolio):
    enter(portfolio)
    # The line went red then green while offline. The missed exit remains owed.
    bars = rows((1, -1, 1, -1))
    restored = Portfolio(portfolio.journal)
    restored.observe("NIFTY", bars, START + pd.Timedelta(minutes=3))
    item = restored.state["symbols"]["NIFTY"]
    assert item["exit_reason"] == "RECOVERED_OPPOSITE_COLOUR"
    assert item["pending"] is None


def test_pending_signal_survives_depth_delay_but_opposite_replaces_it(portfolio):
    bars = rows()
    portfolio.observe("NIFTY", bars.iloc[:1], START)
    portfolio.observe("NIFTY", bars.iloc[:2], START + pd.Timedelta(minutes=1))
    portfolio.block("NIFTY", "INSUFFICIENT_OPTION_DEPTH", START + pd.Timedelta(minutes=1, seconds=10))
    assert portfolio.state["symbols"]["NIFTY"]["pending"]["side"] == "CE"
    portfolio.observe("NIFTY", bars, START + pd.Timedelta(minutes=2))
    assert portfolio.state["symbols"]["NIFTY"]["pending"]["side"] == "PE"
    restarted = Portfolio(portfolio.journal)
    restarted.observe("NIFTY", bars, START + pd.Timedelta(minutes=2, seconds=5))
    assert restarted.state["symbols"]["NIFTY"]["pending"] is None
    assert restarted.state["symbols"]["NIFTY"]["error"] is None


def test_session_square_off_cancels_pending_and_never_fabricates_exit(portfolio):
    enter(portfolio)
    now = START.normalize() + pd.Timedelta(hours=15, minutes=15)
    portfolio.enforce_session(now)
    item = portfolio.state["symbols"]["NIFTY"]
    assert item["position"] and item["exit_reason"] == "SESSION_SQUARE_OFF"
    assert item["pending"] is None and portfolio.state["trades"] == []
    portfolio.block("NIFTY", "INVALID_OPTION_DEPTH", now)
    assert portfolio.state["symbols"]["NIFTY"]["position"]
    portfolio.mark_or_close("NIFTY", fill(price=90, at=now, side="SELL"), now)
    assert portfolio.state["trades"][0]["gross_pnl"] == -1950


def test_failed_storage_has_no_phantom_position(portfolio, monkeypatch):
    bars = rows()
    portfolio.observe("NIFTY", bars.iloc[:1], START)
    portfolio.observe("NIFTY", bars.iloc[:2], START + pd.Timedelta(minutes=1))
    plan(portfolio)
    before = deepcopy(portfolio.state)
    monkeypatch.setattr(portfolio.journal, "save", Mock(side_effect=OSError("disk unavailable")))
    with pytest.raises(OSError):
        portfolio.open("NIFTY", contract(), fill(), START + pd.Timedelta(minutes=1))
    assert portfolio.state == before


def test_worker_never_reverses_when_exit_depth_is_missing(portfolio, tmp_path):
    enter(portfolio)
    portfolio.observe("NIFTY", rows(), START + pd.Timedelta(minutes=2))
    provider = Mock()
    from backend.supertrend_options import PaperFillError
    stream = Mock()
    stream.snapshot.side_effect = PaperFillError("INVALID_OPTION_DEPTH")
    worker = SupertrendWorker(tmp_path, provider=provider, quote_factory=lambda code: stream,
                              option_tick_factory=option_tick_factory(lambda: START + pd.Timedelta(minutes=2)),
                              config=Config(quote_time_policy="provider_event_required"),
                              clock=lambda: START + pd.Timedelta(minutes=2))
    worker.portfolio = portfolio
    worker.instruments = Mock(side_effect=AssertionError("Must not select opposite contract before exit"))
    worker.execute("NIFTY")
    assert portfolio.state["symbols"]["NIFTY"]["position"]["side"] == "CE"
    assert portfolio.state["symbols"]["NIFTY"]["error"] == "INVALID_OPTION_DEPTH"
    worker.instruments.assert_not_called()


def test_single_worker_lock_releases_cleanly(tmp_path):
    first, second = WorkerLock(tmp_path / "worker.lock"), WorkerLock(tmp_path / "worker.lock")
    assert first.acquire()
    assert not second.acquire()
    first.release()
    assert second.acquire()
    second.release()


def test_history_duplicates_partial_bars_and_gaps():
    opening = START.normalize() + pd.Timedelta(hours=9, minutes=15)
    candle = dict(ts=int(opening.timestamp()), o=100, h=101, l=99, c=100, v=1)
    assert merge_candles([candle], [candle], opening + pd.Timedelta(minutes=1)) == [candle]
    assert merge_candles([], [candle], opening) == []
    changes = []
    corrected = merge_candles([candle], [dict(candle, c=101)], opening + pd.Timedelta(minutes=1), revisions=changes)
    assert corrected[0]["c"] == 101 and changes[0]["before"]["c"] == 100
    index = pd.DatetimeIndex([opening, opening + pd.Timedelta(minutes=2)])
    with pytest.raises(ValueError, match="INTRADAY_CANDLE_GAP"):
        validate_continuity(pd.DataFrame(dict(Close=[100, 101]), index=index))


def test_data_outage_blocks_entries_and_rearms_without_replaying(portfolio, tmp_path):
    bars = rows()
    portfolio.observe("NIFTY", bars.iloc[:1], START)
    portfolio.observe("NIFTY", bars.iloc[:2], START + pd.Timedelta(minutes=1))
    worker = SupertrendWorker(tmp_path, provider=Mock(), clock=lambda: START + pd.Timedelta(minutes=1))
    worker.portfolio = portfolio
    worker.provider.history.side_effect = ValueError("provider failure")
    worker.refresh_history(START + pd.Timedelta(minutes=1))
    assert portfolio.state["symbols"]["NIFTY"]["pending"] is None
    assert "NIFTY" not in portfolio.armed


def test_reading_status_does_not_create_database(tmp_path):
    result = dashboard(tmp_path / "absent.sqlite")
    assert not result["running"] and not result["orders_enabled"]
    assert list(tmp_path.iterdir()) == []


def test_worker_executes_ce_to_pe_with_real_depth_shape_and_master_units(portfolio, tmp_path):
    clock = [START + pd.Timedelta(minutes=1)]
    provider = Mock()
    used_codes = []
    def quote(code):
        used_codes.append(code)
        data = {"market_depth": {code: {"depth": [
            {"buy": {"price": "99", "quantity": "300"}, "sell": {"price": "100", "quantity": "300"}}
        ]}}}
        raw = dict(mode="quote", instrument=code.replace("_", ":"), timestamp=int(clock[0].timestamp()*1000), data=data)
        return {"received_at": clock[0].isoformat(), "data": {code: data}, "stream_event": raw}
    def quote_factory(code):
        stream = Mock()
        stream.snapshot.side_effect = lambda now: quote(code)
        return stream
    worker = SupertrendWorker(tmp_path, provider=provider, clock=lambda: clock[0], quote_factory=quote_factory,
                              option_tick_factory=option_tick_factory(lambda: clock[0]),
                              config=Config(quote_time_policy="provider_event_required"))
    worker.portfolio = portfolio
    worker.master_day = START.date()
    worker.master = [{"EXCH": "NSE", "INSTRUMENT_NAME": "OPTIDX", "UNDERLYING_SCRIP_NAME": "NIFTY",
                      "OPTION_TYPE": side, "EXPIRY_DATE": "12/01/2026 14:00", "STRIKE_PRICE": "25000",
                      "SECURITY_ID": code, "TRADING_SYMBOL": f"NIFTY-25000-{side}", "LOT_UNITS": "65"}
                     for side, code in (("CE", "123"), ("PE", "456"))]
    receiver = Mock()
    receiver.latest_tick.side_effect = lambda: ({"price": 25001, "provider_at": clock[0].isoformat(), "received_at": clock[0].isoformat()}, True)
    worker.ticks["NIFTY"] = receiver
    bars = rows()
    portfolio.observe("NIFTY", bars.iloc[:1], START)
    portfolio.observe("NIFTY", bars.iloc[:2], clock[0])
    worker.execute("NIFTY")
    position = portfolio.state["symbols"]["NIFTY"]["position"]
    assert position["side"] == "CE" and position["quantity"] == 195 and position["premium"] == 100
    clock[0] += pd.Timedelta(minutes=1)
    portfolio.observe("NIFTY", bars, clock[0])
    worker.execute("NIFTY")
    assert portfolio.state["symbols"]["NIFTY"]["position"]["side"] == "PE"
    assert dashboard(portfolio.journal.path)["summary"]["gross_pnl"] == -195
    assert used_codes == ["NFO_123", "NFO_123", "NFO_456"]
    provider.quotes.assert_not_called()


def test_new_bar_during_quote_request_prevents_stale_entry(portfolio, tmp_path):
    now = START + pd.Timedelta(minutes=1)
    clock = [now + pd.Timedelta(seconds=59)]
    portfolio.observe("NIFTY", rows().iloc[:1], START)
    portfolio.observe("NIFTY", rows().iloc[:2], now)
    worker = SupertrendWorker(tmp_path, clock=lambda: clock[0],
                              option_tick_factory=option_tick_factory(lambda: clock[0]))
    worker.portfolio = portfolio
    worker.instruments = Mock(return_value=[])
    worker.fresh_spot = Mock(return_value=25000)
    # Network delay crosses a minute boundary after the initial signal and LTP checks.
    def delayed_quote(*args, **kwargs):
        clock[0] = now + pd.Timedelta(minutes=1)
        return fill(at=clock[0])
    from unittest.mock import patch
    with patch('backend.supertrend_worker.resolve_option', return_value=contract()):
        worker.option_quote = Mock(side_effect=delayed_quote)
        worker.execute("NIFTY")
    assert portfolio.state["symbols"]["NIFTY"]["position"] is None
    assert portfolio.state["symbols"]["NIFTY"]["error"] == "WAITING_COMPLETED_MINUTE"


def test_revision_advances_cache_and_does_not_repeat_audit():
    opening = START.normalize() + pd.Timedelta(hours=9, minutes=15)
    first = dict(ts=int(opening.timestamp()), o=100., h=101., l=99., c=100., v=0)
    second = dict(first, ts=first["ts"]+60, c=100.5)
    revised = dict(first, h=101.05, v=100)
    changes = []
    result = merge_candles([first], [revised, second], opening + pd.Timedelta(minutes=2), revisions=changes)
    assert len(result) == 2 and len(changes) == 1
    assert result[0]["h"] == 101.05 and first["h"] == 101
    changes.clear()
    assert merge_candles(result, [revised, second], opening + pd.Timedelta(minutes=2), revisions=changes) == result
    assert changes == []
    with pytest.raises(ValueError, match="INVALID_CANDLE_DATA"):
        merge_candles([first], [dict(first, h=90)], opening + pd.Timedelta(minutes=1))
    with pytest.raises(ValueError, match="DUPLICATE_PROVIDER_CANDLE"):
        merge_candles([first], [first, revised], opening + pd.Timedelta(minutes=1))


def test_unchanged_consumed_colour_allows_next_live_signal(portfolio):
    bars = rows()
    portfolio.observe("NIFTY", bars.iloc[:1], START)
    revised = bars.copy()
    revised.iloc[0, revised.columns.get_loc("line")] = 100.05
    portfolio.observe("NIFTY", revised.iloc[:2], START + pd.Timedelta(minutes=1), history_revised=True)
    assert portfolio.state["symbols"]["NIFTY"]["pending"]["side"] == "CE"


def test_revised_consumed_colour_never_backfills_an_entry(portfolio):
    bars = rows()
    portfolio.observe("NIFTY", bars.iloc[:1], START)
    revised = rows((-1, -1))
    portfolio.observe("NIFTY", revised, START + pd.Timedelta(minutes=1), history_revised=True)
    assert portfolio.state["symbols"]["NIFTY"]["pending"] is None
    assert any(e["reason"] == "REVISED_COLOUR_NO_RETROACTIVE_ENTRY" for e in portfolio.state["events"])


def test_quote_mark_cannot_hide_candle_failure_or_duplicate_it(portfolio):
    enter(portfolio)
    now = START + pd.Timedelta(minutes=2)
    portfolio.block("NIFTY", "INVALID_CANDLE_DATA", now, data_issue=True, cancel_entry=True)
    count = len(portfolio.state["events"])
    portfolio.mark_or_close("NIFTY", fill(price=105, at=now, side="SELL"), now)
    item = portfolio.state["symbols"]["NIFTY"]
    assert item["position"]["mark"] == 105
    assert item["data_error"] == "INVALID_CANDLE_DATA" and item["status"] == "INVALID_CANDLE_DATA"
    assert item["position"]["management_gap_since"] == now.isoformat()
    portfolio.block("NIFTY", "INVALID_CANDLE_DATA", now, data_issue=True)
    assert len(portfolio.state["events"]) == count


def test_recovery_preserves_entry_evidence_and_waits_for_valid_exit_quote(portfolio, tmp_path):
    enter(portfolio)
    original = deepcopy(portfolio.state["symbols"]["NIFTY"]["position"])
    now = START.normalize() + pd.Timedelta(hours=18)
    worker = SupertrendWorker(tmp_path, provider=Mock(), clock=lambda: now)
    worker.portfolio = Portfolio(portfolio.journal)
    worker.request_history = Mock(side_effect=lambda at: worker.portfolio.observe("NIFTY", rows(), at))
    worker.cycle()
    item = worker.portfolio.state["symbols"]["NIFTY"]
    assert item["exit_reason"] and item["pending"] is None
    assert item["position"]["entry_quote"] == original["entry_quote"]
    assert item["position"]["id"] == original["id"] and item["position"]["premium"] == original["premium"]
    worker.provider.quotes.assert_not_called()
    assert worker.portfolio.state["trades"] == []


def test_revision_audit_persists_old_and_new_without_duplicate_rows(portfolio):
    import sqlite3
    revisions = [dict(timestamp=START.isoformat(), before={"h": 100}, after={"h": 100.05})]
    portfolio.record_revisions("NIFTY", revisions, START)
    portfolio.record_revisions("NIFTY", revisions, START + pd.Timedelta(seconds=5))
    with sqlite3.connect(portfolio.journal.path) as db:
        saved = [json.loads(r[0]) for r in db.execute('SELECT payload FROM events')]
    assert len(saved) == 1 and saved[0]["revision"] == revisions[0]


@pytest.mark.parametrize("name", ["NIFTY", "BANKNIFTY"])
def test_market_plan_pins_contract_without_price_offset(portfolio, name):
    now = START + pd.Timedelta(minutes=1)
    portfolio.observe(name, rows().iloc[:1], START)
    portfolio.observe(name, rows().iloc[:2], now)
    selected = contract(name)
    plan(portfolio, selected, now)
    original = deepcopy(portfolio.state["symbols"][name]["pending"])
    portfolio.select_entry_contract(name, selected, now + pd.Timedelta(seconds=1))
    assert portfolio.state["symbols"][name]["pending"] == original
    assert original["order_type"] == "MARKET"
    assert not {"limit_price", "reference_ltp", "limit_offset"} & original.keys()
    with pytest.raises(ValueError, match="immutable"):
        portfolio.select_entry_contract(name, dict(selected, strike=25050, code="NFO_789"), now)
    restored = Portfolio(portfolio.journal)
    assert restored.state["symbols"][name]["pending"] == original


@pytest.mark.parametrize("name,price", [("NIFTY", 145.), ("BANKNIFTY", 275.)])
def test_market_entry_accepts_current_ask_without_a_discount_gate(portfolio, name, price):
    now = START + pd.Timedelta(minutes=1)
    portfolio.observe(name, rows().iloc[:1], START)
    portfolio.observe(name, rows().iloc[:2], now)
    selected = contract(name)
    plan(portfolio, selected, now)
    portfolio.open(name, selected, fill(selected, price=price, at=now), now)
    position = portfolio.state["symbols"][name]["position"]
    assert position["premium"] == price and position["entry_order_type"] == "MARKET"
    assert "entry_limit_price" not in position


@pytest.mark.parametrize("mutation", [
    {"order_type": "LIMIT", "limit_price": 100.},
    {"limit_price": 100.},
    {"received_at": (START + pd.Timedelta(seconds=59)).isoformat()},
    {"quantity": 194},
])
def test_entry_rejects_nonmarket_partial_or_preplan_fill(portfolio, mutation):
    now = START + pd.Timedelta(minutes=1)
    portfolio.observe("NIFTY", rows().iloc[:1], START)
    portfolio.observe("NIFTY", rows().iloc[:2], now)
    plan(portfolio)
    before = deepcopy(portfolio.state)
    with pytest.raises(ValueError):
        portfolio.open("NIFTY", contract(), dict(fill(), **mutation), now)
    assert portfolio.state == before


def test_entry_plan_survives_in_position_and_closed_trade_evidence(portfolio):
    enter(portfolio)
    original = deepcopy(portfolio.state["symbols"]["NIFTY"]["position"])
    assert original["entry_order_type"] == "MARKET"
    assert "entry_limit_price" not in original
    now = START + pd.Timedelta(minutes=2)
    portfolio.observe("NIFTY", rows(), now)
    # Exits remain market-depth estimates.
    portfolio.mark_or_close("NIFTY", fill(price=80, at=now, side="SELL"), now)
    restored = Portfolio(portfolio.journal)
    trade = restored.state["trades"][0]
    assert trade["entry_plan"] == original["entry_plan"]
    assert trade["exit_quote"]["order_type"] == "MARKET" and trade["exit_premium"] == 80
    assert trade["gross_pnl"] == -3900


@pytest.mark.parametrize("cause", ["opposite", "cutoff", "recovery", "data_gap"])
def test_cancellation_retains_market_plan_in_audit(portfolio, cause):
    now = START + pd.Timedelta(minutes=1)
    portfolio.observe("NIFTY", rows().iloc[:1], START)
    portfolio.observe("NIFTY", rows().iloc[:2], now)
    plan(portfolio)
    original = deepcopy(portfolio.state["symbols"]["NIFTY"]["pending"])
    if cause == "opposite":
        portfolio.observe("NIFTY", rows(), now + pd.Timedelta(minutes=1))
        pending = portfolio.state["symbols"]["NIFTY"]["pending"]
        assert pending["side"] == "PE" and "limit_price" not in pending
    elif cause == "cutoff":
        portfolio.enforce_session(now.normalize() + pd.Timedelta(hours=15, minutes=15))
        assert portfolio.state["symbols"]["NIFTY"]["pending"] is None
    elif cause == "recovery":
        portfolio = Portfolio(portfolio.journal)
        portfolio.observe("NIFTY", rows().iloc[:2], now + pd.Timedelta(seconds=1))
        assert portfolio.state["symbols"]["NIFTY"]["pending"] is None
    else:
        portfolio.block("NIFTY", "STREAM_GAP_WAITING_REPAIR", now, cancel_entry=True, data_issue=True)
        assert portfolio.state["symbols"]["NIFTY"]["pending"] is None
    cancelled = [event for event in portfolio.state["events"] if event["reason"] == "PAPER_ENTRY_CANCELLED"]
    assert len(cancelled) == 1
    assert json.loads(cancelled[0]["detail"])["pending"] == original
    assert portfolio.state["symbols"]["NIFTY"]["position"] is None


def test_ltp_mark_never_becomes_a_fill_and_stale_mark_is_flagged(portfolio):
    enter(portfolio)
    now = START + pd.Timedelta(minutes=2)
    portfolio.observe("NIFTY", rows(), now)
    portfolio.mark_indicative("NIFTY", option_tick(price=105, at=now), True, now)
    item = portfolio.state["symbols"]["NIFTY"]
    assert item["exit_reason"] == "OPPOSITE_COLOUR"
    assert item["position"]["indicative_gross_pnl"] == 975 and item["position"]["indicative_fresh"]
    assert portfolio.state["trades"] == []
    portfolio.mark_indicative("NIFTY", option_tick(price=200, at=now), True, now + pd.Timedelta(seconds=4))
    item = portfolio.state["symbols"]["NIFTY"]
    assert not item["position"]["indicative_fresh"] and item["position"]["indicative_ltp"] == 105
    assert portfolio.state["trades"] == []
    closed = now + pd.Timedelta(seconds=5)
    portfolio.mark_or_close("NIFTY", fill(price=90, at=closed, side="SELL"), closed)
    excursion = portfolio.journal.load(portfolio.config)["trades"][-1]["excursion"]
    assert excursion == dict(
        peak_points=5, peak_pnl=975, peak_at=now.isoformat(),
        trough_points=-10, trough_pnl=-1950, trough_at=closed.isoformat(), giveback_points=15,
    )


def test_open_position_uses_stream_ltp_without_depth_polling(portfolio, tmp_path):
    enter(portfolio)
    now = START + pd.Timedelta(minutes=1, seconds=2)
    provider = Mock()
    worker = SupertrendWorker(tmp_path, provider=provider, clock=lambda: now,
                              option_tick_factory=option_tick_factory(lambda: now, price=105.))
    worker.portfolio = portfolio
    worker.execute_all()
    position = portfolio.state["symbols"]["NIFTY"]["position"]
    assert position["indicative_ltp"] == 105 and position["indicative_fresh"]
    assert position["indicative_gross_pnl"] == 975
    provider.quotes.assert_not_called()
    assert not worker.option_streams


def test_delayed_market_entry_keeps_contract_but_uses_current_ask(portfolio, tmp_path):
    now = START + pd.Timedelta(minutes=1)
    clock = [now]
    option_price = [110.]
    portfolio.observe("NIFTY", rows().iloc[:1], START)
    portfolio.observe("NIFTY", rows().iloc[:2], now)
    worker = SupertrendWorker(tmp_path, provider=Mock(), clock=lambda: clock[0],
                              option_tick_factory=option_tick_factory(lambda: clock[0]))
    stream = Mock()
    stream.latest_tick.side_effect = lambda: (option_tick(price=option_price[0], at=clock[0]), True)
    worker.option_ticks[contract()["code"]] = stream
    worker.portfolio = portfolio
    worker.instruments = Mock(return_value=[])
    worker.fresh_spot = Mock(return_value=25000)
    worker.option_quote = Mock(side_effect=PaperFillError("INSUFFICIENT_OPTION_DEPTH"))
    from unittest.mock import patch
    with patch("backend.supertrend_worker.resolve_option", return_value=contract()) as resolve:
        worker.execute("NIFTY")
        pending = deepcopy(portfolio.state["symbols"]["NIFTY"]["pending"])
        assert pending["order_type"] == "MARKET" and "limit_price" not in pending
        clock[0] += pd.Timedelta(seconds=2)
        option_price[0] = 140.
        worker.fresh_spot.return_value = 25100
        worker.option_quote.side_effect = None
        worker.option_quote.return_value = fill(price=141, at=clock[0])
        worker.execute("NIFTY")
        resolve.assert_called_once()
    position = portfolio.state["symbols"]["NIFTY"]["position"]
    assert position["entry_order_type"] == "MARKET" and "entry_limit_price" not in position
    assert position["strike"] == 25000 and position["premium"] == 141
    assert all(call.kwargs.get("limit_price") is None for call in worker.option_quote.call_args_list)


def test_switching_from_limits_cancels_old_pending_but_preserves_positions_and_history(portfolio):
    enter(portfolio)
    now = START + pd.Timedelta(minutes=2)
    portfolio.observe("NIFTY", rows(), now)
    portfolio.mark_or_close("NIFTY", fill(price=99, at=now, side="SELL"), now)
    enter(portfolio, "BANKNIFTY")
    legacy_pending = dict(side="PE", timestamp=now.isoformat(), contract=contract(side="PE"),
                          order_type="LIMIT", limit_price=100., reference_ltp=110., limit_offset=10.,
                          planned_at=now.isoformat(), reason="WAITING_LIMIT_PRICE")

    def legacy_checkpoint(state):
        state["config"].update(entry_order_type="LIMIT", nifty_entry_offset=10, banknifty_entry_offset=30)
        state["symbols"]["NIFTY"]["pending"] = legacy_pending
        state["symbols"]["BANKNIFTY"]["position"].update(entry_order_type="LIMIT", entry_limit_price=100.)

    portfolio.apply(legacy_checkpoint, now)
    previous = deepcopy(portfolio.state)
    restored = Portfolio(portfolio.journal)
    assert restored.state["config"]["entry_order_type"] == "MARKET"
    assert not {"nifty_entry_offset", "banknifty_entry_offset"} & restored.state["config"].keys()
    assert restored.state["symbols"]["NIFTY"]["pending"] is None
    assert restored.state["symbols"]["BANKNIFTY"]["position"] == previous["symbols"]["BANKNIFTY"]["position"]
    assert restored.state["trades"] == previous["trades"]
    assert dashboard(portfolio.journal.path)["summary"]["closed"] == 1
    cancellations = [e for e in restored.state["events"] if e["reason"] == "PAPER_ENTRY_CANCELLED"]
    assert len(cancellations) == 1
    assert json.loads(cancellations[0]["detail"]) == dict(reason="ENTRY_ORDER_TYPE_CHANGED", pending=legacy_pending)
    again = Portfolio(portfolio.journal)
    assert len([e for e in again.state["events"] if e["reason"] == "PAPER_ENTRY_CANCELLED"]) == 1


def test_nifty_entry_filters_and_daily_spot_lock(tmp_path):
    cfg = Config(entry_symbols=("NIFTY",), chop_efficiency_min=0.15, nifty_daily_spot_loss=70)
    journal = Journal(tmp_path / "paper.sqlite")
    portfolio = Portfolio(journal, cfg)
    bars = rows((1, -1, 1, -1))
    bars["entry_bias"] = [1, 1, 1, -1]
    bars["entry_efficiency"] = [0.3, 0.3, 0.1, 0.2]
    for count, reason in [(1, "WAITING_NEW_COLOUR_CHANGE"), (2, "WAITING_5_MINUTE_AGREEMENT"),
                          (3, "WAITING_CHOP_FILTER")]:
        portfolio.observe("NIFTY", bars.iloc[:count], bars.closed_at.iloc[count - 1])
        assert portfolio.state["symbols"]["NIFTY"]["status"] == reason
    now = bars.closed_at.iloc[-1]
    portfolio.observe("NIFTY", bars, now)
    portfolio.observe("BANKNIFTY", bars.iloc[:3], bars.closed_at.iloc[2])
    portfolio.observe("BANKNIFTY", bars, now)
    assert portfolio.state["symbols"]["BANKNIFTY"]["status"] == "PAPER_ENTRIES_PAUSED"
    assert portfolio.state["symbols"]["BANKNIFTY"]["pending"] is None
    plan(portfolio, at=now)
    portfolio.open("NIFTY", contract(), fill(at=now), now, spot=25000.0)
    portfolio.check_spot_stop("NIFTY", 24930.0, now)
    assert portfolio.state["symbols"]["NIFTY"]["exit_reason"] == "DAILY_SPOT_LOSS_STOP"
    portfolio.mark_or_close("NIFTY", fill(at=now, side="SELL"), now, spot=24928.0)
    restarted = Portfolio(journal, cfg)
    item = restarted.state["symbols"]["NIFTY"]
    assert item["spot_risk"]["realized"] == -72
    assert restarted.entry_block("NIFTY", item, now) == "DAILY_SPOT_LOSS_LOCKED"
    assert restarted.entry_block("NIFTY", item, now + pd.Timedelta(days=1)) is None


def test_current_run_and_archive_have_separate_trade_totals(tmp_path):
    journal = Journal(tmp_path / "paper.sqlite")
    cfg = Config(trade_run="new-run")
    state = journal.load(cfg)
    state["trades"] = [
        dict(id="old", exited_at=START.isoformat(), gross_pnl=-20),
        dict(id="new", exited_at=START.isoformat(), gross_pnl=50, trade_run=cfg.trade_run),
    ]
    journal.save(state)
    current = dashboard(journal.path)
    archived = dashboard(journal.path, archive=True)
    assert [trade["id"] for trade in current["trades"]] == ["new"]
    assert current["summary"] == dict(closed=1, wins=1, losses=0, gross_pnl=50)
    assert [trade["id"] for trade in archived["trades"]] == ["old"]
    assert archived["summary"] == dict(closed=1, wins=0, losses=1, gross_pnl=-20)


@pytest.mark.parametrize("direction,side", [(-1, "CE"), (1, "PE")])
def test_banknifty_opening_entry_uses_carried_colour_once(tmp_path, direction, side):
    cfg = Config(banknifty_timeframe_minutes=15, banknifty_opening_entry=True)
    journal = Journal(tmp_path / "paper.sqlite")
    portfolio = Portfolio(journal, cfg)
    opening_close = START.normalize() + pd.Timedelta(hours=9, minutes=30)
    prior_close = opening_close - pd.Timedelta(days=1) + pd.Timedelta(hours=6)
    history = rows((direction, direction, direction))
    history["closed_at"] = [prior_close, opening_close, opening_close + pd.Timedelta(minutes=15)]
    portfolio.observe("BANKNIFTY", history.iloc[:1], opening_close - pd.Timedelta(minutes=1))
    assert portfolio.state["symbols"]["BANKNIFTY"]["pending"] is None

    portfolio.observe("BANKNIFTY", history.iloc[:2], opening_close)
    item = portfolio.state["symbols"]["BANKNIFTY"]
    assert item["pending"]["side"] == side
    assert item["pending"]["signal_kind"] == "OPENING_TREND"
    assert "latest_line_change" not in item
    portfolio.observe("BANKNIFTY", history.iloc[:2], opening_close)
    assert sum(event["reason"] == "OPENING_TREND_SIGNAL" for event in portfolio.state["events"]) == 1

    restarted = Portfolio(journal, cfg)
    restarted.observe("BANKNIFTY", history.iloc[:2], opening_close)
    assert restarted.state["symbols"]["BANKNIFTY"]["pending"] is None
    restarted.observe("BANKNIFTY", history, history.closed_at.iloc[-1])
    assert restarted.state["symbols"]["BANKNIFTY"]["pending"] is None


@pytest.mark.parametrize("index,direction,side", [("NIFTY", -1, "CE"), ("BANKNIFTY", 1, "PE")])
@pytest.mark.parametrize("delay", [0, 60])
def test_both_indices_open_only_on_fresh_first_minute(tmp_path, index, direction, side, delay):
    cfg = Config(opening_entry=True)
    portfolio = Portfolio(Journal(tmp_path / "paper.sqlite"), cfg)
    opening_close = START.normalize() + pd.Timedelta(hours=9, minutes=16)
    history = rows((direction, direction))
    history["closed_at"] = [opening_close - pd.Timedelta(days=1), opening_close]
    portfolio.observe(index, history, opening_close + pd.Timedelta(seconds=delay))
    item = portfolio.state["symbols"][index]
    if delay:
        assert item["pending"] is None
    else:
        assert item["pending"]["side"] == side
        assert item["pending"]["signal_kind"] == "OPENING_TREND"


def test_banknifty_does_not_backfill_opening_entry(tmp_path):
    cfg = Config(banknifty_timeframe_minutes=15, banknifty_opening_entry=True)
    portfolio = Portfolio(Journal(tmp_path / "paper.sqlite"), cfg)
    opening_close = START.normalize() + pd.Timedelta(hours=9, minutes=30)
    history = rows((-1,), start=opening_close)
    portfolio.observe("BANKNIFTY", history, opening_close + pd.Timedelta(seconds=5))
    assert portfolio.state["symbols"]["BANKNIFTY"]["pending"] is None
