from datetime import datetime, timedelta

import pytest

from backend.supertrend_options import IST
from backend.supertrend_paper import Journal
from backend.trendikaterr_paper import Frame, Label, Settings, Trendikaterr


class Market:
    now = datetime(2026, 12, 4, 9, 16, tzinfo=IST)
    size = 300

    def quotes(self, codes):
        self.requests.extend(codes)
        return {"received_at": self.now.isoformat(), "data": {
            code: {"market_depth": {"depth": [
                {"buy": {"price": 99, "quantity": self.size},
                 "sell": {"price": 100, "quantity": self.size}}]}}
            for code in codes}}

    def rows(self, now):
        return [dict(EXCH="NSE", INSTRUMENT_NAME="OPTIDX", UNDERLYING_SCRIP_NAME="NIFTY",
                     OPTION_TYPE=side, EXPIRY_DATE="12/08/2026 15:30", STRIKE_PRICE=strike,
                     SECURITY_ID=token, TRADING_SYMBOL=f"{strike}{side}", LOT_UNITS=25)
                for token, (side, strike) in enumerate(
                    [("CE", 90), ("CE", 95), ("PE", 105), ("PE", 110)], 1)]


@pytest.fixture
def setup(tmp_path):
    market = Market()
    market.requests = []
    journal = Journal(tmp_path / "paper.sqlite")
    engine = Trendikaterr(journal, clock=lambda: market.now, provider=market, instruments=market.rows)
    return engine, market


def run(engine, market, *labels, generation="first"):
    engine.cycle({"NIFTY": Frame("NIFTY", generation, market.now, market.now, labels)})


def label(market, side="BUY"):
    return Label(market.now - timedelta(minutes=1), side, 100)


def advance(market):
    market.now += timedelta(minutes=1)


def test_carry_opening_atm_continuous_reversal_and_cutoff(tmp_path):
    market = Market()
    market.requests = []
    engine = Trendikaterr(Journal(tmp_path / "paper.sqlite"), Settings(1, 1, None, True),
                         clock=lambda: market.now, provider=market, instruments=market.rows)
    prior = Label(market.now.replace(hour=14, minute=46) - timedelta(days=1), "BUY", 90)
    engine.cycle({"NIFTY": Frame("NIFTY", "first", market.now, market.now, (prior,), 100)})
    item = engine.state["symbols"]["NIFTY"]
    assert item["last_signal"]["candle_at"] == prior.candle_at.isoformat()
    assert item["position"]["contract"]["symbol"] == "95CE"
    assert item["position"]["entry_fill"]["quantity"] == 25

    advance(market)
    run(engine, market, prior, label(market, "SELL"))
    assert market.requests == ["NFO_2", "NFO_2", "NFO_3"]
    assert item["position"]["contract"]["symbol"] == "105PE"
    advance(market)
    run(engine, market, label(market, "SELL"))
    assert market.requests == ["NFO_2", "NFO_2", "NFO_3", "NFO_3"]

    market.now = market.now.replace(hour=15, minute=15)
    engine.cycle({})
    assert not item["position"]
    assert engine.state["trades"][-1]["exit_reason"] == "SQUARE_OFF"


def test_late_start_and_outage_exit_require_a_new_flip(tmp_path):
    market = Market()
    market.requests = []
    market.now = market.now.replace(minute=30)
    journal = Journal(tmp_path / "paper.sqlite")
    engine = Trendikaterr(journal, Settings(1, 1, None, True), clock=lambda: market.now,
                         provider=market, instruments=market.rows)
    prior = Label(market.now - timedelta(minutes=8), "SELL", 110)
    engine.cycle({"NIFTY": Frame("NIFTY", "first", market.now, market.now, (prior,), 110, 100)})
    item = engine.state["symbols"]["NIFTY"]
    assert item["position"]["contract"]["symbol"] == "105PE"
    assert item["position"]["entered_at"] == market.now.isoformat()

    advance(market)
    market.size = 24
    engine.cycle({}, {"NIFTY": "Chart logged out"})
    assert item["position"] is not None
    assert item["exit_reason"] == "READER_INTERRUPTED"
    assert item["status"] == "INSUFFICIENT_OPTION_DEPTH"

    advance(market)
    recovered = label(market, "BUY")
    market.size = 25
    run(engine, market, prior, recovered, generation="recovered")
    assert item["position"] is None
    assert engine.state["trades"][0]["interruption_reason"] == "Chart logged out"
    assert engine.state["trades"][0]["exit_reason"] == "READER_INTERRUPTED"

    engine = Trendikaterr(journal, Settings(1, 1, None, True), clock=lambda: market.now,
                         provider=market, instruments=market.rows)
    item = engine.state["symbols"]["NIFTY"]
    engine.cycle({"NIFTY": Frame("NIFTY", "restarted", market.now, market.now,
                                 (prior, recovered), 110, 100)})
    assert item["position"] is None
    advance(market)
    run(engine, market, label(market, "BUY"), generation="restarted")
    assert item["position"] is None
    advance(market)
    run(engine, market, label(market, "SELL"), generation="restarted")
    assert item["position"]["contract"]["symbol"] == "105PE"


