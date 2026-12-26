"""Pure INDstocks contract selection and depth-based paper-fill estimates.

There are no broker or network calls here. Fills require recent local receipt;
strict mode also requires a recent provider timestamp on the same depth frame.
Receipt-only paper estimates remain explicitly unverified at source. A provider
event time is not an exchange timestamp. Prices exclude extra slippage and fees
and must not be represented as exchange executions.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, DecimalException, ROUND_FLOOR
import math
from typing import Any, Literal, Mapping, Sequence
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class PaperFillError(ValueError):
    """A stable reason code for a rejected simulated fill or contract choice."""

    def __init__(self, reason: str):
        self.reason = reason
        self.reason_code = reason
        super().__init__(reason)


def _number(value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError("Boolean is not a price or quantity")
    result = float(str(value).replace(",", ""))
    if not math.isfinite(result):
        raise ValueError("Nonfinite value")
    return result


def _quantity(value: Any, *, allow_zero: bool = False) -> int:
    number = _number(value)
    if not number.is_integer() or number < (0 if allow_zero else 1) or number > 2_147_483_647:
        raise ValueError("Invalid contract-unit quantity")
    return int(number)


def _aware(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timezone-aware timestamp required")
    return value


def entry_limit(ltp: float, offset: float, tick_size: float = 0.05) -> float:
    """Freeze a buy limit below the anchor LTP, rounded down to a price tick.

    The caller captures a fresh option LTP once when planning the entry and
    persists the returned price. This helper does not follow later LTP changes.
    Decimal arithmetic avoids rounding an exact tick down because of binary
    floating-point subtraction, and never raises the limit above LTP-offset.
    """
    try:
        values = (ltp, offset, tick_size)
        if any(_number(value) <= 0 for value in values):
            raise ValueError("LTP, offset and tick must be positive")
        anchor, discount, tick = (Decimal(str(value).replace(",", "")) for value in values)
        price = ((anchor - discount) / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
        result = float(price)
        if not math.isfinite(result) or result <= 0:
            raise ValueError("Nonpositive limit")
        return result
    except (TypeError, ValueError, OverflowError, DecimalException):
        raise PaperFillError("INVALID_LIMIT_PRICE") from None


def resolve_option(
    rows: Sequence[Mapping[str, Any]], index: str, option_type: Literal["CE", "PE"],
    spot: float, now: datetime, lots: int = 3, *, itm_offset: int | None = None,
    skip_same_day: bool = False, monthly_only: bool = False,
) -> dict[str, Any]:
    """Select nearest-expiry ATM or nth strictly ITM strike from the master.

    Expiry today is eligible by default. An exact midpoint chooses the lower strike. The
    caller must verify that the instrument master is current before calling.
    Ambiguous contracts for the same chosen strike/expiry are rejected.
    """
    if index not in {"NIFTY", "BANKNIFTY"} or option_type not in {"CE", "PE"}:
        raise PaperFillError("INVALID_OPTION_REQUEST")
    try:
        today = _aware(now).astimezone(IST).date()
        spot, lots = _number(spot), _quantity(lots)
        if spot <= 0:
            raise ValueError("Invalid underlying price")
    except (ValueError, TypeError, OverflowError):
        raise PaperFillError("INVALID_OPTION_REQUEST") from None
    candidates = []
    for row in rows:
        if (row.get("EXCH") != "NSE" or row.get("INSTRUMENT_NAME") != "OPTIDX"
                or row.get("UNDERLYING_SCRIP_NAME") != index or row.get("OPTION_TYPE") != option_type):
            continue
        try:
            expiry = datetime.strptime(str(row["EXPIRY_DATE"]), "%m/%d/%Y %H:%M").date()
            strike = _number(row["STRIKE_PRICE"])
            if strike <= 0:
                raise ValueError("Invalid strike")
        except (KeyError, ValueError, TypeError, OverflowError):
            raise PaperFillError("INVALID_INSTRUMENT_MASTER") from None
        if expiry >= today:
            candidates.append((expiry, strike, row))
    if monthly_only:
        last_expiries = {}
        for expiry, _, _ in candidates:
            month = (expiry.year, expiry.month)
            last_expiries[month] = max(expiry, last_expiries.get(month, expiry))
        candidates = [candidate for candidate in candidates if candidate[0] in last_expiries.values()]
    if skip_same_day:
        candidates = [candidate for candidate in candidates if candidate[0] > today]
    if not candidates:
        raise PaperFillError("NO_UNEXPIRED_OPTION")
    nearest = min(expiry for expiry, _, _ in candidates)
    strikes = {strike for expiry, strike, _ in candidates if expiry == nearest}
    if itm_offset is None:
        strike = min(strikes, key=lambda strike: (abs(strike - spot), strike))
    else:
        try:
            offset = _quantity(itm_offset)
        except (ValueError, TypeError, OverflowError):
            raise PaperFillError("INVALID_OPTION_REQUEST") from None
        itm = sorted((strike for strike in strikes if
                      (strike < spot if option_type == "CE" else strike > spot)),
                     key=lambda strike: abs(strike - spot))
        if len(itm) < offset:
            raise PaperFillError("INSUFFICIENT_ITM_STRIKES")
        strike = itm[offset - 1]
    matches = [row for expiry, value, row in candidates if expiry == nearest and value == strike]
    try:
        identities = {(str(row["SECURITY_ID"]), str(row["TRADING_SYMBOL"]), _quantity(row["LOT_UNITS"]))
                      for row in matches}
        if len(identities) != 1:
            raise ValueError("Ambiguous matching contracts")
        token, symbol, lot_size = identities.pop()
        if not token.isdecimal() or int(token) <= 0 or not symbol:
            raise ValueError("Invalid contract identity")
        quantity = _quantity(lots * lot_size)
    except (KeyError, ValueError, TypeError, OverflowError):
        raise PaperFillError("INVALID_INSTRUMENT_MASTER") from None
    return {"code": f"NFO_{token}", "symbol": symbol, "index": index,
            "strike": strike, "option_type": option_type, "expiry": nearest.isoformat(),
            "lot_size": lot_size, "lots": lots, "quantity": quantity}


def _book(levels: list, side: str) -> list[tuple[float, int]]:
    book = []
    for level in levels:
        part = level[side]
        price, quantity = _number(part["price"]), _quantity(part["quantity"], allow_zero=True)
        if price < 0 or (price == 0 and quantity > 0):
            raise ValueError("Invalid depth price")
        if quantity == 0:
            continue
        book.append((price, quantity))
    prices = [price for price, _ in book]
    if not prices or len(set(prices)) != len(prices) or prices != sorted(prices, reverse=side == "buy"):
        raise ValueError("Missing, duplicated or out-of-order depth")
    return book


def _market_time(
    code: str, response: Mapping[str, Any], quote: Mapping[str, Any],
    now: datetime, received: datetime, max_age_seconds: float,
    max_future_seconds: float, required: bool,
) -> dict[str, Any]:
    """Bind freshness to the actual depth-bearing provider frame.

    INDstocks REST/full currently has no documented quote/depth timestamp.
    Its receipt time, HTTP Date, last trade time, and a separate LTP update are
    therefore ineligible. The supported evidence is the timestamp on a
    WebSocket ``quote`` envelope carrying this exact instrument and payload.
    The documented envelope is in epoch milliseconds; no unit guessing occurs.
    """
    frame = response.get("stream_event")
    if frame is None:
        if required:
            raise PaperFillError("UNVERIFIED_OPTION_QUOTE_TIME")
        return dict(market_data_at=None, market_data_age_seconds=None,
                    provider_to_receipt_seconds=None, market_time_verified=False,
                    provider_time_verified=False, exchange_time_verified=False,
                    market_time_kind=None, market_time_source=None)
    if not isinstance(frame, Mapping):
        raise PaperFillError("INVALID_OPTION_QUOTE_PROVENANCE")
    segment, separator, token = code.partition("_")
    if (not separator or not token or frame.get("mode") != "quote"
            or str(frame.get("instrument")) not in {f"{segment}:{token}", token}
            or not isinstance(frame.get("data"), Mapping) or frame["data"] != quote):
        raise PaperFillError("INVALID_OPTION_QUOTE_PROVENANCE")
    value = frame.get("timestamp")
    if value is None:
        raise PaperFillError("UNVERIFIED_OPTION_QUOTE_TIME")
    try:
        milliseconds = _number(value)
        # Milliseconds only; reject seconds/microseconds and implausible epochs.
        if not milliseconds.is_integer() or not 946684800000 <= milliseconds < 4102444800000:
            raise ValueError("Invalid provider epoch milliseconds")
        at = datetime.fromtimestamp(milliseconds / 1000, tz=timezone.utc)
        age = (_aware(now) - at).total_seconds()
        latency = (received - at).total_seconds()
    except (TypeError, ValueError, OverflowError, OSError):
        raise PaperFillError("INVALID_OPTION_QUOTE_TIME") from None
    if age < -max_future_seconds or latency < -max_future_seconds:
        raise PaperFillError("FUTURE_OPTION_QUOTE_TIME")
    if age > max_age_seconds:
        raise PaperFillError("STALE_OPTION_MARKET_DATA")
    return dict(market_data_at=at.isoformat(), market_data_age_seconds=age,
                provider_to_receipt_seconds=latency, market_time_verified=True,
                provider_time_verified=True, exchange_time_verified=False,
                market_time_kind="provider_event", market_time_source="INDSTOCKS_WS_ENVELOPE")


def paper_fill(
    code: str, quote_response: Mapping[str, Any], side: Literal["BUY", "SELL"],
    quantity: int, now: datetime, roundtrip_seconds: float,
    max_age_seconds: float = 3.0, max_roundtrip_seconds: float = 3.0,
    *, require_market_timestamp: bool = True, max_future_seconds: float = 0.5,
    limit_price: float | None = None,
) -> dict[str, Any]:
    """Estimate a full-size buy at asks or sell at bids; never substitute LTP.

    A valid two-sided, ordered book and enough displayed units are required.
    Any rejected fill leaves the caller's portfolio unchanged. ``levels`` records
    the exact price and unit quantity used from each level for later auditing.
    ``require_market_timestamp=False`` supports explicit paper receipt-only
    estimates, whose source timestamp remains unverified in the fill evidence.
    A maximum 0.5-second future skew accommodates provider/local clock precision.
    An optional BUY limit requires the entire requested quantity to be available
    at asks at or below that price. LTP touching the limit is not fill evidence.
    Better asks produce price improvement; SELL exits remain market estimates.
    """
    try:
        quantity = _quantity(quantity)
        if side not in {"BUY", "SELL"}:
            raise ValueError("Invalid side")
        if limit_price is not None and side != "BUY":
            raise ValueError("Limits apply only to buy entries")
        max_age_seconds, max_roundtrip_seconds = _number(max_age_seconds), _number(max_roundtrip_seconds)
        max_future_seconds = _number(max_future_seconds)
        if (min(max_age_seconds, max_roundtrip_seconds) <= 0 or max_future_seconds < 0
                or not isinstance(require_market_timestamp, bool)):
            raise ValueError("Invalid freshness limits")
    except (TypeError, ValueError, OverflowError):
        raise PaperFillError("INVALID_FILL_REQUEST") from None
    if limit_price is not None:
        try:
            limit_price = _number(limit_price)
            if limit_price <= 0:
                raise ValueError("Nonpositive limit")
        except (TypeError, ValueError, OverflowError):
            raise PaperFillError("INVALID_LIMIT_PRICE") from None
    try:
        duration = _number(roundtrip_seconds)
        received = _aware(datetime.fromisoformat(str(quote_response["received_at"])))
        age = (_aware(now) - received).total_seconds()
    except (KeyError, TypeError, ValueError, OverflowError):
        raise PaperFillError("UNVERIFIED_QUOTE_RECEIPT") from None
    if not 0 <= duration <= max_roundtrip_seconds:
        raise PaperFillError("SLOW_QUOTE_RESPONSE")
    if not 0 <= age <= max_age_seconds:
        raise PaperFillError("STALE_OPTION_QUOTE")
    try:
        quote = quote_response["data"][code]
        depth = quote["market_depth"]
        depth = depth.get(code, depth)
        levels = depth["depth"]
        if not isinstance(levels, list):
            raise ValueError("Invalid book")
        bids, asks = _book(levels, "buy"), _book(levels, "sell")
        if bids[0][0] > asks[0][0]:
            raise ValueError("Crossed book")
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError):
        raise PaperFillError("INVALID_OPTION_DEPTH") from None
    market_time = _market_time(code, quote_response, quote, now, received,
                               max_age_seconds, max_future_seconds, require_market_timestamp)
    if limit_price is not None and asks[0][0] > limit_price:
        raise PaperFillError("WAITING_LIMIT_PRICE")
    remaining, notional, used = quantity, Decimal(0), []
    for price, available in asks if side == "BUY" else bids:
        if limit_price is not None and price > limit_price:
            break
        take = min(remaining, available)
        used.append({"price": price, "quantity": take})
        # Preserve decimal prices through the weighted average. A float product
        # and division can put an exact-limit fill just above its saved limit.
        notional += Decimal(str(price)) * take
        remaining -= take
        if not remaining:
            break
    if remaining:
        raise PaperFillError("INSUFFICIENT_LIMIT_DEPTH" if limit_price is not None else "INSUFFICIENT_OPTION_DEPTH")
    price = float(notional / quantity)
    if not math.isfinite(price):
        raise PaperFillError("INVALID_OPTION_DEPTH")
    return {"code": code, "side": side, "quantity": quantity, "price": price,
            "order_type": "LIMIT" if limit_price is not None else "MARKET", "limit_price": limit_price,
            "levels": used, "received_at": received.isoformat(), "age_seconds": age,
            "roundtrip_seconds": duration, "timestamp_verified": False,
            "request_timing": deepcopy(quote_response.get("request_timing")),
            **market_time, "max_future_seconds": max_future_seconds,
            "execution_source": "TIMESTAMPED_OPTION_DEPTH_ESTIMATE" if market_time["market_time_verified"]
            else "RECEIVED_OPTION_DEPTH_ESTIMATE"}
