"""Closed-bar execution and reporting regressions for offline index replay."""
from dataclasses import replace

import pandas as pd
import pytest

from backend.supertrend_paper import Config
from screener.supertrend_backtest import replay, summarize


DAY = "2026-11-27"


def fixture():
    times = pd.date_range(f"{DAY} 09:15", periods=375, freq="min", tz="Asia/Kolkata")
    bars = pd.DataFrame({"Open": 100., "High": 100., "Low": 100., "Close": 100.,
                         "line": 90., "signal": None, "closed_at": times + pd.Timedelta(minutes=1)}, index=times)
    for at, signal, opening in [("09:16", "BUY", 105.), ("09:18", "SELL", 100.),
                                ("09:21", "BUY", 103.), ("15:15", "SELL", 110.)]:
        stamp = pd.Timestamp(f"{DAY} {at}", tz="Asia/Kolkata")
        bars.loc[stamp - pd.Timedelta(minutes=1), "signal"] = signal
        bars.loc[stamp, ["Open", "High", "Low", "Close"]] = opening
    # A touch through the line without a confirmed colour change is not an exit.
    bars.loc[f"{DAY} 09:17", "Low"] = 80.
    return bars


def test_next_open_prices_reverse_and_square_off_no_new_cutoff_entry():
    result = replay(fixture(), "NIFTY", [DAY])
    trades = result["trades"]
    assert len(trades) == 3
    assert [t["entry"] for t in trades] == [105, 100, 103]
    assert [t["exit"] for t in trades] == [100, 103, 110]
    assert [t["points"] for t in trades] == [-5, -3, 7]
    assert [t["option_direction"] for t in trades] == ["CE", "PE", "CE"]
    assert trades[0]["mae_points"] == -25
    assert trades[-1]["exit_reason"] == "SESSION_SQUARE_OFF"
    assert result["open_position"] is None


def test_no_initial_colour_entry_and_no_after_cutoff_entry():
    bars = fixture()
    bars["signal"] = None
    bars.loc[f"{DAY} 15:14", "signal"] = "BUY"
    bars.loc[f"{DAY} 15:29", "signal"] = "SELL"
    assert replay(bars, "NIFTY", [DAY])["trades"] == []


def test_truncated_future_preserves_closed_trades_and_does_not_fake_exit():
    bars = fixture()
    full = replay(bars, "NIFTY", [DAY])
    prefix = replay(bars.loc[:f"{DAY} 09:22"], "NIFTY", [DAY])
    assert prefix["trades"] == full["trades"][:2]
    assert prefix["open_position"]["entry"] == 103
    assert prefix["open_position"]["entry_at"].startswith(DAY + "T09:21")


def test_index_points_not_scaled_by_option_lots():
    one = replay(fixture(), "NIFTY", [DAY], replace(Config(), lots=1))
    three = replay(fixture(), "NIFTY", [DAY], replace(Config(), lots=3))
    assert one == three


def test_missing_daily_exit_never_carries_position_into_next_session():
    today = fixture().loc[:f"{DAY} 09:22"]
    tomorrow = fixture().iloc[:2].copy()
    tomorrow.index += pd.Timedelta(days=1)
    tomorrow["closed_at"] += pd.Timedelta(days=1)
    with pytest.raises(ValueError, match="Missing square-off"):
        replay(pd.concat([today, tomorrow]), "NIFTY", [DAY, "2026-11-28"])


def test_statistics_and_flat_session_drawdown_do_not_inherit_previous_loss():
    stats = summarize([{"points": -5}, {"points": -3}, {"points": 7}],
                      [{"points": -5}, {"points": -8}, {"points": -1}])
    assert stats["gross_index_points"] == -1
    assert stats["wins"] == 1 and stats["losses"] == 2
    assert stats["profit_factor"] == .875
    assert stats["minute_close_drawdown_points"] == 8
    assert summarize([], [{"points": -100}, {"points": -100}])["minute_close_drawdown_points"] == 0
