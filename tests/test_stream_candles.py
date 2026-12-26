"""Stream OHLC requires verified timestamp continuity, never a clock-only close."""
from copy import deepcopy

import pandas as pd
import pytest

from backend.stream_candles import StreamCandles


START = pd.Timestamp("2026-11-27 09:15", tz="Asia/Kolkata")


def tick(seconds, price=100, generation=1, lag=.1, connected_at=START):
    at = START + pd.Timedelta(seconds=seconds)
    return dict(price=price, provider_at=at.isoformat(), received_at=(at + pd.Timedelta(seconds=lag)).isoformat(),
                connection_generation=generation, connected_at=connected_at.isoformat())


def minute(start=0, generation=1):
    return [tick(seconds, 100 + (seconds % 7), generation) for seconds in range(start, start + 60, 5)]


def test_continuous_events_make_exact_provider_minute_ohlc_only_after_watermark():
    builder = StreamCandles()
    events = minute()
    original = deepcopy(events)
    partial = builder.ingest(events, START + pd.Timedelta(seconds=59))
    assert partial["candles"] == []
    assert builder.ingest([], START + pd.Timedelta(minutes=1))["candles"] == []
    complete = builder.ingest([tick(60, 999)], START + pd.Timedelta(seconds=60.2))
    bar = complete["candles"][0]
    assert bar == dict(ts=int(START.timestamp()), o=100., h=106., l=100., c=106., v=0, source="stream")
    assert complete["healthy"] is True
    assert events == original


def test_provider_time_not_receipt_assigns_bucket_and_buffer_age_does_not_reject_history():
    builder = StreamCandles()
    events = minute() + [tick(59.9, 200, lag=.2), tick(60, 101, lag=.2)]
    result = builder.ingest(events, START + pd.Timedelta(minutes=3))
    assert result["candles"][0]["c"] == 200
    assert result["candles"][0]["h"] == 200
    assert result["healthy"] is False
    assert "STALE_STREAM_RECEIPT" in result["issues"]


def test_midminute_start_skips_partial_then_resumes_complete_minutes():
    builder = StreamCandles()
    result = builder.ingest(minute()[4:] + minute(60) + [tick(120)], START + pd.Timedelta(seconds=120.2))
    assert [bar["ts"] for bar in result["candles"]] == [int((START + pd.Timedelta(minutes=1)).timestamp())]
    assert "PARTIAL_STREAM_MINUTE" in result["issues"]
    assert result["repair_from"] == START.isoformat()


@pytest.mark.parametrize("connection_offset,expected", [(-1, 1), (2, 0)])
def test_first_tick_tolerance_requires_subscription_before_minute_start(connection_offset, expected):
    connected = START + pd.Timedelta(seconds=connection_offset)
    events = [tick(s, connected_at=connected) for s in [2, *range(5, 61, 5)]]
    result = StreamCandles().ingest(events, START + pd.Timedelta(seconds=60.2))
    assert len(result["candles"]) == expected


def test_pre_subscription_snapshot_cannot_prove_opening_minute_coverage():
    connected = START + pd.Timedelta(seconds=2)
    events = [tick(-1, lag=3, connected_at=connected)]
    events += [tick(s, connected_at=connected) for s in [2, *range(5, 61, 5)]]
    assert StreamCandles().ingest(events, START + pd.Timedelta(seconds=60.2))["candles"] == []


def test_subsecond_reconnect_invalidates_affected_minute():
    builder = StreamCandles()
    builder.ingest(minute()[:6], START + pd.Timedelta(seconds=25.2))
    result = builder.ingest([tick(25.5, generation=2)] + [tick(s, generation=2) for s in range(30, 121, 5)],
                            START + pd.Timedelta(seconds=120.2))
    assert "STREAM_RECONNECTED" in result["issues"]
    assert [bar["ts"] for bar in result["candles"]] == [int((START + pd.Timedelta(minutes=1)).timestamp())]


def test_tick_gap_never_fills_missing_minutes_or_fabricates_close():
    builder = StreamCandles()
    events = minute()[:4] + minute(120) + [tick(180)]
    result = builder.ingest(events, START + pd.Timedelta(seconds=180.2))
    assert "STREAM_TICK_GAP" in result["issues"]
    assert result["candles"] == []  # Recovery bucket is affected; next full minute can resume.


