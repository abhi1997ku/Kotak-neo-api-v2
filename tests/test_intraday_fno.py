from datetime import date
import pytest
from backend.intraday_stock_mapping import eligible_fno


def test_only_unexpired_nse_stock_contracts():
    base = dict(EXCH='NSE', INSTRUMENT_NAME='FUTSTK', TRADING_SYMBOL='M&M-Nov2026-FUT', EXPIRY_DATE='11/23/2026 14:00')
    rows = [base, dict(base, TRADING_SYMBOL='OLD-Oct2026-FUT', EXPIRY_DATE='10/26/2026 14:00'),
            dict(base, INSTRUMENT_NAME='FUTIDX', TRADING_SYMBOL='NIFTY-Nov2026-FUT'),
            dict(base, EXCH='BSE', TRADING_SYMBOL='OTHER-Nov2026-FUT')]
    assert eligible_fno(rows, date(2026,11,4)) == {'M&M'}
    with pytest.raises(ValueError): eligible_fno([], date(2026,11,4))
