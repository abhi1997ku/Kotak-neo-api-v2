"""Timestamp helper retained for offline research. Paper feed service removed."""
import pandas as pd


def exchange_time(value, now):
    # SFeed wire timestamps must be plausible Unix s/ms/us/ns. Reject unknown
    # encodings rather than silently timestamping stale snapshots as new ticks.
    for unit in ('s', 'ms', 'us', 'ns'):
        try:
            result = pd.Timestamp(int(value), unit=unit, tz='UTC')
            if abs((now-result).total_seconds()) <= 5:
                return result
        except (ValueError, OverflowError, TypeError):
            pass
    return None


