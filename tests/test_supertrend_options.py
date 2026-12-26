"""Contract selection and paper execution reject unsupported prices or depth."""
from copy import deepcopy
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from backend.supertrend_options import PaperFillError, entry_limit, paper_fill, resolve_option

NOW = datetime(2026, 11, 26, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


def instrument(index="NIFTY", strike=25000, side="CE", expiry="11/26/2026 14:00", token="123", lot="65"):
    return {"EXCH": "NSE", "INSTRUMENT_NAME": "OPTIDX", "UNDERLYING_SCRIP_NAME": index,
            "OPTION_TYPE": side, "EXPIRY_DATE": expiry, "STRIKE_PRICE": str(strike),
            "SECURITY_ID": token, "TRADING_SYMBOL": f"{index}-{expiry}-{strike}-{side}", "LOT_UNITS": lot}


def quote():
    levels = [
        {"buy": {"price": "99.00", "quantity": "30.00"}, "sell": {"price": "100.00", "quantity": "30.00"}},
        {"buy": {"price": "98.50", "quantity": "60.00"}, "sell": {"price": "101.00", "quantity": "60.00"}},
        {"buy": {"price": "98.00", "quantity": "90.00"}, "sell": {"price": "102.00", "quantity": "90.00"}},
    ]
    data = {"live_price": 1, "market_depth": {"NFO_123": {"depth": levels}}}
    return {"data": {"NFO_123": data},
            "received_at": (NOW - timedelta(seconds=1)).isoformat(), "timestamp_verified": False,
            "stream_event": {"mode": "quote", "instrument": "NFO:123",
                             "timestamp": int((NOW - timedelta(seconds=1.1)).timestamp() * 1000),
                             "data": data}}


def test_selects_today_expiry_exact_underlying_and_master_lot_units():
    rows = [instrument(), instrument(index="BANKNIFTY", strike=25000, token="456", lot="30"),
            instrument(strike=24950, expiry="11/25/2026 14:00", token="100"),
            instrument(strike=25010, expiry="12/01/2026 14:00", token="200")]
    selected = resolve_option(rows, "NIFTY", "CE", 25010, NOW)
    assert selected["code"] == "NFO_123"
    assert selected["expiry"] == "2026-11-26"
    assert selected["quantity"] == 195 and selected["lot_size"] == 65
    bank = resolve_option(rows, "BANKNIFTY", "CE", 25010, NOW, lots=2)
    assert bank["quantity"] == 60 and bank["code"] == "NFO_456"


def test_midpoint_tie_is_lower_strike_and_requested_type():
    rows = [instrument(strike=25050, side="PE", token="456"), instrument(side="PE"), instrument()]
    assert resolve_option(rows, "NIFTY", "PE", 25025, NOW)["strike"] == 25000
    assert resolve_option(list(reversed(rows)), "NIFTY", "PE", 25025, NOW)["strike"] == 25000


@pytest.mark.parametrize("field,value", [("LOT_UNITS", 0), ("LOT_UNITS", 2.5), ("SECURITY_ID", "bad")])
def test_invalid_chosen_contract_cannot_fall_back_to_another_expiry(field, value):
    row = instrument()
    row[field] = value
    with pytest.raises(PaperFillError, match="INVALID_INSTRUMENT_MASTER"):
        resolve_option([row, instrument(expiry="12/01/2026 14:00")], "NIFTY", "CE", 25000, NOW)


def test_ambiguous_contracts_and_expired_only_are_rejected():
    with pytest.raises(PaperFillError, match="INVALID_INSTRUMENT_MASTER"):
        resolve_option([instrument(), instrument(token="456")], "NIFTY", "CE", 25000, NOW)
    with pytest.raises(PaperFillError, match="NO_UNEXPIRED_OPTION"):
        resolve_option([instrument(expiry="11/25/2026 14:00")], "NIFTY", "CE", 25000, NOW)


@pytest.mark.parametrize("spot,lots", [(float("nan"), 3), (25000, True), (25000, 1.5), (-1, 3)])
def test_invalid_selection_input(spot, lots):
    with pytest.raises(PaperFillError, match="INVALID_OPTION_REQUEST"):
        resolve_option([instrument()], "NIFTY", "CE", spot, NOW, lots)


@pytest.mark.parametrize("side,price", [("BUY", 100.75), ("SELL", 98.625)])
def test_fill_sweeps_visible_units_and_does_not_mutate_snapshot(side, price):
    snapshot = quote()
    before = deepcopy(snapshot)
    fill = paper_fill("NFO_123", snapshot, side, 120, NOW, .2)
    expected = (30 * (100 if side == "BUY" else 99) + 60 * (101 if side == "BUY" else 98.5)
                + 30 * (102 if side == "BUY" else 98)) / 120
    assert fill["price"] == pytest.approx(expected)
    assert sum(level["quantity"] for level in fill["levels"]) == 120
    assert len(fill["levels"]) == 3 and not fill["timestamp_verified"]
    assert fill["market_time_verified"] and fill["provider_time_verified"]
    assert fill["exchange_time_verified"] is False
    assert fill["market_time_kind"] == "provider_event"
    assert fill["market_data_age_seconds"] == pytest.approx(1.1)
    assert snapshot == before


def test_insufficient_depth_and_ltp_only_do_not_fill():
    with pytest.raises(PaperFillError, match="INSUFFICIENT_OPTION_DEPTH"):
        paper_fill("NFO_123", quote(), "BUY", 181, NOW, .2)
    snapshot = quote()
    snapshot["data"]["NFO_123"].pop("market_depth")
    with pytest.raises(PaperFillError, match="INVALID_OPTION_DEPTH"):
        paper_fill("NFO_123", snapshot, "BUY", 1, NOW, .2)


@pytest.mark.parametrize("age,duration,reason", [(4, .2, "STALE_OPTION_QUOTE"), (-1, .2, "STALE_OPTION_QUOTE"),
                                               (1, 3.01, "SLOW_QUOTE_RESPONSE")])
def test_stale_future_and_slow_snapshots_rejected(age, duration, reason):
    snapshot = quote()
    snapshot["received_at"] = (NOW - timedelta(seconds=age)).isoformat()
    with pytest.raises(PaperFillError, match=reason):
        paper_fill("NFO_123", snapshot, "BUY", 30, NOW, duration)


@pytest.mark.parametrize("field,value", [("price", "nan"), ("price", "-1"), ("price", "0"),
                                         ("quantity", "0.5"), ("quantity", "-1"), ("quantity", "1e50")])
def test_invalid_book_numbers_rejected(field, value):
    snapshot = quote()
    snapshot["data"]["NFO_123"]["market_depth"]["NFO_123"]["depth"][0]["sell"][field] = value
    with pytest.raises(PaperFillError, match="INVALID_OPTION_DEPTH"):
        paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2)


