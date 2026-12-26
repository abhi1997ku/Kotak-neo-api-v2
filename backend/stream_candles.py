"""Build auditable index minute bars from timestamped, continuous price events.

The builder never uses wall-clock time alone to invent a closing price. A later
provider timestamp must cross the minute boundary before a bar can be emitted.
REST history remains responsible for startup fragments and stream gaps.
"""
from __future__ import annotations

from math import isfinite
from numbers import Integral, Real

import pandas as pd
from backend.market_freshness import MAX_QUOTE_AGE_SECONDS


def _aware(value: object) -> pd.Timestamp:
    """Require explicit timezone semantics; raw epoch units belong in transport."""
    if value is None or isinstance(value, (int, float, bool)):
        raise ValueError("Missing timestamp")
    stamp = pd.Timestamp(value)
    if pd.isna(stamp) or stamp.tzinfo is None:
        raise ValueError("Timestamp must be timezone aware")
    return stamp.tz_convert("UTC")


def _market_minute(stamp: pd.Timestamp) -> bool:
    local = stamp.tz_convert("Asia/Kolkata")
    return local.weekday() < 5 and "09:15" <= local.strftime("%H:%M") < "15:30"


class StreamCandles:
    """Consume ordered batches; return safe completed OHLC and repair diagnostics.

    Each event requires ``price``, timezone-aware ``provider_at``/``received_at``
    and an integer ``connection_generation``. An optional ``connected_at`` is
    the actual subscription time, not a connection-attempt or market timestamp.

    Provider-to-receipt lag is checked at arrival, so a valid buffered event
    remains usable after the worker was busy. ``healthy`` separately checks
    latest event age at ``now``. A caller must never execute historical signals
    merely because buffered historical bars were reconstructed successfully.
    """

    def __init__(self, *, max_gap_seconds: float = 10,
                 boundary_tolerance_seconds: float = 3,
                 max_tick_lag_seconds: float = MAX_QUOTE_AGE_SECONDS,
                 future_tolerance_seconds: float = 0):
        values = (max_gap_seconds, boundary_tolerance_seconds,
                  max_tick_lag_seconds, future_tolerance_seconds)
        if any(isinstance(v, bool) or not isinstance(v, Real) or not isfinite(v) or v < 0 for v in values):
            raise ValueError("Stream timing limits must be nonnegative finite numbers")
        if max_gap_seconds <= 0 or max_tick_lag_seconds <= 0 or boundary_tolerance_seconds >= 60:
            raise ValueError("Invalid stream timing limits")
        self.max_gap_seconds = float(max_gap_seconds)
        self.boundary_tolerance_seconds = float(boundary_tolerance_seconds)
        self.max_tick_lag_seconds = float(max_tick_lag_seconds)
        self.future_tolerance_seconds = float(future_tolerance_seconds)
        self._current: dict | None = None
        self._last: dict | None = None
        self._restart = True

    def ingest(self, ticks: list[dict], now: pd.Timestamp, *, connected: bool = True,
               gap: bool = False) -> dict:
        """Return candles, unique issue codes, repair start and latest event times.

        ``gap=True`` covers overflow or a known disconnect not represented by a
        generation change. Even a subsecond reconnect invalidates its minute.
        Completed bars have provider-aligned opening ``ts`` in epoch seconds,
        ``o/h/l/c``, zero index volume and ``source='stream'``.
        """
        clock = _aware(now)
        candles: list[dict] = []
        issues: list[str] = []
        invalid_minutes: set[pd.Timestamp] = set()

        def issue(reason: str, minute: pd.Timestamp | None = None) -> None:
            if reason not in issues:
                issues.append(reason)
            if minute is not None and _market_minute(minute):
                invalid_minutes.add(minute)
            if self._current is not None:
                self._current["valid"] = False
                invalid_minutes.add(self._current["minute"])

        if gap or not connected:
            issue("STREAM_GAP" if gap else "STREAM_DISCONNECTED")
            self._restart = True

        for raw in ticks:
            try:
                at = _aware(raw.get("provider_at"))
                received = _aware(raw.get("received_at"))
            except (ValueError, TypeError, OverflowError):
                issue("UNVERIFIED_STREAM_TIME")
                self._restart = True
                continue
            minute = at.floor("min")
            lag = (received - at).total_seconds()
            if lag < -self.future_tolerance_seconds or (received - clock).total_seconds() > self.future_tolerance_seconds:
                issue("FUTURE_STREAM_TIME", minute)
                self._restart = True
                continue
            if lag > self.max_tick_lag_seconds:
                issue("STALE_STREAM_EVENT", minute)
                self._restart = True
                continue
            try:
                price = raw["price"]
                generation = raw["connection_generation"]
                if isinstance(price, bool) or not isinstance(price, Real) or not isfinite(price) or price <= 0:
                    raise ValueError("Invalid price")
                if isinstance(generation, bool) or not isinstance(generation, Integral) or generation < 0:
                    raise ValueError("Invalid generation")
                connection_at = _aware(raw.get("connected_at", received))
                if connection_at > received:
                    raise ValueError("Connection marker after receipt")
            except (KeyError, ValueError, TypeError, OverflowError):
                issue("INVALID_STREAM_TICK", minute)
                self._restart = True
                continue

            previous = self._last
            if previous is not None and at <= previous["provider_at"]:
                if at == previous["provider_at"] and float(price) == previous["price"] and generation == previous["generation"]:
                    continue  # Exact adjacent duplicate: never changes OHLC or freshness.
                issue("OUT_OF_ORDER_STREAM_TICK", minute)
                self._restart = True
                continue

            same_generation = previous is not None and generation == previous["generation"]
            interval = (at - previous["provider_at"]).total_seconds() if previous else None
            continuous = bool(previous and same_generation and not self._restart and interval <= self.max_gap_seconds)
            if previous is not None and generation != previous["generation"]:
                issue("STREAM_RECONNECTED", minute)
            elif previous is not None and self._current is not None and interval > self.max_gap_seconds:
                issue("STREAM_TICK_GAP", minute)

            if self._current is not None and minute != self._current["minute"]:
                old = self._current
                end = old["minute"] + pd.Timedelta(minutes=1)
                if old["valid"] and continuous and end <= clock and minute == end:
                    candles.append({key: old[key] for key in ("ts", "o", "h", "l", "c", "v", "source")})
                else:
                    issue("INCOMPLETE_STREAM_MINUTE", old["minute"])
                self._current = None

            if _market_minute(minute):
                if self._current is None:
                    at_boundary = (at - minute).total_seconds() <= self.boundary_tolerance_seconds
                    connected_by_boundary = connection_at <= minute
                    valid = connected_by_boundary and (continuous or (at_boundary and minute not in invalid_minutes))
                    self._current = dict(minute=minute, ts=int(minute.timestamp()), o=float(price),
                                         h=float(price), l=float(price), c=float(price), v=0,
                                         source="stream", valid=valid)
                    if not valid:
                        issue("PARTIAL_STREAM_MINUTE", minute)
                else:
                    self._current["h"] = max(self._current["h"], float(price))
                    self._current["l"] = min(self._current["l"], float(price))
                    self._current["c"] = float(price)
            self._last = dict(provider_at=at, received_at=received, generation=int(generation), price=float(price))
            self._restart = False

        # A late invalid event can invalidate a candle sealed earlier in this batch.
        candles = [bar for bar in candles if pd.Timestamp(bar["ts"], unit="s", tz="UTC") not in invalid_minutes]
        latest = self._last
        healthy = bool(connected and latest and not self._restart
                       and 0 <= (clock - latest["provider_at"]).total_seconds() <= self.max_tick_lag_seconds
                       and 0 <= (clock - latest["received_at"]).total_seconds() <= self.max_tick_lag_seconds)
        if connected and latest and not healthy and "STALE_STREAM_RECEIPT" not in issues:
            issues.append("STALE_STREAM_RECEIPT")
        return dict(candles=candles, issues=issues, healthy=healthy,
                    repair_from=min(invalid_minutes).tz_convert("Asia/Kolkata").isoformat() if invalid_minutes else None,
                    last_provider_at=latest["provider_at"].isoformat() if latest else None,
                    last_received_at=latest["received_at"].isoformat() if latest else None)
