"""One source/receipt-age policy shared by live readers and dashboard routes."""
from __future__ import annotations

from math import isfinite
from numbers import Real

import pandas as pd

MAX_QUOTE_AGE_SECONDS = 3.0


def _timestamp(value: object) -> pd.Timestamp | None:
    if value is None or isinstance(value, (bool, int, float)):
        return None
    try:
        stamp = pd.Timestamp(value)
        return stamp if not pd.isna(stamp) and stamp.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def assess_freshness(provider_at: object, received_at: object, now: object = None,
                     max_age_seconds: float = MAX_QUOTE_AGE_SECONDS) -> dict:
    """Check both clocks; transport heartbeats never substitute for price timestamps."""
    if (isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, Real)
            or not isfinite(max_age_seconds) or max_age_seconds <= 0):
        raise ValueError("Invalid quote age limit")
    source, received = _timestamp(provider_at), _timestamp(received_at)
    clock = pd.Timestamp.now(tz="UTC") if now is None else _timestamp(now)
    source_age = (clock-source).total_seconds() if clock is not None and source is not None else None
    receipt_age = (clock-received).total_seconds() if clock is not None and received is not None else None
    lag = (received-source).total_seconds() if received is not None and source is not None else None
    source_fresh = source_age is not None and 0 <= source_age <= max_age_seconds
    receipt_fresh = receipt_age is not None and 0 <= receipt_age <= max_age_seconds
    arrival_valid = lag is not None and 0 <= lag <= max_age_seconds
    if clock is None:
        reason = "INVALID_CLOCK"
    elif source is None:
        reason = "INVALID_PROVIDER_TIME"
    elif received is None:
        reason = "INVALID_RECEIPT_TIME"
    elif receipt_age < 0:
        reason = "FUTURE_RECEIPT_TIME"
    elif source_age < 0 or lag < 0:
        reason = "FUTURE_PROVIDER_TIME"
    elif not source_fresh or not arrival_valid:
        reason = "STALE_PROVIDER_TIME"
    elif not receipt_fresh:
        reason = "STALE_RECEIPT_TIME"
    else:
        reason = "FRESH"
    return dict(provider_age_seconds=source_age, receipt_age_seconds=receipt_age,
                provider_to_receipt_seconds=lag, provider_time_verified=source is not None,
                exchange_time_verified=False, source_fresh=source_fresh,
                receipt_fresh=receipt_fresh, fresh=bool(source_fresh and receipt_fresh and arrival_valid),
                reason=reason, max_age_seconds=float(max_age_seconds))