def test_crossed_duplicated_and_unordered_depth_rejected():
    for kind in ("crossed", "duplicate", "unordered"):
        snapshot = quote()
        levels = snapshot["data"]["NFO_123"]["market_depth"]["NFO_123"]["depth"]
        if kind == "crossed":
            levels[0]["buy"]["price"] = "101"
        elif kind == "duplicate":
            levels[1]["sell"]["price"] = levels[0]["sell"]["price"]
        else:
            levels.reverse()
        with pytest.raises(PaperFillError, match="INVALID_OPTION_DEPTH"):
            paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2)


def test_empty_trailing_levels_are_ignored_but_units_not_invented():
    snapshot = quote()
    levels = snapshot["data"]["NFO_123"]["market_depth"]["NFO_123"]["depth"]
    levels.append({side: {"price": "0", "quantity": "0"} for side in ("buy", "sell")})
    assert paper_fill("NFO_123", snapshot, "SELL", 180, NOW, .2)["quantity"] == 180


@pytest.mark.parametrize("quantity", [0, -1, 1.5, True, float("inf")])
def test_invalid_requested_quantity(quantity):
    with pytest.raises(PaperFillError, match="INVALID_FILL_REQUEST"):
        paper_fill("NFO_123", quote(), "BUY", quantity, NOW, .2)


def test_timestamp_must_be_timezone_aware():
    snapshot = quote()
    snapshot["received_at"] = "2026-11-26T10:00:00"
    with pytest.raises(PaperFillError, match="UNVERIFIED_QUOTE_RECEIPT"):
        paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2)


def test_unstamped_rest_depth_rejected_even_when_just_received():
    snapshot = quote()
    snapshot.pop("stream_event")
    snapshot["received_at"] = NOW.isoformat()
    with pytest.raises(PaperFillError, match="UNVERIFIED_OPTION_QUOTE_TIME"):
        paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .01)
    diagnostic = paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .01, require_market_timestamp=False)
    assert not diagnostic["market_time_verified"]
    assert not diagnostic["provider_time_verified"]
    assert diagnostic["market_data_at"] is None


