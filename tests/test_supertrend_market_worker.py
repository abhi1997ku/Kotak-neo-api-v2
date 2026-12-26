"""Paper market execution with fake streams and HTTP; never opens a socket."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from backend.indstocks_data import INDstocksError
from backend.supertrend_paper import Config, Journal, Portfolio
from backend.supertrend_worker import SupertrendWorker


NOW = pd.Timestamp("2026-12-02 10:00:00", tz="Asia/Kolkata")
FIRST_CODES = {"NIFTY": "NFO_101", "BANKNIFTY": "NFO_201"}


def bars(directions=(1, -1), end=NOW):
    closes = pd.date_range(end=end, periods=len(directions), freq="min")
    return pd.DataFrame({
        "direction": directions, "line": [100.] * len(directions),
        "color": ["GREEN" if value == -1 else "RED" for value in directions],
        "signal": [None] + [None if value == directions[i - 1] else "BUY" if value == -1 else "SELL"
                            for i, value in enumerate(directions[1:], 1)],
        "closed_at": closes,
    }, index=closes - pd.Timedelta(minutes=1))


class Tick:
    def __init__(self, code, harness, price):
        self.code, self.harness, self.price = code, harness, price
        self.fresh = True
        self.overrides = {}

    def latest_tick(self):
        stamp = self.harness.now.isoformat()
        return dict(code=self.code, price=self.price, received_at=stamp, provider_at=stamp,
                    provider_time_verified=True) | self.overrides, self.fresh


class Quotes:
    def __init__(self, harness):
        self.harness = harness
        self.calls = []
        self.error = None
        self.omit = set()
        self.advance_seconds = 0
        self.timing = dict(queue_seconds=0., rate_limit_seconds=0., http_seconds=.1,
                           decode_seconds=.001, total_seconds=.101)
        self.books = {"NFO_101": [99., 100., 1000], "NFO_102": [79., 80., 1000],
                      "NFO_201": [199., 200., 1000], "NFO_202": [179., 180., 1000]}

    def quotes(self, codes):
        self.calls.append(list(codes))
        if self.error:
            raise self.error
        self.harness.now += pd.Timedelta(seconds=self.advance_seconds)
        data = {}
        for code in codes:
            if code in self.omit:
                continue
            bid, ask, units = self.books[code]
            data[code] = {"live_price": .01, "market_depth": {code: {"depth": [
                {"buy": {"price": bid, "quantity": units},
                 "sell": {"price": ask, "quantity": units}}]}}}
        return dict(received_at=self.harness.now.isoformat(), data=data,
                    request_timing=deepcopy(self.timing))


@pytest.fixture
def harness(tmp_path):
    result = SimpleNamespace(now=NOW, options={})
    result.provider = Quotes(result)

    def option_tick(code):
        prices = {"NFO_101": 110., "NFO_102": 90., "NFO_201": 230., "NFO_202": 210.}
        result.options.setdefault(code, Tick(code, result, prices[code]))
        return result.options[code]

    result.worker = SupertrendWorker(tmp_path, provider=result.provider,
                                    config=Config(), clock=lambda: result.now,
                                    option_tick_factory=option_tick,
                                    tick_factory=lambda code: pytest.fail("Unexpected index subscription"),
                                    quote_factory=lambda code: pytest.fail("Unexpected depth subscription"))
    result.portfolio = Portfolio(Journal(tmp_path / "paper.sqlite"))
    result.worker.portfolio = result.portfolio
    result.worker.ticks = {name: Tick(name, result, spot)
                           for name, spot in (("NIFTY", 25000.), ("BANKNIFTY", 55000.))}
    master = []
    for name, base, lot, token in (("NIFTY", 25000, 65, 100), ("BANKNIFTY", 55000, 30, 200)):
        for side, addition in (("CE", 1), ("PE", 2)):
            for delta in (0, 100):
                master.append(dict(EXCH="NSE", INSTRUMENT_NAME="OPTIDX", UNDERLYING_SCRIP_NAME=name,
                                   OPTION_TYPE=side, EXPIRY_DATE="12/03/2026 14:00", STRIKE_PRICE=str(base + delta),
                                   SECURITY_ID=str(token + addition + delta),
                                   TRADING_SYMBOL=f"{name}-{base + delta}-{side}", LOT_UNITS=str(lot)))
    result.worker.instruments = Mock(return_value=master)
    result.item = lambda name="NIFTY": result.portfolio.state["symbols"][name]
    return result


def signal(harness, name="NIFTY", directions=(1, -1)):
    sequence = bars(directions, end=harness.now.floor("min"))
    for count in range(1, len(sequence) + 1):
        harness.portfolio.observe(name, sequence.iloc[:count], sequence.closed_at.iloc[count - 1])


def test_both_indices_batch_market_buys_without_ltp_discounts(harness):
    for name, code in FIRST_CODES.items():
        signal(harness, name)
        # Both asks are above streamed LTP: a market buy must not wait for a dip.
        harness.provider.books[code][1] = 115. if name == "NIFTY" else 235.
    harness.worker.execute_all()
    assert harness.provider.calls == [["NFO_101", "NFO_201"]]
    for name, price, quantity in (("NIFTY", 115., 195), ("BANKNIFTY", 235., 90)):
        position = harness.item(name)["position"]
        assert position["code"] == FIRST_CODES[name]
        assert position["quantity"] == quantity
        assert position["entry_quote"]["order_type"] == "MARKET"
        assert position["entry_quote"]["limit_price"] is None
        assert position["premium"] == price
        assert not {"entry_reference_ltp", "entry_limit_price"} & position.keys()
    assert harness.worker.quote_batch is None


def test_depth_retries_keep_contract_but_take_current_ask_after_prices_move(harness):
    for name, code in FIRST_CODES.items():
        signal(harness, name)
        harness.provider.books[code][2] = 1
    harness.worker.execute_all()
    original = {name: deepcopy(harness.item(name)["pending"]) for name in FIRST_CODES}
    for name, code in FIRST_CODES.items():
        harness.worker.ticks[name].price += 100
        harness.options[code].price += 50
        harness.provider.books[code][1] += 60
    harness.now += pd.Timedelta(seconds=2)
    harness.worker.execute_all()
    assert harness.worker.instruments.call_count == 2
    assert harness.provider.calls == [["NFO_101", "NFO_201"]] * 2
    for name in FIRST_CODES:
        assert harness.item(name)["pending"] == original[name]
        assert harness.item(name)["position"] is None
    harness.now += pd.Timedelta(seconds=2)
    for code in FIRST_CODES.values():
        harness.provider.books[code][2] = 1000
    harness.worker.execute_all()
    assert harness.item("NIFTY")["position"]["premium"] == 160
    assert harness.item("BANKNIFTY")["position"]["premium"] == 260
    assert harness.worker.instruments.call_count == 2


def test_ltp_cannot_fill_when_ask_depth_is_insufficient(harness):
    signal(harness)
    harness.provider.books["NFO_101"][2] = 1
    harness.worker.execute_all()
    harness.options["NFO_101"].price = 95
    harness.now += pd.Timedelta(seconds=1)
    harness.worker.execute_all()
    assert harness.item()["pending"]["order_type"] == "MARKET"
    assert harness.item()["position"] is None
    assert harness.item()["error"] == "INSUFFICIENT_OPTION_DEPTH"


@pytest.mark.parametrize("case", ["disconnected", "old_source", "missing"])
def test_market_entry_uses_fresh_depth_without_waiting_for_option_ltp(harness, case):
    signal(harness)
    receiver = Tick("NFO_101", harness, 110)
    if case == "disconnected":
        receiver.fresh = False
    elif case == "old_source":
        receiver.overrides["provider_at"] = (NOW - pd.Timedelta(seconds=4)).isoformat()
    else:
        receiver.latest_tick = lambda: (None, False)
    harness.worker.option_ticks["NFO_101"] = receiver
    harness.worker.execute_all()
    assert harness.provider.calls == [["NFO_101"]]
    assert harness.item()["position"]["premium"] == 100.
    assert harness.item()["position"]["entry_order_type"] == "MARKET"


def test_normal_position_updates_from_stream_without_rest_depth_request(harness):
    signal(harness)
    harness.worker.execute_all()
    harness.provider.calls.clear()
    harness.options["NFO_101"].price = 120
    harness.now += pd.Timedelta(seconds=1)
    harness.worker.execute_all()
    position = harness.item()["position"]
    assert position["indicative_ltp"] == 120
    assert position["indicative_gross_pnl"] == 20 * 195
    assert position["indicative_fresh"] is True
    assert not harness.provider.calls
    assert not harness.portfolio.state["trades"]


def test_market_exit_finishes_before_reverse_market_entry(harness):
    signal(harness)
    harness.worker.execute_all()
    harness.provider.calls.clear()
    harness.now += pd.Timedelta(minutes=1)
    harness.portfolio.observe("NIFTY", bars((1, -1, 1), end=harness.now), harness.now)
    harness.provider.books["NFO_101"] = [70., 71., 1000]
    harness.worker.execute_all()
    assert harness.provider.calls == [["NFO_101"], ["NFO_102"]]
    closed = harness.portfolio.state["trades"][0]
    assert closed["exit_quote"]["order_type"] == "MARKET"
    assert closed["exit_quote"]["limit_price"] is None
    assert closed["exit_premium"] == 70
    assert harness.item()["position"]["side"] == "PE"
    assert harness.item()["position"]["premium"] == 80
    assert harness.item()["position"]["entry_order_type"] == "MARKET"
    reasons = [event["reason"] for event in harness.portfolio.state["events"]]
    exit_index = reasons.index("PAPER_SELL")
    assert reasons[-1] == "PAPER_BUY" and "PAPER_LIMIT_PLANNED" not in reasons[exit_index + 1:]


def test_failed_market_exit_never_selects_or_opens_reversal(harness):
    signal(harness)
    harness.worker.execute_all()
    harness.provider.calls.clear()
    harness.worker.instruments.reset_mock()
    harness.now += pd.Timedelta(minutes=1)
    harness.portfolio.observe("NIFTY", bars((1, -1, 1), end=harness.now), harness.now)
    harness.provider.books["NFO_101"][2] = 1
    harness.worker.execute_all()
    assert harness.provider.calls == [["NFO_101"]]
    assert harness.item()["position"]["side"] == "CE"
    assert harness.item()["error"] == "INSUFFICIENT_OPTION_DEPTH"
    assert "NFO_102" not in harness.options
    harness.worker.instruments.assert_not_called()


def test_failed_batch_has_no_per_contract_fallback_and_is_not_reused_next_cycle(harness):
    for name in FIRST_CODES:
        signal(harness, name)
    timing = dict(queue_seconds=.2, http_seconds=.3, total_seconds=.5)
    harness.provider.error = INDstocksError("Rate limit", request_timing=timing)
    harness.worker.execute_all()
    assert harness.provider.calls == [["NFO_101", "NFO_201"]]
    assert harness.worker.quote_batch is None
    for name in FIRST_CODES:
        assert harness.item(name)["position"] is None
        assert harness.item(name)["quote_clock"]["request_timing"] == timing
    harness.provider.error = None
    harness.now += pd.Timedelta(seconds=1)
    harness.worker.execute_all()
    assert harness.provider.calls == [["NFO_101", "NFO_201"]] * 2
    assert all(harness.item(name)["position"] for name in FIRST_CODES)
    assert harness.worker.quote_batch is None


def test_one_missing_batch_quote_does_not_block_other_index_or_trigger_fallback(harness):
    for name in FIRST_CODES:
        signal(harness, name)
    harness.provider.omit.add("NFO_201")
    harness.worker.execute_all()
    assert harness.provider.calls == [["NFO_101", "NFO_201"]]
    assert harness.item("NIFTY")["position"] is not None
    assert harness.item("BANKNIFTY")["position"] is None
    assert harness.item("BANKNIFTY")["error"] == "INVALID_OPTION_DEPTH"
    harness.provider.omit.clear()
    harness.now += pd.Timedelta(seconds=1)
    harness.worker.execute_all()
    assert harness.provider.calls[-1] == ["NFO_201"]
    assert harness.item("BANKNIFTY")["position"] is not None


@pytest.mark.parametrize("queue,http,should_fill", [(10., .2, True), (0., 3.01, False)])
def test_slow_http_is_distinguished_from_local_queue_time(harness, queue, http, should_fill):
    signal(harness)
    harness.provider.timing.update(queue_seconds=queue, http_seconds=http,
                                   total_seconds=queue + http + .001)
    harness.worker.execute_all()
    item = harness.item()
    assert bool(item["position"]) is should_fill
    assert item["quote_clock"]["request_timing"] == harness.provider.timing
    if should_fill:
        assert item["position"]["entry_quote"]["roundtrip_seconds"] == http
        assert item["position"]["entry_quote"]["request_timing"]["queue_seconds"] == queue
    else:
        assert item["error"] == "SLOW_QUOTE_RESPONSE"
        assert item["pending"]["order_type"] == "MARKET"


def test_new_minute_during_batch_waits_for_current_closed_signal_candle(harness):
    signal(harness)
    harness.provider.advance_seconds = 60
    harness.worker.execute_all()
    assert harness.provider.calls == [["NFO_101"]]
    assert harness.item()["position"] is None
    assert harness.item()["error"] == "WAITING_COMPLETED_MINUTE"
    assert harness.worker.quote_batch is None


def test_session_cutoff_during_batch_cancels_entry_without_fill(harness):
    harness.now = NOW.normalize() + pd.Timedelta(hours=15, minutes=14, seconds=59)
    signal(harness)
    harness.provider.advance_seconds = 2
    harness.worker.execute_all()
    assert harness.provider.calls == [["NFO_101"]]
    assert harness.item()["position"] is None
    assert harness.item()["pending"] is None
    assert harness.worker.quote_batch is None


def test_restored_market_entry_cannot_fill_before_signal_recovery(harness):
    signal(harness)
    harness.worker.prepare_entry("NIFTY")
    assert harness.item()["pending"]["order_type"] == "MARKET"
    harness.portfolio = Portfolio(harness.portfolio.journal)
    harness.worker.portfolio = harness.portfolio
    harness.worker.execute_all()
    assert not harness.provider.calls
    assert harness.item()["position"] is None
    assert harness.item()["error"] == "WAITING_SIGNAL_RECOVERY"
    harness.portfolio.observe("NIFTY", bars(), harness.now)
    assert harness.item()["pending"] is None
    harness.worker.execute_all()
    assert not harness.provider.calls


def test_owed_exit_runs_before_other_index_instrument_refresh(harness):
    signal(harness)
    harness.worker.execute_all()
    harness.provider.calls.clear()
    harness.now += pd.Timedelta(minutes=1)
    harness.portfolio.observe("NIFTY", bars((1, -1, 1), end=harness.now), harness.now)
    signal(harness, "BANKNIFTY")
    master = harness.worker.instruments.return_value

    def refreshed_master(now):
        assert harness.item()["position"] is None
        assert len(harness.portfolio.state["trades"]) == 1
        return master

    harness.worker.instruments.side_effect = refreshed_master
    harness.worker.execute_all()
    assert harness.provider.calls == [["NFO_101"], ["NFO_102", "NFO_201"]]
    assert harness.item()["position"]["side"] == "PE"
    assert harness.item("BANKNIFTY")["position"]["side"] == "CE"


def test_delayed_market_entry_uses_fresh_depth_even_if_display_ltp_is_stale(harness):
    signal(harness)
    harness.provider.books["NFO_101"][2] = 1
    harness.worker.execute_all()
    harness.now += pd.Timedelta(seconds=1)
    harness.options["NFO_101"].fresh = False
    harness.options["NFO_101"].price = 120
    harness.provider.books["NFO_101"][1] = 130
    harness.provider.books["NFO_101"][2] = 1000
    harness.worker.execute_all()
    position = harness.item()["position"]
    assert position["entry_order_type"] == "MARKET" and position["premium"] == 130
    assert "entry_limit_price" not in position