def test_missing_exit_depth_while_holding_latches_a_quote_exit(tmp_path):
    market = Market()
    market.requests = []
    engine = Trendikaterr(Journal(tmp_path / "paper.sqlite"), Settings(1, 1, None, True),
                         clock=lambda: market.now, provider=market, instruments=market.rows)
    opening = label(market)
    engine.cycle({"NIFTY": Frame("NIFTY", "first", market.now, market.now, (opening,), 100)})
    item = engine.state["symbols"]["NIFTY"]
    advance(market)
    market.size = 24
    run(engine, market, opening)
    assert item["exit_reason"] == "QUOTE_INTERRUPTED"
    market.size = 25
    run(engine, market, opening)
    assert item["position"] is None
    assert engine.state["trades"][0]["exit_reason"] == "QUOTE_INTERRUPTED"


def test_minute_publication_delay_holds_position_but_never_enters(tmp_path):
    from backend.trendikaterr_paper import PUBLISHING

    market = Market()
    market.requests = []
    engine = Trendikaterr(Journal(tmp_path / "paper.sqlite"), Settings(1, 1, None, True),
                         clock=lambda: market.now, provider=market, instruments=market.rows)
    opening = label(market)
    through = market.now
    engine.cycle({"NIFTY": Frame("NIFTY", "first", market.now, through, (opening,), 100)})
    item = engine.state["symbols"]["NIFTY"]
    market.now += timedelta(minutes=1, seconds=2)
    engine.cycle({"NIFTY": Frame("NIFTY", "first", market.now, through, (opening,), 100)})
    assert item["position"] is not None and item["exit_reason"] is None
    assert item["reader_status"] == PUBLISHING and item["pending"] is None
    engine.cycle({}, {"NIFTY": PUBLISHING})
    assert item["position"] is not None and item["exit_reason"] is None
    market.now += timedelta(seconds=7)
    engine.cycle({}, {"NIFTY": PUBLISHING})
    assert item["position"] is None
    assert engine.state["trades"][-1]["exit_reason"] == "READER_INTERRUPTED"


def test_transient_chart_retries_hold_then_exit_only_if_persistent(tmp_path):
    from backend.trendikaterr_paper import ChartReadDelay

    market = Market()
    market.requests = []
    engine = Trendikaterr(Journal(tmp_path / "paper.sqlite"), Settings(1, 1, None, True),
                         clock=lambda: market.now, provider=market, instruments=market.rows)
    opening = label(market)

    def fresh():
        through = market.now.replace(second=0)
        engine.cycle({"NIFTY": Frame("NIFTY", "first", market.now, through, (opening,), 100)})

    fresh()
    item = engine.state["symbols"]["NIFTY"]
    market.now += timedelta(minutes=1, seconds=6)
    old = market.now - timedelta(seconds=6)
    engine.cycle({"NIFTY": Frame("NIFTY", "first", old, old, (opening,), 100)})
    assert item["position"] is not None
    assert item["reader_retry"]["attempts"] == 1
    assert not engine.state["fills_enabled"]
    market.now += timedelta(seconds=3)
    engine.cycle({}, {"NIFTY": ChartReadDelay("Table View read timed out")})
    assert item["reader_retry"]["attempts"] == 2
    fresh()
    assert item["position"] is not None
    assert item["reader_recovery"]["attempts"] == 2
    assert engine.state["fills_enabled"]

    delayed = {"NIFTY": ChartReadDelay("Table View read timed out")}
    engine.cycle({}, delayed)
    market.now += timedelta(seconds=14)
    engine.cycle({}, delayed)
    assert item["position"] is not None
    market.now += timedelta(seconds=1)
    engine.cycle({}, delayed)
    assert item["position"] is None
    assert engine.state["trades"][-1]["exit_reason"] == "READER_INTERRUPTED"
    assert engine.state["trades"][-1]["interruption_attempts"] == 3


def test_operator_restart_waits_one_minute_then_uses_latest_verified_direction(tmp_path):
    market = Market()
    market.requests = []
    market.now = market.now.replace(minute=30, second=20)
    journal = Journal(tmp_path / "paper.sqlite")
    settings = Settings(1, 1, None, True, True)
    previous = Trendikaterr(journal, settings, clock=lambda: market.now,
                            provider=market, instruments=market.rows)
    previous.state["symbols"]["NIFTY"]["startup_session"] = market.now.date().isoformat()
    previous.save()
    engine = Trendikaterr(journal, settings, clock=lambda: market.now,
                         provider=market, instruments=market.rows)

    def observe(*labels):
        through = market.now.replace(second=0)
        engine.cycle({"NIFTY": Frame("NIFTY", "first", market.now, through, labels, 110, 100)})

    through = market.now.replace(second=0)
    prior = Label(through - timedelta(minutes=1), "SELL", 110)
    observe(prior)
    market.now += timedelta(seconds=45)
    flip = Label(through, "BUY", 110)
    observe(prior, flip)
    assert not market.requests
    market.now += timedelta(seconds=15)
    observe(prior, flip)
    item = engine.state["symbols"]["NIFTY"]
    assert item["position"]["signal"]["side"] == "BUY"
    assert item["position"]["contract"]["symbol"] == "95CE"
    assert item["position"]["signal"]["spot"] == 100
    assert market.requests == ["NFO_2"]
    observe(prior, flip)
    assert market.requests == ["NFO_2", "NFO_2"]  # One entry; second call checks exit depth.