@pytest.mark.parametrize("value", [True, False, "bad", "nan", float("inf"),
                                  1795667400, 1795667400000000, 1795667400000.5])
def test_provider_time_rejects_invalid_and_wrong_units(value):
    snapshot = quote()
    snapshot["stream_event"]["timestamp"] = value
    with pytest.raises(PaperFillError, match="INVALID_OPTION_QUOTE_TIME"):
        paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2)


@pytest.mark.parametrize("age,reason", [(3.001, "STALE_OPTION_MARKET_DATA"),
                                      (-.501, "FUTURE_OPTION_QUOTE_TIME")])
def test_recent_receipt_cannot_bless_old_or_future_provider_data(age, reason):
    snapshot = quote()
    snapshot["received_at"] = NOW.isoformat()
    snapshot["stream_event"]["timestamp"] = int((NOW - timedelta(seconds=age)).timestamp() * 1000)
    with pytest.raises(PaperFillError, match=reason):
        paper_fill("NFO_123", snapshot, "SELL", 30, NOW, .2)


def test_small_clock_skew_tolerance_and_provider_after_receipt_rejection():
    snapshot = quote()
    snapshot["received_at"] = NOW.isoformat()
    snapshot["stream_event"]["timestamp"] = int((NOW + timedelta(seconds=.5)).timestamp() * 1000)
    assert paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2)["market_data_age_seconds"] == -.5
    with pytest.raises(PaperFillError, match="FUTURE_OPTION_QUOTE_TIME"):
        paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2, max_future_seconds=0)
    snapshot["received_at"] = (NOW - timedelta(seconds=1)).isoformat()
    snapshot["stream_event"]["timestamp"] = int(NOW.timestamp() * 1000)
    with pytest.raises(PaperFillError, match="FUTURE_OPTION_QUOTE_TIME"):
        paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2)


@pytest.mark.parametrize("kind", ["ltp", "other_contract", "other_segment", "different_depth", "different_payload"])
def test_timestamp_must_belong_to_the_same_quote_depth_frame(kind):
    snapshot = quote()
    if kind == "ltp":
        snapshot["stream_event"]["mode"] = "ltp"
    elif kind == "other_contract":
        snapshot["stream_event"]["instrument"] = "124"
    elif kind == "other_segment":
        snapshot["stream_event"]["instrument"] = "NSE:123"
    else:
        snapshot["stream_event"]["data"] = deepcopy(snapshot["data"]["NFO_123"])
        if kind == "different_depth":
            snapshot["stream_event"]["data"]["market_depth"]["NFO_123"]["depth"][0]["sell"]["price"] = "101"
        else:
            snapshot["stream_event"]["data"]["live_price"] = 99
    with pytest.raises(PaperFillError, match="INVALID_OPTION_QUOTE_PROVENANCE"):
        paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2)


def test_last_trade_time_or_separate_stream_timestamp_never_qualifies_rest_depth():
    snapshot = quote()
    snapshot.pop("stream_event")
    snapshot["data"]["NFO_123"].update(last_trade_time=NOW.isoformat(), timestamp=NOW.timestamp() * 1000)
    snapshot.update(timestamp=NOW.timestamp() * 1000, provider_time_verified=True, timestamp_verified=True)
    with pytest.raises(PaperFillError, match="UNVERIFIED_OPTION_QUOTE_TIME"):
        paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2)


def test_numeric_instrument_and_missing_timestamp():
    snapshot = quote()
    snapshot["stream_event"]["instrument"] = "123"
    assert paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2)["market_time_verified"]
    snapshot["stream_event"].pop("timestamp")
    with pytest.raises(PaperFillError, match="UNVERIFIED_OPTION_QUOTE_TIME"):
        paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2)


@pytest.mark.parametrize("ltp,offset,tick,expected", [
    (100, 10, .05, 90), (1000, 30, .05, 970), (100.1, 10, .05, 90.1),
    (100.14, 10, .05, 90.1), (100.11, 30, .1, 70.1), (10.06, 10, .05, .05),
])
def test_entry_limit_subtracts_discount_and_rounds_down_without_binary_tick_loss(ltp, offset, tick, expected):
    assert entry_limit(ltp, offset, tick) == expected