@pytest.mark.parametrize("change,reason", [
    ({"provider_at": None}, "UNVERIFIED_STREAM_TIME"),
    ({"provider_at": "2026-11-27 09:15:30"}, "UNVERIFIED_STREAM_TIME"),
    ({"price": float("nan")}, "INVALID_STREAM_TICK"),
    ({"price": -1}, "INVALID_STREAM_TICK"),
    ({"connection_generation": True}, "INVALID_STREAM_TICK"),
])
def test_bad_frame_invalidates_minute_without_poisoning_ohlc(change, reason):
    builder = StreamCandles()
    events = minute()[:6]
    bad = tick(30)
    bad.update(change)
    result = builder.ingest(events + [bad] + minute()[7:] + [tick(60)], START + pd.Timedelta(seconds=60.2))
    assert result["candles"] == []
    assert reason in result["issues"]


@pytest.mark.parametrize("lag,reason", [(4, "STALE_STREAM_EVENT"), (-1, "FUTURE_STREAM_TIME")])
def test_timestamp_age_validates_provider_to_receipt(lag, reason):
    result = StreamCandles().ingest([tick(0, lag=lag)], START + pd.Timedelta(seconds=5))
    assert reason in result["issues"]
    assert result["last_provider_at"] is None


def test_future_received_time_is_rejected_even_with_valid_provider_lag():
    result = StreamCandles().ingest([tick(0)], START)
    assert "FUTURE_STREAM_TIME" in result["issues"]


def test_duplicates_are_idempotent_but_conflicting_or_late_ticks_require_repair():
    ticks = minute()
    duplicate = StreamCandles().ingest(ticks[:1] + ticks + [tick(60)], START + pd.Timedelta(seconds=60.2))
    assert len(duplicate["candles"]) == 1
    late = StreamCandles().ingest(ticks + [tick(60), tick(59, 200)], START + pd.Timedelta(seconds=60.2))
    assert late["candles"] == []
    assert "OUT_OF_ORDER_STREAM_TICK" in late["issues"]
    conflicting = StreamCandles().ingest([tick(0), tick(0, 200)], START + pd.Timedelta(seconds=.2))
    assert "OUT_OF_ORDER_STREAM_TICK" in conflicting["issues"]


def test_explicit_gap_and_disconnect_invalidate_current_minute():
    for kwargs in ({"gap": True}, {"connected": False}):
        builder = StreamCandles()
        builder.ingest(minute(), START + pd.Timedelta(seconds=55.2))
        result = builder.ingest([tick(60)], START + pd.Timedelta(seconds=60.2), **kwargs)
        assert result["candles"] == []
        assert result["issues"]


def test_session_end_watermark_seals_last_minute_without_extra_bar():
    start = int((pd.Timestamp("2026-11-27 15:29", tz="Asia/Kolkata") - START).total_seconds())
    builder = StreamCandles()
    result = builder.ingest(minute(start) + [tick(start + 60)], START + pd.Timedelta(seconds=start + 60.2))
    assert len(result["candles"]) == 1
    assert result["candles"][0]["ts"] == int((START + pd.Timedelta(seconds=start)).timestamp())
    assert builder.ingest([tick(start + 65)], START + pd.Timedelta(seconds=start + 65.2))["candles"] == []


def test_prefix_invariance_and_no_future_tick_inclusion():
    events = minute() + minute(60) + [tick(120)]
    full = StreamCandles().ingest(events, START + pd.Timedelta(seconds=120.2))
    builder = StreamCandles()
    first = builder.ingest(events[:13], START + pd.Timedelta(seconds=60.2))
    second = builder.ingest(events[13:], START + pd.Timedelta(seconds=120.2))
    assert first["candles"] + second["candles"] == full["candles"]


@pytest.mark.parametrize("kwargs", [{"max_gap_seconds": 0}, {"max_tick_lag_seconds": -1},
                                     {"boundary_tolerance_seconds": 60}, {"future_tolerance_seconds": float("nan")}])
def test_invalid_limits_rejected(kwargs):
    with pytest.raises(ValueError):
        StreamCandles(**kwargs)