def test_table_scroll_accepts_virtualized_tail_progress():
    from backend.trendikaterr_chart import ChromeTableReader

    class Table:
        first = None
        rows = ["r30", "r29"]

        def evaluate(self, script, distance):
            return 0, distance

        def all_text_contents(self):
            return self.rows

        def wait_for_timeout(self, delay):
            self.rows = ["r30", "r29", "r28"]

    table = Table()
    table.first = table
    assert ChromeTableReader.scroll(table, table, 650)


def test_table_row_confirms_epoch_matches_visible_ist():
    from backend.trendikaterr_chart import decode_row

    columns = {"t_bar_time": 1, "t_period_seconds": 2, "Close": 3, "Buy": 4, "Sell": 5}
    row = ["Tue 08 Dec '26   09:15", "1,796,701,500.00", "60.00", "25,918.35", "∅", "1.00"]
    stamp, data = decode_row(row, columns)
    assert stamp == datetime(2026, 12, 8, 9, 15, tzinfo=IST)
    assert data == (25918.35, "SELL")
    row[0] = "Tue 08 Dec '26   09:16"
    with pytest.raises(ValueError, match="timestamp"):
        decode_row(row, columns)


def test_baseline_unfinished_dedup_and_reverse(setup):
    engine, market = setup
    item = engine.state["symbols"]["NIFTY"]
    history = label(market, "SELL")
    unfinished = Label(market.now, "BUY", 100)
    run(engine, market, history, unfinished)
    assert item["last_signal"]["side"] == "SELL"
    assert not item["position"]
    advance(market)
    run(engine, market, history, unfinished, unfinished)
    assert item["position"]["contract"]["symbol"] == "90CE"
    assert item["position"]["entry_fill"]["quantity"] == 75
    run(engine, market, unfinished)
    assert len(engine.state["events"]) == 2
    assert market.requests == ["NFO_1"]
    advance(market)
    run(engine, market, label(market))
    assert market.requests == ["NFO_1"]
    advance(market)
    run(engine, market, label(market, "SELL"))
    assert market.requests == ["NFO_1", "NFO_1", "NFO_4"]
    assert engine.state["trades"][0]["exit_fill"]["price"] == 99
    assert item["position"]["entry_fill"]["price"] == 100


def test_reconnect_closes_missed_opposite_without_reversing(setup):
    engine, market = setup
    run(engine, market)
    advance(market)
    run(engine, market, label(market))
    engine.cycle({})
    advance(market)
    missed = label(market, "SELL")
    advance(market)
    run(engine, market, missed, generation="reconnect")
    assert len(engine.state["trades"]) == 1
    assert engine.state["symbols"]["NIFTY"]["position"] is None
    assert market.requests == ["NFO_1", "NFO_1"]
    run(engine, market, label(market), generation="reconnect")
    assert market.requests == ["NFO_1", "NFO_1"]


def test_depth_and_cutoff(setup):
    engine, market = setup
    item = engine.state["symbols"]["NIFTY"]
    market.now = market.now.replace(hour=15, minute=13)
    run(engine, market)
    advance(market)
    market.size = 74
    signal = label(market)
    run(engine, market, signal)
    assert item["position"] is None
    assert item["status"] == "INSUFFICIENT_OPTION_DEPTH"
    market.size = 75
    run(engine, market, signal)
    assert item["position"]["entry_fill"]["market_time_verified"] is False
    advance(market)
    run(engine, market, label(market, "SELL"))
    assert item["position"] is None
    assert engine.state["trades"][0]["exit_reason"] == "SQUARE_OFF"
    assert market.requests == ["NFO_1"] * 3


def test_reversal_waits_for_full_exit_and_checkpoints_close(setup):
    engine, market = setup
    run(engine, market)
    advance(market)
    run(engine, market, label(market))
    advance(market)
    reversal = label(market, "SELL")
    market.size = 74
    run(engine, market, reversal)
    assert engine.state["symbols"]["NIFTY"]["position"]["contract"]["symbol"] == "90CE"
    assert market.requests == ["NFO_1", "NFO_1"]
    assert not engine.state["trades"]
    market.size = 75
    run(engine, market, reversal)
    assert market.requests[-2:] == ["NFO_1", "NFO_4"]
    restarted = Trendikaterr(engine.journal, clock=lambda: market.now,
                            provider=market, instruments=market.rows)
    run(restarted, market, reversal)
    assert restarted.state["symbols"]["NIFTY"]["position"]["contract"]["symbol"] == "110PE"
    assert len(restarted.state["trades"]) == 1
    assert len(restarted.state["events"]) == 2