@pytest.mark.parametrize("ltp,offset,tick", [
    (10, 10, .05), (9, 10, .05), (10.01, 10, .05), (100, 0, .05),
    (100, -10, .05), (True, 10, .05), (100, True, .05),
    (100, 10, 0), (100, 10, -1), (100, 10, True),
    (float('nan'), 10, .05), (100, float('inf'), .05), (100, 10, float('inf')),
])
def test_entry_limit_rejects_invalid_or_nonpositive_prices(ltp, offset, tick):
    with pytest.raises(PaperFillError, match="INVALID_LIMIT_PRICE"):
        entry_limit(ltp, offset, tick)


def test_buy_limit_sweeps_only_eligible_asks_and_allows_price_improvement():
    result = paper_fill("NFO_123", quote(), "BUY", 60, NOW, .2, limit_price=101)
    assert result['order_type'] == 'LIMIT' and result['limit_price'] == 101
    assert result['price'] == 100.5
    assert result['levels'] == [{'price': 100., 'quantity': 30}, {'price': 101., 'quantity': 30}]
    assert all(level['price'] <= result['limit_price'] for level in result['levels'])


def test_ltp_below_limit_cannot_fill_above_limit_asks():
    snapshot = quote()  # LTP is 1, but the lowest displayed ask is 100.
    with pytest.raises(PaperFillError, match="WAITING_LIMIT_PRICE"):
        paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2, limit_price=99.95)


def test_depth_above_limit_does_not_complete_a_partial_entry():
    snapshot = quote()
    before = deepcopy(snapshot)
    with pytest.raises(PaperFillError, match="INSUFFICIENT_LIMIT_DEPTH"):
        paper_fill("NFO_123", snapshot, "BUY", 91, NOW, .2, limit_price=101)
    assert snapshot == before
    exact = paper_fill("NFO_123", snapshot, "BUY", 90, NOW, .2, limit_price=101)
    assert exact['quantity'] == 90 and len(exact['levels']) == 2


@pytest.mark.parametrize("value", [0, -1, True, float('nan'), float('inf'), 'bad'])
def test_fill_rejects_invalid_limit(value):
    with pytest.raises(PaperFillError, match="INVALID_LIMIT_PRICE"):
        paper_fill("NFO_123", quote(), "BUY", 30, NOW, .2, limit_price=value)


def test_sell_exit_remains_market_and_cannot_receive_entry_limit():
    result = paper_fill("NFO_123", quote(), "SELL", 120, NOW, .2)
    assert result['order_type'] == 'MARKET' and result['limit_price'] is None
    assert result['price'] == pytest.approx(98.5)
    with pytest.raises(PaperFillError, match='INVALID_FILL_REQUEST'):
        paper_fill("NFO_123", quote(), "SELL", 120, NOW, .2, limit_price=99)


def test_fill_preserves_independent_transport_timing_evidence():
    snapshot = quote()
    snapshot['request_timing'] = dict(queue_seconds=4, rate_limit_seconds=.1,
                                      http_seconds=.2, decode_seconds=.001, total_seconds=4.301)
    result = paper_fill("NFO_123", snapshot, "BUY", 30, NOW, .2, limit_price=100)
    assert result['request_timing'] == snapshot['request_timing']
    assert result['roundtrip_seconds'] == .2
    snapshot['request_timing']['http_seconds'] = 10
    assert result['request_timing']['http_seconds'] == .2


def test_exact_limit_fill_cannot_exceed_limit_from_float_roundoff():
    snapshot = quote()
    snapshot['data']['NFO_123']['market_depth']['NFO_123']['depth'] = [
        {'buy': {'price': '.05', 'quantity': '3'},
         'sell': {'price': '.05', 'quantity': '3'}}]
    result = paper_fill('NFO_123', snapshot, 'BUY', 3, NOW, .2, limit_price=.05)
    assert result['price'] == result['limit_price'] == .05


@pytest.mark.parametrize('condition,reason', [
    ('stale_receipt', 'STALE_OPTION_QUOTE'),
    ('stale_provider', 'STALE_OPTION_MARKET_DATA'),
    ('missing_provider', 'UNVERIFIED_OPTION_QUOTE_TIME'),
])
def test_buy_limit_never_bypasses_depth_freshness(condition, reason):
    snapshot = quote()
    if condition == 'stale_receipt':
        snapshot['received_at'] = (NOW - timedelta(seconds=4)).isoformat()
    elif condition == 'stale_provider':
        snapshot['stream_event']['timestamp'] = int((NOW - timedelta(seconds=4)).timestamp() * 1000)
    else:
        snapshot.pop('stream_event')
    with pytest.raises(PaperFillError, match=reason):
        paper_fill('NFO_123', snapshot, 'BUY', 30, NOW, .2, limit_price=100)
