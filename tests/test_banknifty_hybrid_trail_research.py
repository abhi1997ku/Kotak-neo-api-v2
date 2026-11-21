"""Execution-order and causal-pivot checks for the uploaded hybrid-trail replay."""

import pandas as pd
import pytest

from screener.banknifty_hybrid_trail_research import (
    Parameters,
    breakout_events,
    replay,
    trailing_stop,
)


def minute_frame(rows):
    """Build only the explicitly relevant observed minutes for engine tests."""
    return pd.DataFrame(
        [dict(Open=o, High=h, Low=l, Close=c, Volume=1) for _, o, h, l, c in rows],
        index=pd.DatetimeIndex([r[0] for r in rows], tz="Asia/Kolkata"),
    )


def event(at, high, low, long=False, short=False):
    return dict(at=pd.Timestamp(at, tz="Asia/Kolkata"), high=high, low=low,
                long=long, short=short)


@pytest.mark.parametrize("excursion,distance", [
    (0, 250), (100, 250), (199, 250), (200, 150), (299, 150),
    (300, 100), (399, 100), (400, 75), (499, 75), (500, 125),
])
@pytest.mark.parametrize("side", [1, -1])
def test_trail_uses_favourable_excursion_and_inclusive_tiers(excursion, distance, side):
    stop, used = trailing_stop(side, 1000, 1000 + side * excursion, 1000 - side * 250)
    assert used == distance
    assert stop == 1000 + side * (excursion - distance)


@pytest.mark.parametrize("side", [1, -1])
def test_wider_final_tier_never_loosens_stop(side):
    stop, _ = trailing_stop(side, 1000, 1000 + side * 499, 1000 - side * 250)
    assert stop == 1000 + side * 424
    widened_stop, distance = trailing_stop(side, 1000, 1000 + side * 500, stop)
    assert distance == 125
    assert widened_stop == stop
    progressed, _ = trailing_stop(side, 1000, 1000 + side * 550, widened_stop)
    assert progressed == 1000 + side * 425


def test_entry_candle_extremes_do_not_trigger_or_trail_new_position():
    bars = minute_frame([
        ("2026-05-11 10:14", 1000, 1600, 500, 1000),
        ("2026-05-11 11:14", 1000, 1100, 990, 1050),
    ])
    result = replay(bars, event_override=[
        event("2026-05-11 10:15", 1600, 500, long=True),
        event("2026-05-11 11:15", 1100, 990),
    ])
    assert result["trades"] == []
    assert result["open_position"]["extreme"] == 1100
    assert result["open_position"]["stop"] == 850


def test_standing_stop_executes_before_current_hour_trailing_update():
    bars = minute_frame([
        ("2026-05-11 10:14", 1000, 1000, 1000, 1000),
        ("2026-05-11 11:14", 1000, 1450, 740, 1350),
    ])
    result = replay(bars, event_override=[
        event("2026-05-11 10:15", 1000, 1000, long=True),
        event("2026-05-11 11:15", 1450, 740),
    ])
    assert len(result["trades"]) == 1
    assert result["trades"][0]["exit"] == 750
    assert result["trades"][0]["exit_reason"] == "STANDING_STOP"
    assert result["trail_updates"] == []


def test_new_marketable_trail_fills_at_close_and_cannot_reenter_same_calculation():
    bars = minute_frame([
        ("2026-05-11 10:14", 1000, 1000, 1000, 1000),
        ("2026-05-11 11:14", 1000, 1450, 900, 1350),
    ])
    result = replay(bars, event_override=[
        event("2026-05-11 10:15", 1000, 1000, long=True),
        event("2026-05-11 11:15", 1450, 900, short=True),
    ])
    assert result["trail_updates"][0]["new"] == 1375
    assert result["trades"][0]["exit"] == 1350
    assert result["trades"][0]["exit_reason"] == "TRAIL_MARKETABLE_AT_CLOSE"
    assert result["open_position"] is None
    assert result["summary"]["entries"] == 1


@pytest.mark.parametrize("side,gap_price", [(1, 700), (-1, 1300)])
def test_position_carries_overnight_and_gap_exits_at_open(side, gap_price):
    bars = minute_frame([
        ("2026-05-11 15:29", 1000, 1000, 1000, 1000),
        ("2026-05-12 09:15", gap_price, gap_price + 10, gap_price - 10, gap_price),
    ])
    result = replay(bars, event_override=[
        event("2026-05-11 15:30", 1000, 1000, long=side == 1, short=side == -1),
    ])
    assert result["trades"][0]["exit"] == gap_price
    assert result["trades"][0]["exit_reason"] == "GAP_STOP"
    assert result["trades"][0]["points"] == -300
    assert result["trades"][0]["holding_hours"] > 17


def test_intrahour_stopout_allows_fresh_breakout_entry_at_hour_close():
    bars = minute_frame([
        ("2026-05-11 10:14", 1000, 1000, 1000, 1000),
        ("2026-05-11 10:30", 800, 820, 740, 760),
        ("2026-05-11 11:14", 700, 720, 690, 710),
    ])
    result = replay(bars, event_override=[
        event("2026-05-11 10:15", 1000, 1000, long=True),
        event("2026-05-11 11:15", 820, 690, short=True),
    ])
    assert len(result["trades"]) == 1
    assert result["open_position"]["side"] == -1
    assert result["open_position"]["entry"] == 710
    assert result["open_position"]["stop"] == 960


@pytest.mark.parametrize("side", [1, -1])
def test_pivot_confirmation_delay_and_causal_breakout(side):
    highs = [101, 103, 105, 110, 106, 104, 102, 112]
    closes = [95, 96, 97, 100, 98, 97, 96, 111]
    frame = pd.DataFrame({"Open": closes, "High": highs, "Low": [90] * 8, "Close": closes},
                         index=pd.date_range("2026-05-11 09:15", periods=8, freq="h", tz="Asia/Kolkata"))
    frame["close_at"] = frame.index + pd.Timedelta(hours=1)
    if side == -1:
        frame = frame.assign(Open=200-frame.Open, High=200-frame.Low,
                             Low=200-frame.High, Close=200-frame.Close)
    result = breakout_events(frame, Parameters(pivot_len=3))
    key = "last_high" if side == 1 else "last_low"
    flag = "long" if side == 1 else "short"
    assert all(r[key] is None for r in result[:6])
    assert result[6][key] == (110 if side == 1 else 90)
    assert not result[6][flag]
    assert result[7][flag]
    assert breakout_events(frame.iloc[:7], Parameters(pivot_len=3)) == result[:7]
