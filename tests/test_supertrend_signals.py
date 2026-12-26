"""Hand-computed fixtures for the indicator line, independent of trade labels."""
import math

import pandas as pd
import pytest
from pandas.testing import assert_frame_equal

from backend.supertrend_signals import supertrend


def bars(rows=None):
    rows = rows or [(100, 101, 99, 100)] * 3 + [
        (100, 105, 100, 104), (104, 107, 103, 106), (106, 106, 99, 100)]
    return pd.DataFrame(rows, columns=["Open", "High", "Low", "Close"],
                        index=pd.date_range("2026-11-26 09:15", periods=len(rows), freq="min", tz="Asia/Kolkata"))


def calculate(frame, **kwargs):
    return supertrend(frame, frame.index[-1] + pd.Timedelta(minutes=1), atr_length=3, multiplier=1., **kwargs)


def test_known_red_green_red_flips_and_monotonic_band():
    result = calculate(bars())
    assert result.signal.tolist() == [None, None, None, "BUY", None, "SELL"]
    assert result.color.tolist() == [None, None, "RED", "GREEN", "GREEN", "RED"]
    assert result.direction.iloc[2:].tolist() == [1, -1, -1, 1]
    assert result.line.iloc[2:].tolist() == pytest.approx([102, 99.5, 101 + 2/3, 107 + 1/18])
    assert result.atr.iloc[2:].tolist() == pytest.approx([2, 3, 10/3, 41/9])
    assert result.closed_at.iloc[3] == result.index[3] + pd.Timedelta(minutes=1)


def test_wilder_sma_seed_and_recursive_atr_not_ema_seed():
    frame = bars([(100, 101, 99, 100), (100, 102, 98, 100),
                  (100, 103, 97, 100), (100, 104, 96, 100)])
    result = calculate(frame)
    assert result.atr.iloc[:2].isna().all()
    assert result.atr.iloc[2:].tolist() == pytest.approx([4, 16/3])
    assert result.signal.isna().all()  # Initial red is not a SELL signal.


def test_touching_line_is_not_a_cross():
    frame = bars([(100, 101, 99, 100)] * 3 + [(101, 103, 101, 102), (102, 104, 102, 103)])
    result = calculate(frame)
    assert result.line.iloc[3] == 102
    assert result.direction.iloc[3] == 1
    assert result.signal.iloc[3] is None
    assert result.signal.iloc[4] == "BUY"


def test_incomplete_flip_is_not_visible_until_exact_close():
    frame = bars()
    opening = frame.index[3]
    before = supertrend(frame, opening + pd.Timedelta(seconds=59), atr_length=3, multiplier=1)
    at_close = supertrend(frame, opening + pd.Timedelta(minutes=1), atr_length=3, multiplier=1)
    assert len(before) == 3 and before.signal.isna().all()
    assert len(at_close) == 4 and at_close.signal.iloc[-1] == "BUY"


def test_prefix_invariance_and_input_not_mutated():
    frame = bars()
    original = frame.copy(deep=True)
    full = calculate(frame)
    for count in range(1, len(frame) + 1):
        cutoff = frame.index[count - 1] + pd.Timedelta(minutes=1)
        prefix = supertrend(frame.iloc[:count], cutoff, atr_length=3, multiplier=1)
        assert_frame_equal(prefix, full.iloc[:count])
        assert_frame_equal(supertrend(frame, cutoff, atr_length=3, multiplier=1), prefix)
    assert_frame_equal(frame, original)


def test_future_invalid_prices_do_not_affect_closed_prefix():
    frame = bars()
    cutoff = frame.index[3]
    expected = supertrend(frame, cutoff, atr_length=3, multiplier=1)
    frame.loc[frame.index[3:], "Close"] = float("nan")
    assert_frame_equal(supertrend(frame, cutoff, atr_length=3, multiplier=1), expected)


def test_history_carries_across_session_and_gap_counts_in_true_range():
    frame = bars()
    frame.index = pd.DatetimeIndex([
        pd.Timestamp("2026-11-25 15:27", tz="Asia/Kolkata") + pd.Timedelta(minutes=i) for i in range(3)
    ] + list(frame.index[:3]))
    result = calculate(frame)
    assert result.signal.iloc[3] == "BUY"  # First completed minute is already warm.
    assert result.atr.iloc[3] == 3
    standalone = calculate(frame.iloc[3:])
    assert standalone.signal.isna().all()


@pytest.mark.parametrize("column,value", [
    ("Close", math.nan), ("Close", math.inf), ("Close", -1),
    ("High", 98), ("Low", 102), ("Open", 110),
])
def test_invalid_completed_ohlc_rejected(column, value):
    frame = bars().astype(float)
    frame.loc[frame.index[1], column] = value
    with pytest.raises(ValueError):
        calculate(frame)


def test_duplicate_out_of_order_naive_and_unaligned_times_rejected():
    frame = bars()
    variants = [pd.concat([frame, frame.iloc[-1:]]), frame.iloc[::-1],
                frame.tz_localize(None), frame.set_axis(frame.index + pd.Timedelta(seconds=1))]
    for invalid in variants:
        with pytest.raises(ValueError):
            supertrend(invalid, pd.Timestamp("2026-11-26 16:00", tz="Asia/Kolkata"))
    with pytest.raises(ValueError):
        supertrend(frame, pd.Timestamp("2026-11-26 16:00"))


@pytest.mark.parametrize("kwargs", [
    {"atr_length": 0}, {"atr_length": 2.5}, {"atr_length": True},
    {"multiplier": 0}, {"multiplier": -1}, {"multiplier": math.nan}, {"multiplier": True},
])
def test_invalid_parameters_rejected(kwargs):
    frame = bars()
    with pytest.raises(ValueError):
        supertrend(frame, frame.index[-1] + pd.Timedelta(minutes=1), **kwargs)


def test_flat_prices_no_spurious_flip_and_default_warmup():
    frame = bars([(100, 100, 100, 100)] * 12)
    result = supertrend(frame, frame.index[-1] + pd.Timedelta(minutes=1))
    assert result.line.iloc[:9].isna().all()
    assert result.line.iloc[9:].tolist() == [100, 100, 100]
    assert result.signal.isna().all()


def test_empty_complete_history_returns_empty_frame():
    frame = bars()
    result = supertrend(frame, frame.index[0])
    assert result.empty
    assert {"atr", "line", "direction", "color", "signal", "closed_at"} <= set(result.columns)
