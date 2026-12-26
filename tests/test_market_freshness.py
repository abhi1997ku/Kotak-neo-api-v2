"""Freshness is based on source and receipt time, never UI connection state."""
import pandas as pd
import pytest

from backend.market_freshness import assess_freshness

NOW = pd.Timestamp('2026-12-03 10:00:00', tz='Asia/Kolkata')


def test_recent_receipt_cannot_make_an_old_provider_quote_fresh():
    result = assess_freshness(NOW-pd.Timedelta(seconds=4), NOW, NOW)
    assert result['receipt_fresh'] and not result['source_fresh'] and not result['fresh']
    assert result['reason'] == 'STALE_PROVIDER_TIME'
    assert result['provider_to_receipt_seconds'] == 4
    assert not result['exchange_time_verified']


@pytest.mark.parametrize('provider,receipt,reason', [
    (None, NOW, 'INVALID_PROVIDER_TIME'),
    ('2026-12-03 10:00', NOW, 'INVALID_PROVIDER_TIME'),
    (NOW, None, 'INVALID_RECEIPT_TIME'),
    (NOW+pd.Timedelta(milliseconds=1), NOW, 'FUTURE_PROVIDER_TIME'),
    (NOW, NOW+pd.Timedelta(milliseconds=1), 'FUTURE_RECEIPT_TIME'),
])
def test_missing_naive_and_future_times_fail_closed(provider, receipt, reason):
    result = assess_freshness(provider, receipt, NOW)
    assert not result['fresh'] and result['reason'] == reason


def test_same_policy_works_across_timezones_and_custom_age_limits():
    source = NOW.tz_convert('UTC')-pd.Timedelta(seconds=2)
    assert assess_freshness(source, NOW, NOW)['fresh']
    assert not assess_freshness(source, NOW, NOW, max_age_seconds=1)['fresh']


@pytest.mark.parametrize('age', [0, -1, float('nan'), float('inf'), True])
def test_invalid_age_policy_is_not_silently_accepted(age):
    with pytest.raises(ValueError):
        assess_freshness(NOW, NOW, NOW, max_age_seconds=age)
