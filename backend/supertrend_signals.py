"""Closed-minute Supertrend colour changes, independent of strategy trade labels.

Formula: https://www.tradingview.com/pine-script-reference/v6/#fun_ta.supertrend
ATR is Wilder RMA seeded with the mean of the first ``atr_length`` true ranges.
Keep the same historical prefix between calls: reseeding ATR from a moving
window can change the line. Session boundaries do not reset the indicator.
"""
from __future__ import annotations

from math import isfinite, isnan
from numbers import Integral, Real

import pandas as pd


def _closed_bars(bars: pd.DataFrame, now: pd.Timestamp, timeframe_minutes: int = 1) -> pd.DataFrame:
    """Validate completed OHLC bars, excluding any incomplete/future row first."""
    clock = pd.Timestamp(now)
    if pd.isna(clock) or clock.tzinfo is None:
        raise ValueError("now must be a timezone-aware timestamp")
    if not isinstance(bars.index, pd.DatetimeIndex) or bars.index.tz is None:
        raise ValueError("Bars require a timezone-aware DatetimeIndex")
    if bars.index.hasnans:
        raise ValueError("Missing bar timestamp")
    columns = ["Open", "High", "Low", "Close"]
    if not set(columns).issubset(bars.columns) or not bars.columns.is_unique:
        raise ValueError("Bars require unique Open, High, Low and Close columns")
    closed = bars.loc[bars.index + pd.Timedelta(minutes=timeframe_minutes) <= clock, columns].copy()
    if not closed.index.is_unique or not closed.index.is_monotonic_increasing:
        raise ValueError("Completed bars must have unique chronological timestamps")
    if not (closed.index == closed.index.floor("min")).all():
        raise ValueError("Bar timestamps must identify the start of a minute")
    for row in closed.itertuples(index=False, name=None):
        if any(isinstance(v, bool) or not isinstance(v, Real) or not isfinite(v) or v <= 0 for v in row):
            raise ValueError("Completed OHLC prices must be positive finite numbers")
        opening, high, low, close = row
        if not low <= min(opening, close) <= max(opening, close) <= high:
            raise ValueError("Inconsistent completed OHLC prices")
    return closed.astype(float)


def supertrend(
    bars: pd.DataFrame,
    now: pd.Timestamp,
    *,
    atr_length: int = 10,
    multiplier: float = 3.2,
    timeframe_minutes: int = 1,
) -> pd.DataFrame:
    """Calculate the Pine Supertrend line and closed-bar colour-change signals.

    Input index is the bar opening time. Only bars closed by ``now`` are
    returned. The output retains OHLC and adds ``atr``, ``line``, ``direction``
    (-1 green/up, +1 red/down), ``color``, ``signal`` (BUY/SELL or None), and
    ``closed_at``. Before ATR is seeded, line/direction are NaN and no signal
    exists. The first valid direction is initialization, never an entry.

    BUY means a red-to-green line change; SELL means green-to-red. Consumers
    decide whether those changes open CE/PE or close an option. This function
    contains no VWAP, confluence, stop/target or session-entry filters and never
    fills orders. The caller must verify historical coverage and ignore already
    consumed signals. Overnight gaps contribute to true range, without reset.
    """
    if isinstance(atr_length, bool) or not isinstance(atr_length, Integral) or atr_length < 1:
        raise ValueError("atr_length must be a positive integer")
    if isinstance(multiplier, bool) or not isinstance(multiplier, Real) or not isfinite(multiplier) or multiplier <= 0:
        raise ValueError("multiplier must be positive and finite")
    if isinstance(timeframe_minutes, bool) or not isinstance(timeframe_minutes, Integral) or timeframe_minutes < 1:
        raise ValueError("timeframe_minutes must be a positive integer")
    result = _closed_bars(bars, now, timeframe_minutes)
    count = len(result)
    atr_values = [float("nan")] * count
    lines = [float("nan")] * count
    directions = [float("nan")] * count
    colors: list[str | None] = [None] * count
    signals: list[str | None] = [None] * count
    ranges: list[float] = []
    prev_close = prev_atr = prev_line = float("nan")
    prev_lower = prev_upper = 0.0  # Pine nz(band[1]).
    previous_ready_direction: int | None = None
    alpha = 1.0 / atr_length
    for i, (_, high, low, close) in enumerate(result.itertuples(index=False, name=None)):
        tr = high - low if isnan(prev_close) else max(high - low, abs(high - prev_close), abs(low - prev_close))
        ranges.append(tr)
        atr = (sum(ranges) / atr_length if i == atr_length - 1 else
               alpha * tr + (1.0 - alpha) * prev_atr if i >= atr_length else float("nan"))
        basic_upper, basic_lower = (high + low) / 2 + multiplier * atr, (high + low) / 2 - multiplier * atr
        # Strict comparisons and previous close match TradingView's recurrence.
        lower = basic_lower if basic_lower > prev_lower or prev_close < prev_lower else prev_lower
        upper = basic_upper if basic_upper < prev_upper or prev_close > prev_upper else prev_upper
        if isnan(prev_atr):
            direction = 1
        elif prev_line == prev_upper:
            direction = -1 if close > upper else 1
        else:
            direction = 1 if close < lower else -1
        line = lower if direction == -1 else upper
        if not isnan(atr):
            atr_values[i], lines[i], directions[i] = atr, line, direction
            colors[i] = "GREEN" if direction == -1 else "RED"
            if previous_ready_direction is not None and direction != previous_ready_direction:
                signals[i] = "BUY" if direction == -1 else "SELL"
            previous_ready_direction = direction
        prev_close, prev_atr, prev_line = close, atr, line
        prev_lower = 0.0 if isnan(lower) else lower
        prev_upper = 0.0 if isnan(upper) else upper
    result["atr"], result["line"], result["direction"] = atr_values, lines, directions
    # Explicit object dtype preserves None and keeps prefix schemas identical
    # across pandas versions, even before the first colour/flip is available.
    result["color"] = pd.Series(colors, index=result.index, dtype=object)
    result["signal"] = pd.Series(signals, index=result.index, dtype=object)
    result["closed_at"] = result.index + pd.Timedelta(minutes=timeframe_minutes)
    return result
