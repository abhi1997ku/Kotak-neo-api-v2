from __future__ import annotations

import os
import sys
import time
import logging
import csv
import io
import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from datetime import datetime, timedelta, time as clock_time
from zoneinfo import ZoneInfo
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional

from backend import kotak_mail
from dotenv import load_dotenv
import requests

# Add parent directory to path so we can import neo_api_client
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from neo_api_client import NeoAPI
from neo_api_client.api.scrip_master_api import ScripMasterAPI
from neo_api_client.urls import SFEED_WEBSOCKET_URL
from neo_api_client.websocket.feed import SFeedIndex, SFeedMarketStatus, SFeedScrip, SFeedScripLite, SFeedWebSocket, WsToken
from backend.watchlist_catalog import (
    constituents_source,
    get_nifty50_constituents,
    match_constituent_tokens,
    match_index_tokens,
    match_nifty50_tokens,
)

logger = logging.getLogger(__name__)

KOTAK_NSE_FO_EXPIRY_OFFSET_SECONDS = 315_511_200


class KotakClientError(RuntimeError):
    """Raised when the Kotak client cannot complete a broker request."""


class KotakSessionExpired(KotakClientError):
    """Raised only when Kotak explicitly rejects the current session."""


def _exception_summary(exc: Exception) -> str:
    """Format SDK errors safely; the bundled ApiException.__str__ returns None."""
    details = []
    for name in ("status", "reason", "body"):
        value = getattr(exc, name, None)
        if value not in (None, "", 0):
            details.append(f"{name}={str(value)[:300]}")
    try:
        message = str(exc)
    except Exception:
        message = ""
    if message and "__str__ returned non-string" not in message:
        details.insert(0, message[:300])
    if not details and getattr(exc, "args", None):
        details.append(f"args={repr(exc.args)[:300]}")
    return f"{type(exc).__name__}: " + "; ".join(details) if details else type(exc).__name__


def _first_value(record: dict[str, Any], *names: str, default: Any = "") -> Any:
    for name in names:
        value = record.get(name)
        if value not in (None, ""):
            return value
    return default


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def _optional_number(value: Any) -> float | None:
    """Parse a numeric quote field without turning a missing field into zero."""
    if value in (None, ""):
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _carried_option_buy_price(row):
    """Kotak carries overnight cost in amounts rather than avgPrc on some rows."""
    from math import isfinite
    qty = _number(row.get("cfBuyQty"))
    amount = _number(row.get("cfBuyAmt"))
    # Only use an unmixed carried long. Day activity can have a different basis.
    if qty <= 0 or amount <= 0 or any(_number(row.get(k)) for k in ("flBuyQty", "flSellQty", "cfSellQty")):
        return 0.0
    factors = [_number(row.get(k, 1)) for k in ("multiplier", "genNum", "genDen", "prcNum", "prcDen")]
    if not all(isfinite(f) and f > 0 for f in factors):
        return 0.0
    multiplier, num, den, price_num, price_den = factors
    return amount / (qty * multiplier * (num / den) * (price_num / price_den))


def _integer(value: Any, default: int = 0) -> int:
    return int(_number(value, default))


def _optional_integer(value: Any) -> int | None:
    if value in (None, ""):
        return None
    return _integer(value)


def _quote_value(record: dict[str, Any], *names: str, default: Any = "") -> Any:
    value = _first_value(record, *names, default=None)
    if value is not None:
        return value
    depth = record.get("depth") or record.get("marketDepth") or {}
    if isinstance(depth, dict):
        for side, side_names in (("buy", ("bid", "buyPrice", "price", "bp1", "bp")), ("sell", ("ask", "sellPrice", "price", "sp1", "sp"))):
            if any(name in names for name in side_names):
                levels = depth.get(side) or depth.get(side.capitalize()) or []
                if isinstance(levels, list) and levels and isinstance(levels[0], dict):
                    return _first_value(levels[0], *side_names, default=default)
    return default


def _quote_token(record: dict[str, Any]) -> str:
    token = str(_first_value(record, "instrument_token", "instrumentToken", "token", "exchange_token", "exchangeToken", "tk", "symbolToken"))
    return token.split("|")[-1]


def _quote_records(payload: Any) -> list[dict[str, Any]]:
    """Normalize both list-shaped and token-keyed quote responses."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("data", "result", "results", "quotes"):
        nested = payload.get(key)
        if nested is not None:
            records = _quote_records(nested)
            if records:
                return records
    if payload and all(isinstance(value, dict) for value in payload.values()):
        records = []
        for token, quote in payload.items():
            item = dict(quote)
            item.setdefault("tk", token)
            records.append(item)
        return records
    return [payload]


def _records(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("data", "result", "results", "positions", "holdings", "orders", "trades", "limits"):
            nested = payload.get(key)
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
            if isinstance(nested, dict):
                return [nested]
        return [payload]
    return []


def _expiry_date(value: Any) -> datetime | None:
    text = str(value or "").strip()
    # Some Kotak master versions expose YYYYMMDD while CSV masters commonly
    # encode Unix seconds. Check the compact date before interpreting digits as
    # an epoch, and accept both numeric API values and their CSV string form.
    compact_date = text.split(".", 1)[0]
    if len(compact_date) == 8 and compact_date.isdigit() and compact_date[:2] in {"19", "20", "21"}:
        try:
            return datetime.strptime(compact_date, "%Y%m%d")
        except ValueError:
            pass

    if isinstance(value, (int, float)) or text:
        try:
            timestamp = float(value if isinstance(value, (int, float)) else text)
            if timestamp <= 0:
                return None
            if timestamp > 10_000_000_000:
                timestamp /= 1000
            return datetime.fromtimestamp(timestamp)
        except (OverflowError, OSError, ValueError):
            pass

    if text:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return parsed.astimezone().replace(tzinfo=None) if parsed.tzinfo else parsed
        except ValueError:
            pass
    for fmt in ("%d%b%Y", "%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d%m%Y"):
        try:
            return datetime.strptime(text.upper(), fmt)
        except ValueError:
            continue
    return None


def _nse_fo_expiry(value: Any) -> datetime | None:
    """Parse an NSE F&O expiry using Kotak's SDK timestamp adjustment."""
    expiry = _expiry_date(value)
    if expiry is None:
        return None

    text = str(value or "").strip()
    compact_date = text.split(".", 1)[0]
    is_compact_date = (
        len(compact_date) == 8
        and compact_date.isdigit()
        and compact_date[:2] in {"19", "20", "21"}
    )
    if is_compact_date:
        return expiry

    # Kotak's bundled scrip_search.py adds 315511200 seconds to raw NSE F&O
    # Unix timestamps before formatting them as dates. Apply the same correction
    # when this app reads the raw master directly; textual dates are already
    # formatted and must not be shifted a second time.
    try:
        float(text)
    except (TypeError, ValueError):
        return expiry
    return expiry + timedelta(seconds=KOTAK_NSE_FO_EXPIRY_OFFSET_SECONDS)


def _nse_fo_row_expiry(row: dict[str, Any]) -> datetime | None:
    expiries = [
        _nse_fo_expiry(row.get(field))
        for field in ("pExpiryDate", "lExpiryDate", "expiry", "expiry_date", "expiryDate")
    ]
    valid_expiries = [expiry for expiry in expiries if expiry is not None]
    return max(valid_expiries) if valid_expiries else None


def _resolve_expiry(expiry: str | None) -> str:
    if expiry not in {"next_week", "next_month"}:
        return expiry or ""
    today = datetime.now()
    days_until_thursday = (3 - today.weekday()) % 7 or 7
    target = today.replace(hour=0, minute=0, second=0, microsecond=0)
    target = target + timedelta(days=days_until_thursday)
    if expiry == "next_month":
        month = target.month % 12 + 1
        year = target.year + (1 if target.month == 12 else 0)
        target = target.replace(year=year, month=month, day=1)
        target = target + timedelta(days=(3 - target.weekday()) % 7)
    return target.strftime("%d%b%Y").upper()


@dataclass
class KotakSession:
    view_token: Optional[str] = None
    trade_token: Optional[str] = None
    sid: Optional[str] = None
    edit_sid: Optional[str] = None
    base_url: Optional[str] = None
    data_center: Optional[str] = None
    feed_url: Optional[str] = None
    expires_at: Optional[float] = None


class KotakClient:
    """Thin wrapper around the Kotak Neo Python SDK / REST API.

    This implementation uses the real local SDK package in this repository. The
    methods below are still kept in a clean wrapper form so the FastAPI routes can
    remain straightforward while the project grows.
    """

    def __init__(self, env_file: str | Path | None = None) -> None:
        # Look for .env in repo root (parent of backend directory)
        if env_file:
            default_env = Path(env_file)
        else:
            default_env = Path(__file__).resolve().parent.parent / ".env"
        self.env_file = default_env
        self.session = KotakSession()
        self._scrip_master_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._scrip_master_warnings: dict[str, str] = {}
        self.config = self._load_config()
        self.client = self._build_client()

    def _load_config(self) -> Dict[str, Any]:
        load_dotenv(self.env_file)
        return {
            "consumer_key": os.getenv("KOTAK_CONSUMER_KEY"),
            "mobile": os.getenv("KOTAK_MOBILE"),
            "ucc": os.getenv("KOTAK_UCC"),
            "mpin": os.getenv("KOTAK_MPIN"),
            "environment": (os.getenv("KOTAK_ENVIRONMENT") or "prod").lower(),
            "totp_secret": os.getenv("TOTP_SECRET"),
        }

    def _build_client(self) -> NeoAPI:
        if not self.config["consumer_key"]:
            raise KotakClientError("KOTAK_CONSUMER_KEY is missing from the environment.")
        return NeoAPI(
            environment=self.config["environment"],
            access_token=None,
            neo_fin_key=None,
            consumer_key=self.config["consumer_key"],
        )

    def _raise_for_broker_error(self, response: Dict[str, Any], action: str) -> None:
        """Translate a broker error payload into a readable `KotakClientError`."""
        if not isinstance(response, dict):
            return

        errors = response.get("error")
        if isinstance(errors, list) and errors:
            first = errors[0]
            if isinstance(first, dict):
                message = first.get("message") or first.get("error") or str(first)
                if message:
                    raise KotakClientError(f"{action}: {message}")
        if "message" in response and response["message"]:
            raise KotakClientError(f"{action}: {response['message']}")
        if "Error" in response and response["Error"]:
            raise KotakClientError(f"{action}: {response['Error']}")
        if "detail" in response and response["detail"]:
            raise KotakClientError(f"{action}: {response['detail']}")

    def ensure_logged_in(self) -> None:
        """Use the existing session if valid, otherwise trigger a re-login prompt."""
        configuration = getattr(self.client, "configuration", None)
        if configuration and getattr(configuration, "edit_token", None) and getattr(configuration, "edit_sid", None):
            return
        raise KotakClientError("Kotak session is not active. Prompt a fresh login or TOTP validation.")

    def login(self, totp: str | None = None) -> Dict[str, Any]:
        """Authenticate by generating the view token from TOTP, then validate MPIN if provided."""
        if not self.config["mobile"] or not self.config["ucc"]:
            raise KotakClientError("KOTAK_MOBILE and KOTAK_UCC must be set.")
        if not totp:
            raise KotakClientError("TOTP is required. Pass a current 6-digit code.")

        response = self.client.totp_login(
            mobile_number=self.config["mobile"],
            ucc=self.config["ucc"],
            totp=totp,
        )
        if not isinstance(response, dict):
            raise KotakClientError("TOTP login returned an invalid broker response.")
        if response.get("error"):
            self._raise_for_broker_error(response, "Invalid TOTP")
        data = response.get("data") or {}
        self.session.view_token = data.get("token")
        self.session.sid = data.get("sid")
        if not self.session.view_token or not self.session.sid:
            raise KotakClientError("TOTP login did not return a valid broker session.")
        return response

    def login_with_mpin(self, mpin: str | None = None) -> Dict[str, Any]:
        """Complete the second factor and create a valid trade session."""
        if not mpin:
            raise KotakClientError("MPIN is required.")
        response = self.client.totp_validate(mpin=mpin)
        if not isinstance(response, dict):
            raise KotakClientError("MPIN validation returned an invalid broker response.")
        if response.get("error"):
            self._raise_for_broker_error(response, "MPIN validation failed")
        data = response.get("data") or {}
        self.session.trade_token = data.get("token")
        self.session.edit_sid = data.get("sid")
        self.session.base_url = data.get("baseUrl")
        self.session.data_center = data.get("dataCenter")
        self.session.feed_url = data.get("feedUrl")
        if not self.session.trade_token or not self.session.edit_sid:
            raise KotakClientError("MPIN validation did not return a valid trade session.")
        return response

    def refresh_session_if_needed(self) -> None:
        """Validate the current session with a read-only limits request.

        Kotak does not expose a refresh-token endpoint in this login flow. This
        request keeps an idle session active where the broker applies inactivity
        timeouts and distinguishes an explicit session rejection from a transient
        broker/network failure.
        """
        self.ensure_logged_in()
        try:
            result = self.client.limits(segment="ALL", exchange="ALL", product="ALL")
        except Exception as exc:
            message = _exception_summary(exc)
            if self._is_session_auth_error(message):
                raise KotakSessionExpired("Kotak rejected the active session. Please log in again.") from exc
            raise KotakClientError(f"Kotak session keepalive failed: {message}") from exc

        if not isinstance(result, (dict, list)):
            raise KotakClientError("Kotak session keepalive returned an invalid limits response.")

        records = [result] if isinstance(result, dict) else result
        for record in records:
            if not isinstance(record, dict):
                continue
            code = str(_first_value(record, "stCode", "statusCode", "httpStatus", "code", default="")).strip()
            error = _first_value(
                record,
                "Error Message",
                "Error",
                "error",
                "emsg",
                "errMsg",
                "detail",
                default=None,
            )
            status = str(_first_value(record, "stat", "status", default="")).strip().lower()
            if code in {"401", "403"}:
                raise KotakSessionExpired("Kotak rejected the active session. Please log in again.")
            if error:
                nested_errors = error if isinstance(error, list) else [error]
                for nested_error in nested_errors:
                    if isinstance(nested_error, dict):
                        nested_code = str(
                            _first_value(nested_error, "code", "status", "statusCode", default="")
                        ).strip()
                        if nested_code in {"401", "403"}:
                            raise KotakSessionExpired("Kotak rejected the active session. Please log in again.")
                message = _exception_summary(error) if isinstance(error, Exception) else str(error)
                if self._is_session_auth_error(message):
                    raise KotakSessionExpired("Kotak rejected the active session. Please log in again.")
                raise KotakClientError(f"Kotak session keepalive failed: {message[:240]}")
            if status and status not in {"ok", "success", "200"}:
                message = str(_first_value(record, "message", "description", default=status))
                if self._is_session_auth_error(message):
                    raise KotakSessionExpired("Kotak rejected the active session. Please log in again.")
                raise KotakClientError(f"Kotak session keepalive returned status: {message[:180]}")

    @staticmethod
    def _is_session_auth_error(message: str) -> bool:
        lower = message.lower()
        return any(
            marker in lower
            for marker in (
                "invalid session",
                "session expired",
                "session is expired",
                "unauthorized",
                "invalid sid",
                "please re-login",
                "re-login to continue",
                "complete the 2fa process",
                "http 401",
                "http 403",
                "status=401",
                "status=403",
            )
        )

    def get_quotes(
        self,
        symbols: List[str],
        exchange_segment: str = "nse_cm",
        quote_type: str = "ltp",
    ) -> Dict[str, Any]:
        """Fetch live quotes for a list of symbols when the broker_session is valid."""
        self.ensure_logged_in()
        try:
            quotes = []
            # Keep batches at 25: Kotak's quote endpoint currently rejects a
            # 50-symbol request with "Please set the Neo symbol max value to 50."
            for offset in range(0, len(symbols), 25):
                if offset:
                    time.sleep(0.04)
                payload = [
                    {"instrument_token": token, "exchange_segment": exchange_segment}
                    for token in symbols[offset : offset + 25]
                ]
                result = self.client.quotes(instrument_tokens=payload, quote_type=quote_type)
                if isinstance(result, dict) and (result.get("error") or result.get("Error")):
                    self._raise_for_broker_error(result, "Quote fetch failed")
                if isinstance(result, dict) and result.get("fault"):
                    raise KotakClientError(f"Quote fetch returned a broker fault: {result['fault']}")
                for quote in _quote_records(result):
                    ltp = _number(_quote_value(quote, "ltp", "lastPrice", "lastTradedPrice", "last_traded_price", "lp", "iv", "price"))
                    raw_change = _optional_number(
                        _first_value(quote, "cng", "change", "netChange", "net_change", "dayChange", default=None)
                    )
                    raw_change_pct = _optional_number(
                        _first_value(
                            quote,
                            "nc",
                            "per_change",
                            "changePct",
                            "netChangePercentage",
                            "net_change_percent",
                            "dayChangePercentage",
                            default=None,
                        )
                    )
                    ohlc = quote.get("ohlc") or quote.get("OHLC") or {}
                    close_value = _first_value(ohlc, "close", "c", default=None) if isinstance(ohlc, dict) else None
                    if close_value in (None, ""):
                        close_value = _first_value(quote, "close", "closePrice", "closingPrice", default=None)
                    close = _optional_number(close_value)
                    if raw_change is None and close is not None:
                        raw_change = ltp - close
                    if raw_change_pct is None and close not in (None, 0) and raw_change is not None:
                        raw_change_pct = raw_change / close * 100
                    quotes.append({
                        "symbol": _first_value(quote, "ts", "tradingSymbol", "display_symbol", "symbol", default=_quote_token(quote)),
                        "instrument_token": _quote_token(quote),
                        "exchange_segment": _first_value(quote, "exchange", "exchange_segment", "e", default=exchange_segment),
                        "ltp": ltp,
                        "bid": _number(_quote_value(quote, "bid", "bestBid", "best_bid", "buyPrice", "buy_price", "bp1", "bp")),
                        "ask": _number(_quote_value(quote, "ask", "bestAsk", "best_ask", "sellPrice", "sell_price", "sp1", "sp")),
                        "volume": _integer(_quote_value(quote, "volume", "volumeTradedToday", "volume_traded_today", "tradedVolume", "traded_volume", "volume_traded", "last_volume", "vol", "v")),
                        "open_interest": _optional_integer(_quote_value(quote, "open_int", "openInt", "openInterest", "open_interest", "oi", "oi_day")),
                        "open_interest_change": _optional_integer(_quote_value(quote, "oiChange", "openInterestChange", "open_interest_change", "changeInOI", "oi_chg")),
                        "change": raw_change,
                        "change_pct": raw_change_pct,
                    })
            return {"quotes": quotes}
        except Exception as exc:
            raise KotakClientError(f"Quote fetch failed: {_exception_summary(exc)}") from exc

    def get_quotes_for_symbols(self, symbols: list[str]) -> dict[str, float]:
        """Resolve and quote only requested NSE cash symbols, in broker-safe batches."""
        self.ensure_logged_in()
        normalized_symbols = list(dict.fromkeys(str(symbol).strip().upper().removesuffix("-EQ") for symbol in symbols if str(symbol).strip()))
        if not normalized_symbols:
            return {}
        master_rows = self._load_scrip_master("nse_cm")
        requested = [{"symbol": symbol, "isin": ""} for symbol in normalized_symbols]
        tokens_by_symbol = match_constituent_tokens(requested, master_rows)
        token_to_symbol = {
            token_data["instrument_token"]: symbol
            for symbol, token_data in tokens_by_symbol.items()
            if token_data.get("instrument_token")
        }
        if not token_to_symbol:
            logger.info("Kotak instrument master has no tokens for %s requested scanner symbols", len(normalized_symbols))
            return {}
        response = self.get_quotes(list(token_to_symbol), exchange_segment="nse_cm", quote_type="ltp")
        prices: dict[str, float] = {}
        for quote in response.get("quotes", []):
            symbol = token_to_symbol.get(str(quote.get("instrument_token") or ""))
            ltp = _optional_number(quote.get("ltp"))
            if symbol and ltp is not None and ltp > 0:
                prices[symbol] = ltp
        return prices

    def get_equity_derivatives_for_symbols(
        self, symbols: list[str], spot_prices: dict[str, float] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Fetch bounded futures/near-ATM option OI snapshots for shortlisted stocks.

        Only the current Kotak scrip master is used for derivative token resolution. An
        SDK-bundled token file can be years out of date and is not safe for current
        expiry selection.
        """
        self.ensure_logged_in()
        normalized = list(dict.fromkeys(
            str(symbol).strip().upper().removesuffix("-EQ")
            for symbol in symbols if str(symbol).strip()
        ))
        if not normalized:
            return {}

        master_rows = self._load_scrip_master("nse_fo")
        if self._scrip_master_warnings.get("nse_fo"):
            raise KotakClientError(
                "Live NSE F&O instrument master is unavailable; cached contract tokens were not used for derivatives."
            )

        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        prices = {str(key).upper(): _optional_number(value) for key, value in (spot_prices or {}).items()}
        instruments: dict[str, dict[str, Any]] = {}
        selection: dict[str, dict[str, Any]] = {}

        for symbol in normalized:
            rows = [
                row for row in master_rows
                if str(row.get("pSymbolName") or "").strip().upper() == symbol
            ]
            future_rows: list[tuple[datetime, dict[str, Any]]] = []
            option_rows: list[tuple[datetime, dict[str, Any], float, str]] = []
            for row in rows:
                instrument_type = str(row.get("pInstType") or "").strip().upper()
                expiry = _nse_fo_row_expiry(row)
                token = str(row.get("pSymbol") or "").strip().split("|")[-1]
                if not token or not expiry or expiry < today:
                    continue
                if instrument_type == "FUTSTK":
                    future_rows.append((expiry, row))
                elif instrument_type == "OPTSTK":
                    raw_strike = _optional_number(row.get("dStrikePrice;") or row.get("dStrikePrice") or row.get("strike_price"))
                    option_type = str(row.get("pOptionType") or "").strip().upper()
                    if raw_strike is None or option_type not in {"CE", "PE"}:
                        continue
                    strike = raw_strike / 100 if "dStrikePrice;" in row or "dStrikePrice" in row else raw_strike
                    option_rows.append((expiry, row, strike, option_type))

            future = min(future_rows, key=lambda item: item[0]) if future_rows else None
            option_expiries = sorted({item[0] for item in option_rows})
            option_expiry = option_expiries[0] if option_expiries else None
            spot = prices.get(symbol)
            chosen_options: list[tuple[datetime, dict[str, Any], float, str]] = []
            if option_expiry and spot and spot > 0:
                expiry_options = [item for item in option_rows if item[0] == option_expiry]
                strikes = sorted({item[2] for item in expiry_options})
                nearest_strikes = set(sorted(strikes, key=lambda value: abs(value - spot))[:7])
                chosen_options = [item for item in expiry_options if item[2] in nearest_strikes]

            current_selection: dict[str, Any] = {
                "future_expiry": future[0].date().isoformat() if future else None,
                "option_expiry": option_expiry.date().isoformat() if option_expiry else None,
                "option_contract_count": len(chosen_options),
            }
            if future:
                row = future[1]
                token = str(row.get("pSymbol") or "").strip().split("|")[-1]
                instruments[token] = {"symbol": symbol, "kind": "future", "row": row}
                current_selection["future_token"] = token
            for expiry, row, strike, option_type in chosen_options:
                token = str(row.get("pSymbol") or "").strip().split("|")[-1]
                instruments[token] = {
                    "symbol": symbol, "kind": "option", "option_type": option_type,
                    "strike": strike, "row": row,
                }
            selection[symbol] = current_selection

        snapshots = {
            symbol: {
                "status": "unavailable",
                "reason": "No current F&O contracts were found in Kotak's live instrument master.",
                "source": "Kotak Neo",
            }
            for symbol in normalized
        }
        if not instruments:
            return snapshots

        quote_rows = self.get_quotes(list(instruments), exchange_segment="nse_fo", quote_type="all").get("quotes", [])
        quotes_by_token = {str(item.get("instrument_token") or ""): item for item in quote_rows}
        for symbol in normalized:
            details = selection[symbol]
            future_quote = quotes_by_token.get(details.get("future_token", ""), {})
            call_oi = put_oi = 0
            call_count = put_count = 0
            for token, instrument in instruments.items():
                if instrument["symbol"] != symbol or instrument["kind"] != "option":
                    continue
                oi = _optional_integer(quotes_by_token.get(token, {}).get("open_interest"))
                if oi is None:
                    continue
                if instrument["option_type"] == "CE":
                    call_oi += oi
                    call_count += 1
                else:
                    put_oi += oi
                    put_count += 1

            future_ltp = _optional_number(future_quote.get("ltp"))
            future_oi = _optional_integer(future_quote.get("open_interest"))
            has_option_oi = call_count > 0 and put_count > 0
            pcr = put_oi / call_oi if has_option_oi and call_oi > 0 else None
            has_data = future_ltp is not None or future_oi is not None or has_option_oi
            if not has_data:
                snapshots[symbol] = {
                    **snapshots[symbol],
                    "future_expiry": details.get("future_expiry"),
                    "option_expiry": details.get("option_expiry"),
                    "reason": "Kotak returned current contract tokens, but no live derivative quote or open-interest fields.",
                }
                continue

            snapshots[symbol] = {
                "status": "available" if has_option_oi else "partial",
                "source": "Kotak Neo F&O quote snapshot",
                "as_of": datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(timespec="seconds"),
                "future_expiry": details.get("future_expiry"),
                "future_ltp": future_ltp,
                "future_open_interest": future_oi,
                "future_open_interest_change": _optional_integer(future_quote.get("open_interest_change")),
                "option_expiry": details.get("option_expiry"),
                "call_open_interest": call_oi if call_count else None,
                "put_open_interest": put_oi if put_count else None,
                "put_call_oi_ratio": pcr,
                "option_contract_count": details.get("option_contract_count", 0),
                "reason": (
                    "Kotak quotes cover the nearest active expiry and seven strikes closest to spot; OI totals are a local strike slice, not full-chain OI."
                    if has_option_oi else
                    "Futures quote is available; option-chain OI was incomplete for the nearest expiry and selected near-ATM strikes."
                ),
            }
        return snapshots

    def get_fno_stock_universe(self) -> dict[str, Any]:
        """Return NSE stock-derivative underlyings and the master freshness state.

        A dated local master may provide symbol membership during a Kotak
        outage, but its contract tokens are not used for live derivative quotes.
        Index derivatives are excluded by accepting only FUTSTK/OPTSTK rows.
        """
        self.ensure_logged_in()
        rows = self._load_scrip_master("nse_fo")
        master_warning = self._scrip_master_warnings.get("nse_fo")

        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        members: dict[str, dict[str, str]] = {}
        stock_contract_rows = 0
        parseable_expiry_rows = 0
        active_contract_rows = 0
        expiry_examples: list[dict[str, str]] = []
        type_examples: dict[str, int] = {}
        earliest_expiry: datetime | None = None
        latest_expiry: datetime | None = None
        latest_contract: dict[str, str] = {}
        for row in rows:
            instrument_type = str(row.get("pInstType") or "").strip().upper()
            if instrument_type and (instrument_type in type_examples or len(type_examples) < 12):
                type_examples[instrument_type] = type_examples.get(instrument_type, 0) + 1
            if instrument_type not in {"FUTSTK", "OPTSTK"}:
                continue
            stock_contract_rows += 1
            expiry = _nse_fo_row_expiry(row)
            if expiry:
                parseable_expiry_rows += 1
                if earliest_expiry is None or expiry < earliest_expiry:
                    earliest_expiry = expiry
                if latest_expiry is None or expiry > latest_expiry:
                    latest_expiry = expiry
                    latest_contract = {
                        "type": instrument_type,
                        "symbol": str(row.get("pSymbolName") or "")[:32],
                        "trading_symbol": str(row.get("pTrdSymbol") or "")[:48],
                        "pExpiryDate": str(row.get("pExpiryDate") or "")[:32],
                        "lExpiryDate": str(row.get("lExpiryDate") or "")[:32],
                        "parsed_expiry": expiry.date().isoformat(),
                    }
            elif len(expiry_examples) < 4:
                expiry_examples.append({
                    "type": instrument_type,
                    "symbol": str(row.get("pSymbolName") or row.get("pTrdSymbol") or "")[:40],
                    "pExpiryDate": str(row.get("pExpiryDate") or "")[:32],
                    "lExpiryDate": str(row.get("lExpiryDate") or "")[:32],
                })
            if not expiry or expiry < today:
                continue
            active_contract_rows += 1
            symbol = str(row.get("pSymbolName") or "").strip().upper()
            if not symbol or symbol in {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX"}:
                continue
            members.setdefault(symbol, {
                "symbol": symbol,
                "name": symbol,
                "industry": "Unknown",
            })

        if not members:
            logger.warning(
                "NSE F&O master had no active stock underlyings: rows=%s parseable_expiries=%s "
                "active_rows=%s sample_unparsed=%s instrument_types=%s today=%s expiry_range=%s..%s "
                "latest_contract=%s cached_master=%s",
                stock_contract_rows,
                parseable_expiry_rows,
                active_contract_rows,
                expiry_examples,
                type_examples,
                today.date().isoformat(),
                earliest_expiry.date().isoformat() if earliest_expiry else None,
                latest_expiry.date().isoformat() if latest_expiry else None,
                latest_contract,
                bool(master_warning),
            )
            raise KotakClientError(
                "Kotak's NSE F&O master returned no unexpired stock derivative underlyings "
                f"(stock contract rows={stock_contract_rows}, parseable expiry rows={parseable_expiry_rows}, "
                f"active rows={active_contract_rows}, instrument types seen={type_examples}, "
                f"today={today.date().isoformat()}, expiry range="
                f"{earliest_expiry.date().isoformat() if earliest_expiry else 'unavailable'}.."
                f"{latest_expiry.date().isoformat() if latest_expiry else 'unavailable'}, "
                f"latest contract={latest_contract}, cached master={bool(master_warning)})."
            )
        return {
            "members": [members[symbol] for symbol in sorted(members)],
            "source": "Kotak cached NSE F&O instrument master" if master_warning else "Kotak live NSE F&O instrument master",
            "warning": master_warning,
        }

    def _load_scrip_master(self, exchange_segment: str) -> list[dict[str, Any]]:
        """Download Kotak's instrument master, falling back to the SDK's local copy."""
        now = time.monotonic()
        cached = self._scrip_master_cache.get(exchange_segment)
        cache_ttl = 60 if exchange_segment in self._scrip_master_warnings else 6 * 60 * 60
        if cached and now - cached[0] < cache_ttl:
            return cached[1]

        master_error = ""
        try:
            master_url = ScripMasterAPI(self.client.api_client).scrip_master_init(
                exchange_segment=exchange_segment
            )
            if not isinstance(master_url, str) or not master_url.startswith("https://"):
                if isinstance(master_url, dict):
                    code = _first_value(master_url, "code", "stCode", "statusCode", default="")
                    message = _first_value(master_url, "message", "error", "Error", "errMsg", default="")
                    detail = f"Kotak returned {code}: {message}".strip() if code or message else "Kotak returned an error response"
                else:
                    detail = "Kotak returned no downloadable file URL"
                raise KotakClientError(f"{exchange_segment} scrip master unavailable: {detail}.")

            response = requests.get(master_url, timeout=20)
            response.raise_for_status()
            reader = csv.DictReader(io.StringIO(response.text.lstrip("\ufeff")))
            rows = [
                {str(key).strip(): value.strip() if isinstance(value, str) else value for key, value in row.items() if key}
                for row in reader
            ]
            if not rows:
                raise KotakClientError(f"Kotak's {exchange_segment} scrip master was empty.")
            self._scrip_master_cache[exchange_segment] = (time.monotonic(), rows)
            self._scrip_master_warnings.pop(exchange_segment, None)
            return rows
        except Exception as exc:
            master_error = str(exc) or type(exc).__name__

        local_master = Path(__file__).resolve().parent.parent / "neo_api_client" / "api" / f"{exchange_segment}.csv"
        try:
            local_stat = local_master.stat()
            with local_master.open("r", encoding="utf-8-sig", newline="") as source:
                rows = [
                    {str(key).strip(): value.strip() if isinstance(value, str) else value for key, value in row.items() if key}
                    for row in csv.DictReader(source)
                ]
            if not rows:
                raise ValueError("local instrument file is empty")
        except (OSError, csv.Error, ValueError) as exc:
            detail = master_error[:240] if master_error else "Kotak returned an error response"
            raise KotakClientError(
                f"{exchange_segment} scrip master unavailable: {detail}; local token file could not be used ({exc})."
            ) from exc

        cache_date = datetime.fromtimestamp(local_stat.st_mtime).astimezone().date().isoformat()
        self._scrip_master_warnings[exchange_segment] = (
            f"Kotak's live {exchange_segment} instrument master is unavailable ({master_error[:180]}). "
            f"Using the SDK's cached Kotak instrument file dated {cache_date}."
        )
        self._scrip_master_cache[exchange_segment] = (time.monotonic(), rows)
        logger.warning("Using cached Kotak %s instrument file dated %s", exchange_segment, cache_date)
        return rows

    def _watchlist_catalog(self, indices_only: bool = False) -> Dict[str, Any]:
        """Build watchlist metadata and resolve Kotak instrument tokens."""
        if indices_only:
            indices = match_index_tokens({})
            tokens = {"NIFTY 50": "Nifty 50", "NIFTY BANK": "Nifty Bank", "SENSEX": "SENSEX"}
            for index in indices:
                index["instrument_token"] = tokens[index["symbol"]]
            return {"indices": indices, "stocks": [], "constituent_count": 0,
                    "stock_token_count": 0, "stocks_without_token": [], "catalog_warning": None,
                    "constituents_source": "Kotak indices",
                    "updated_at": datetime.now().astimezone().isoformat(timespec="seconds")}
        constituents = get_nifty50_constituents()
        master_rows: dict[str, list[dict[str, Any]]] = {}
        master_errors = []
        master_warnings = []
        # Stocks in this watchlist are NSE listings. Indices, including Sensex,
        # use Kotak's SFeed index subscription below and don't need a BSE cash
        # scrip-master download just to receive live ticks.
        for segment in ("nse_cm",):
            try:
                master_rows[segment] = self._load_scrip_master(segment)
                cached_warning = self._scrip_master_warnings.get(segment)
                if cached_warning:
                    master_warnings.append(cached_warning)
            except Exception as exc:
                master_rows[segment] = []
                message = str(exc) if isinstance(exc, KotakClientError) else type(exc).__name__
                logger.warning("Watchlist %s instrument master unavailable: %s", segment, message[:240])
                master_errors.append(f"{segment}: {message}")

        nse_master = master_rows["nse_cm"]
        stock_tokens = match_nifty50_tokens(constituents, nse_master)
        stocks = []
        for constituent in constituents:
            token_data = stock_tokens.get(constituent["symbol"], {})
            stocks.append(
                {
                    **{key: value for key, value in constituent.items() if key != "isin"},
                    "trading_symbol": token_data.get("trading_symbol", f"{constituent['symbol']}-EQ"),
                    "instrument_token": token_data.get("instrument_token", ""),
                    "exchange_segment": token_data.get("exchange_segment", "nse_cm"),
                    "ltp": None,
                    "change": None,
                    "change_pct": None,
                }
            )

        missing_symbols = [stock["symbol"] for stock in stocks if not stock["instrument_token"]]
        warning_parts = list(master_warnings)
        if master_warnings and missing_symbols:
            warning_parts.append(
                f"Live prices are available for {len(stocks) - len(missing_symbols)} of {len(stocks)} Nifty 50 stocks; "
                f"the cached file has no token for {', '.join(missing_symbols)}."
            )
        elif master_warnings:
            warning_parts.append(f"Live prices are available for all {len(stocks)} Nifty 50 stocks.")
        if master_errors:
            warning_parts.append("Some exchange/index tokens could not be refreshed: " + "; ".join(master_errors))
        warning = " ".join(warning_parts) or None

        stock_token_count = len(stocks) - len(missing_symbols)
        indices = match_index_tokens(master_rows)
        # Kotak's quote API accepts these index names directly. Use the same
        # identifiers as SFeed so index snapshots work without index rows in
        # the cash-market master.
        index_quote_tokens = {
            "NIFTY 50": "Nifty 50",
            "NIFTY BANK": "Nifty Bank",
            "SENSEX": "SENSEX",
        }
        for index in indices:
            index["instrument_token"] = index_quote_tokens.get(
                index["symbol"], index["instrument_token"]
            )

        return {
            "indices": indices,
            "stocks": stocks,
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "constituents_source": constituents_source(),
            "constituent_count": len(stocks),
            "stock_token_count": stock_token_count,
            "stocks_without_token": missing_symbols,
            "catalog_warning": warning,
        }

    def get_watchlist(self, indices_only: bool = False) -> Dict[str, Any]:
        """Return an initial quote snapshot; subsequent updates use SFeed ticks."""
        self.ensure_logged_in()
        try:
            watchlist = self._watchlist_catalog(indices_only=True) if indices_only else self._watchlist_catalog()
            quote_batches: dict[str, list[str]] = {"nse_cm": [], "bse_cm": []}
            for stock in watchlist["stocks"]:
                if stock["instrument_token"]:
                    quote_batches["nse_cm"].append(stock["instrument_token"])
            for index in watchlist["indices"]:
                if index["instrument_token"]:
                    quote_batches[index["exchange_segment"]].append(index["instrument_token"])

            quote_by_key: dict[tuple[str, str], dict[str, Any]] = {}
            for segment, tokens in quote_batches.items():
                if not tokens:
                    continue
                # The LTP-only response omits day change and percentage fields.
                # Fetch the full quote snapshot so the watchlist can show them
                # immediately, including outside live-feed market hours.
                batch_quotes = self.get_quotes(tokens, exchange_segment=segment, quote_type="all")["quotes"]
                for quote in batch_quotes:
                    quote_by_key[(segment, quote["instrument_token"])] = quote

            for stock in watchlist["stocks"]:
                quote = quote_by_key.get(("nse_cm", stock["instrument_token"]))
                if quote:
                    stock.update({key: quote[key] for key in ("ltp", "change", "change_pct")})
            for index in watchlist["indices"]:
                quote = quote_by_key.get((index["exchange_segment"], index["instrument_token"]))
                if quote:
                    index.update({key: quote[key] for key in ("ltp", "change", "change_pct")})
                else:
                    index.update({"ltp": None, "change": None, "change_pct": None})

            watchlist["updated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
            return watchlist
        except KotakClientError:
            raise
        except Exception as exc:
            raise KotakClientError(f"Watchlist quote fetch failed: {exc}") from exc

    async def watchlist_tick_stream(self, indices_only: bool = False) -> AsyncIterator[dict[str, Any]]:
        """Yield live Kotak SFeed price and market-status events for the watchlist."""
        self.ensure_logged_in()
        configuration = self.client.configuration
        access_token = getattr(configuration, "edit_token", None) or self.session.trade_token
        sid = getattr(configuration, "edit_sid", None) or self.session.edit_sid
        if not self.config.get("ucc") or not access_token or not sid:
            raise KotakClientError("Kotak session is missing credentials required by the live market feed.")

        try:
            catalog = await asyncio.to_thread(self._watchlist_catalog, True) if indices_only else await asyncio.to_thread(self._watchlist_catalog)
        except Exception as exc:
            raise KotakClientError(f"Could not prepare live watchlist subscriptions: {exc}") from exc

        stock_by_token = {
            (stock["exchange_segment"], stock["instrument_token"]): stock["symbol"]
            for stock in catalog["stocks"]
            if stock["instrument_token"]
        }
        index_symbols = {
            "NIFTY50": "NIFTY 50",
            "NIFTYBANK": "NIFTY BANK",
            "BANKNIFTY": "NIFTY BANK",
            "SENSEX": "SENSEX",
        }
        stock_tokens = [WsToken(segment, token) for segment, token in stock_by_token]
        index_tokens = [
            WsToken("nse_cm", "Nifty 50"),
            WsToken("nse_cm", "Nifty Bank"),
            WsToken("bse_cm", "SENSEX"),
        ]

        status_events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        feed = SFeedWebSocket(
            access_token=access_token,
            sid=sid,
            ucc=self.config["ucc"],
            url=self.session.feed_url or SFEED_WEBSOCKET_URL,
        )
        stream_state = "partial" if catalog.get("stock_token_count", 0) < catalog.get("constituent_count", 0) else "live"
        feed.on_connect = lambda: status_events.put_nowait({"type": "status", "state": stream_state})
        feed.on_disconnect = lambda: status_events.put_nowait({"type": "status", "state": "reconnecting"})
        feed.on_error = lambda error: logger.warning("Kotak SFeed error: %s", type(error).__name__)

        async with feed:
            if stock_tokens:
                await feed.subscribe_scrips_lite(stock_tokens)
            await feed.subscribe_index(index_tokens)
            await feed.subscribe_exchange()
            yield {
                "type": "status",
                "state": stream_state,
                "message": catalog.get("catalog_warning"),
            }

            next_message = asyncio.create_task(feed.__anext__())
            next_status = asyncio.create_task(status_events.get())
            try:
                while True:
                    done, _ = await asyncio.wait(
                        {next_message, next_status},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if next_status in done:
                        yield next_status.result()
                        next_status = asyncio.create_task(status_events.get())
                    if next_message in done:
                        try:
                            message = next_message.result()
                        except StopAsyncIteration:
                            break
                        next_message = asyncio.create_task(feed.__anext__())

                        if isinstance(message, SFeedScripLite):
                            symbol = stock_by_token.get((message.exchange_segment, message.instrument_token))
                            if symbol:
                                yield {
                                    "type": "quote",
                                    "symbol": symbol,
                                    "ltp": message.last_traded_price,
                                    "change": message.net_change,
                                    "change_pct": message.net_change_percent,
                                    "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                }
                        elif isinstance(message, SFeedIndex):
                            normalized_name = "".join(character for character in message.name.upper() if character.isalnum())
                            symbol = index_symbols.get(normalized_name)
                            if symbol:
                                yield {
                                    "type": "quote",
                                    "symbol": symbol,
                                    "ltp": message.last_traded_price,
                                    "change": message.change,
                                    "change_pct": message.net_change_percent,
                                    "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                }
                        elif isinstance(message, SFeedMarketStatus):
                            yield {
                                "type": "market_status",
                                "exchange_segment": message.exchange_segment,
                                "status": message.status,
                                "status_code": message.status_code,
                            }
            finally:
                for task in (next_message, next_status):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(next_message, next_status, return_exceptions=True)

    async def option_chain_tick_stream(
        self, tokens: list[dict[str, str]]
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield live option ticks for the currently displayed chain."""
        self.ensure_logged_in()
        configuration = self.client.configuration
        access_token = getattr(configuration, "edit_token", None) or self.session.trade_token
        sid = getattr(configuration, "edit_sid", None) or self.session.edit_sid
        if not self.config.get("ucc") or not access_token or not sid:
            raise KotakClientError("Kotak session is missing credentials required by the live market feed.")

        ws_tokens = [
            WsToken(token["exchange_segment"], token["instrument_token"])
            for token in tokens
        ]
        if not ws_tokens:
            raise KotakClientError("No option tokens were provided for the live price feed.")

        feed = SFeedWebSocket(
            access_token=access_token,
            sid=sid,
            ucc=self.config["ucc"],
            url=self.session.feed_url or SFEED_WEBSOCKET_URL,
        )
        async with feed:
            await feed.subscribe_scrips_lite(ws_tokens)
            yield {"type": "status", "state": "connected"}
            async for message in feed:
                if isinstance(message, SFeedScripLite):
                    yield {
                        "type": "quote",
                        "exchange_segment": message.exchange_segment,
                        "instrument_token": message.instrument_token,
                        "ltp": message.last_traded_price,
                        "change": message.net_change,
                        "change_pct": message.net_change_percent,
                        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    }

    async def position_tick_stream(
        self, tokens: list[dict[str, str]]
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield initial and streaming LTP updates for open position instruments."""
        self.ensure_logged_in()
        configuration = self.client.configuration
        access_token = getattr(configuration, "edit_token", None) or self.session.trade_token
        sid = getattr(configuration, "edit_sid", None) or self.session.edit_sid
        if not self.config.get("ucc") or not access_token or not sid:
            raise KotakClientError("Kotak session is missing credentials required by the live market feed.")

        ws_tokens = [
            WsToken(token["exchange_segment"], token["instrument_token"])
            for token in tokens
        ]
        symbol_by_token = {
            (token["exchange_segment"], token["instrument_token"]): token["symbol"]
            for token in tokens
        }
        if not ws_tokens:
            raise KotakClientError("No open-position instrument tokens were provided for the live price feed.")

        feed = SFeedWebSocket(
            access_token=access_token,
            sid=sid,
            ucc=self.config["ucc"],
            url=self.session.feed_url or SFEED_WEBSOCKET_URL,
        )
        async with feed:
            yield {"type": "status", "state": "connected"}

            tokens_by_segment: dict[str, list[str]] = {}
            for token in tokens:
                tokens_by_segment.setdefault(token["exchange_segment"], []).append(token["instrument_token"])
            for segment, instrument_tokens in tokens_by_segment.items():
                try:
                    snapshot = await asyncio.to_thread(
                        self.get_quotes,
                        instrument_tokens,
                        segment,
                        "ltp",
                    )
                except KotakClientError as exc:
                    logger.warning("Position LTP snapshot unavailable for %s: %s", segment, str(exc)[:180])
                    continue
                for quote in snapshot.get("quotes", []):
                    key = (segment, str(quote.get("instrument_token", "")))
                    symbol = symbol_by_token.get(key)
                    if symbol and quote.get("ltp", 0) > 0:
                        yield {
                            "type": "quote",
                            "source": "snapshot",
                            "symbol": symbol,
                            "instrument_token": key[1],
                            "exchange_segment": segment,
                            "ltp": quote["ltp"],
                            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                        }

            await feed.subscribe_scrips_lite(ws_tokens)
            async for message in feed:
                if isinstance(message, SFeedScripLite):
                    key = (str(message.exchange_segment).lower(), str(message.instrument_token))
                    symbol = symbol_by_token.get(key)
                    if symbol:
                        yield {
                            "type": "quote",
                            "source": "stream",
                            "symbol": symbol,
                            "instrument_token": message.instrument_token,
                            "exchange_segment": message.exchange_segment,
                            "ltp": message.last_traded_price,
                            "change": message.net_change,
                            "change_pct": message.net_change_percent,
                            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                        }

    def _nearest_banknifty_future(self) -> dict[str, Any]:
        """Resolve the current BANKNIFTY index future from Kotak's live master."""
        today = datetime.now().date()
        candidates: list[tuple[datetime, dict[str, Any]]] = []
        sources: list[list[dict[str, Any]]] = []
        # Do not use SDK search_scrip here: it downloads/parses the entire NFO
        # CSV synchronously and continues after a caller timeout. The wrapper's
        # direct master loader has bounded network requests and caching.
        try:
            sources.append(self._load_scrip_master("nse_fo"))
        except Exception as exc:
            logger.warning("BANKNIFTY futures master load failed: %s", type(exc).__name__)

        for rows in sources:
            for row in rows:
                name = str(row.get("pSymbolName") or row.get("symbol") or "").upper().replace(" ", "")
                name = name.replace("NIFTYBANK", "BANKNIFTY")
                instrument_type = str(row.get("pInstType") or row.get("instrument_type") or "").upper()
                expiry = _nse_fo_row_expiry(row)
                token = str(row.get("pSymbol") or row.get("instrument_token") or row.get("token") or "").strip()
                if name == "BANKNIFTY" and instrument_type.startswith("FUT") and token and expiry and expiry.date() >= today:
                    candidates.append((expiry, row))
        if not candidates:
            raise KotakClientError(
                "Kotak returned no current BANKNIFTY future. Please refresh the broker session and confirm NFO market-data access."
            )
        return min(candidates, key=lambda item: item[0])[1]

    async def banknifty_future_tick_stream(self) -> AsyncIterator[dict[str, Any]]:
        """Yield full live ticks for the nearest BANKNIFTY future, including volume."""
        self.ensure_logged_in()
        india_now = datetime.now(ZoneInfo("Asia/Kolkata"))
        if india_now.weekday() >= 5 or not (clock_time(9, 15) <= india_now.time() < clock_time(15, 30)):
            yield {
                "type": "status",
                "state": "market_closed",
                "message": "NSE is closed. The paper agent will receive live BANKNIFTY futures ticks on the next trading day, 09:15–15:30 IST.",
            }
            return
        configuration = self.client.configuration
        access_token = getattr(configuration, "edit_token", None) or self.session.trade_token
        sid = getattr(configuration, "edit_sid", None) or self.session.edit_sid
        if not self.config.get("ucc") or not access_token or not sid:
            raise KotakClientError("Kotak session is missing credentials required by the live market feed.")

        contract = await asyncio.to_thread(self._nearest_banknifty_future)
        token = str(contract.get("pSymbol") or contract.get("instrument_token"))
        trading_symbol = str(contract.get("pTrdSymbol") or contract.get("trading_symbol") or token)
        lot_size = _integer(contract.get("lLotSize") or contract.get("lot_size"), 1)
        feed = SFeedWebSocket(
            access_token=access_token,
            sid=sid,
            ucc=self.config["ucc"],
            url=self.session.feed_url or SFEED_WEBSOCKET_URL,
        )
        async with feed:
            await feed.subscribe_scrips([WsToken("nse_fo", token)])
            yield {"type": "status", "state": "connected", "symbol": trading_symbol, "instrument_token": token, "lot_size": lot_size}
            async for message in feed:
                if isinstance(message, SFeedScrip) and message.instrument_token == token:
                    yield {
                        "type": "quote",
                        "symbol": trading_symbol,
                        "instrument_token": token,
                        "ltp": message.last_traded_price,
                        "volume": message.volume_traded_today,
                        "last_trade_time": message.last_trade_time,
                        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    }

    def quote_by_instrument_tokens(self, instrument_tokens: List[Dict[str, Any]], quote_type: str = "ltp") -> Dict[str, Any]:
        self.ensure_logged_in()
        return self.client.quotes(instrument_tokens=instrument_tokens, quote_type=quote_type)

    def place_order(
        self,
        exchange_segment: str,
        product: str,
        order_type: str,
        transaction_type: str,
        quantity: int,
        price: float | None = None,
        amo: str = "NO",
        trading_symbol: str | None = None,
        validity: str = "DAY",
        trigger_price: float | None = None,
        tag: str | None = None,
        scrip_token: str | None = None,
        client_order_id: str | None = None,
    ) -> Dict[str, Any]:
        """Place an order through the SDK wrapper."""
        self.ensure_logged_in()
        normalized_amo = str(amo or "NO").strip().upper()
        if normalized_amo not in {"YES", "NO"}:
            raise KotakClientError("Order placement failed: AMO must be YES or NO.")
        normalized_side = {"BUY": "B", "SELL": "S", "Buy": "B", "Sell": "S"}.get(transaction_type, transaction_type)
        # Kotak treats `ig` as the client order ID. The UI's tag is a stable
        # order label, so add a per-submission suffix to keep later orders from
        # being rejected as duplicate client order IDs.
        if client_order_id is None:
            tag_prefix = "".join(character for character in str(tag or "terminal").upper() if character.isalnum())[:3] or "ORD"
            client_order_id = f"{tag_prefix}{uuid.uuid4().hex[:12]}"
        elif not client_order_id.isascii() or not client_order_id.isalnum() or not 1 <= len(client_order_id) <= 20:
            raise KotakClientError("Order placement failed: invalid durable client order ID.")
        result = kotak_mail.broker_action(self.client.place_order, "Place order",
            exchange_segment=exchange_segment,
            product=product,
            price=str(price if price is not None else 0),
            order_type=order_type,
            quantity=str(quantity),
            validity=validity,
            trading_symbol=trading_symbol or "",
            transaction_type=normalized_side,
            amo=normalized_amo,
            disclosed_quantity="0",
            market_protection="0",
            pf="N",
            trigger_price=str(trigger_price if trigger_price is not None else 0),
            tag=client_order_id,
            scrip_token=scrip_token,
        )
        if isinstance(result, dict):
            broker_code = str(result.get("stCode", ""))
            if broker_code in {"100008", "1037"}:
                logger.warning(
                    "Kotak order rejected: client_order_id=%r http_status=%r stCode=%r stat=%r errMsg=%r",
                    client_order_id,
                    result.get("_http_status"),
                    result.get("stCode"),
                    result.get("stat"),
                    result.get("errMsg"),
                )
            if broker_code == "100008":
                raise KotakClientError(
                    "Order placement failed: Kotak Neo rejected this server's public IP. "
                    "Add a static IP under Kotak Neo > More > Trade API > your application > Add IP, "
                    "then sign in again from that same network."
                )
            if broker_code == "1037":
                raise KotakClientError(
                    "Order placement failed: Kotak Neo says the API authentication was created from a "
                    "different public IP than the order request. Whitelist the current public IP and "
                    "authenticate again from that same environment."
                )
        if isinstance(result, dict) and (
            result.get("Error")
            or result.get("Error Message")
            or result.get("error")
            or result.get("errMsg")
            or result.get("emsg")
            or result.get("rejRsn")
            or str(result.get("stat", "")).lower() in {"not_ok", "failed", "failure"}
        ):
            broker_error = result.get("error")
            if isinstance(broker_error, list) and broker_error:
                first_error = broker_error[0]
                if isinstance(first_error, dict):
                    broker_error = first_error.get("message") or first_error.get("error")
            elif hasattr(broker_error, "reason"):
                broker_error = (
                    f"{type(broker_error).__name__}(status={getattr(broker_error, 'status', None)}, "
                    f"reason={getattr(broker_error, 'reason', None)})"
                )
            elif broker_error is not None:
                broker_error = repr(broker_error)[:300]
            logger.warning(
                "Kotak order rejected: client_order_id=%r http_status=%r stCode=%r stat=%r errMsg=%r error=%r",
                client_order_id,
                result.get("_http_status"),
                result.get("stCode"),
                result.get("stat"),
                result.get("errMsg") or result.get("message"),
                broker_error,
            )
            error = result.get("Error") or result.get("Error Message") or result.get("error") or result.get("errMsg") or result.get("emsg") or result.get("rejRsn")
            if isinstance(error, str):
                error_text = error
            elif isinstance(error, dict):
                error_text = str(error.get("message") or error.get("error") or error.get("reason") or repr(error))
            else:
                error_text = repr(error)
            if "error from core" in error_text.strip().lower():
                broker_detail = str(result.get("stat") or "").strip()
                if broker_detail and broker_detail.lower() not in {"not_ok", "failed", "failure"}:
                    error_text = broker_detail
            if "login manager is down" in error_text.lower():
                raise KotakClientError(
                    "Order placement failed: Kotak Neo's after-market order service is unavailable right now. "
                    "Kotak rejected the request; no order was placed. Retry AMO later, or place a regular order "
                    "during market hours."
                )
            raise KotakClientError(f"Order placement failed: {error_text}")
        order_record = _records(result)[0] if _records(result) else result if isinstance(result, dict) else {}
        order_id = str(_first_value(order_record, "orderId", "orderID", "order_id", "nOrdNo", default=""))
        status = str(_first_value(order_record, "orderStatus", "status", "ordSt", default="submitted")).upper()
        if not order_id:
            raise KotakClientError("Order placement failed: broker returned no order ID. Check the broker response and order parameters.")
        return {"order_id": order_id, "status": status, "raw": result}

    def modify_order(self, order_id: str, **kwargs: Any) -> Dict[str, Any]:
        """Modify an existing order via the SDK wrapper."""
        self.ensure_logged_in()
        return kotak_mail.broker_action(self.client.modify_order, "Modify order", order_id=order_id, **kwargs)

    def cancel_order(self, order_id: str, amo: str = "NO") -> Dict[str, Any]:
        """Cancel one order via the SDK wrapper."""
        self.ensure_logged_in()
        return kotak_mail.broker_action(self.client.cancel_order, "Cancel order", order_id=order_id, amo=amo)

    def get_order_book(self) -> Dict[str, Any]:
        """Fetch open / pending / historical order state."""
        self.ensure_logged_in()
        return self.client.order_report()

    def get_trade_book(self) -> Dict[str, Any]:
        """Fetch executed trades."""
        self.ensure_logged_in()
        return self.client.trade_report()

    def get_positions(self, kind: str = "net") -> Dict[str, Any]:
        """Fetch day + net positions."""
        self.ensure_logged_in()
        try:
            result = self.client.positions()
            
            # Normalize broker response to frontend format
            if isinstance(result, dict):
                # Check if broker returned "No Data" error
                if result.get("stCode") == 5203 or result.get("errMsg") == "No Data":
                    return {"positions": []}
                
                raw_positions = _records(result)
            elif isinstance(result, list):
                raw_positions = result
            else:
                return {"positions": []}
            
            # Neo's current positions endpoint can return fill-shaped rows
            # (sym/trdSym, trnsTp, fldQty) rather than a pre-aggregated net
            # position. Combine those fills so executed quantities are visible
            # in the terminal's Positions panel.
            positions_by_identity: dict[tuple[str, str, str], dict[str, Any]] = {}
            for p in raw_positions:
                symbol = str(_first_value(
                    p,
                    "displaySymbol",
                    "tradingSymbol",
                    "pTrdSymbol",
                    "trdSym",
                    "sym",
                    "symbol",
                    "scripName",
                    "commonScripCode",
                    default="",
                )).strip()
                if not symbol:
                    continue

                exchange_segment = str(_first_value(p, "exSeg", "exchange_segment", "exchangeSegment", default="nse_cm")).strip().lower()
                product = str(_first_value(p, "product", "prod", "pCode", "productCode", "prd", default="")).strip().upper()
                instrument_token = str(_first_value(p, "tok", "pSymbol", "instrument_token", "instrumentToken", default="")).split("|")[-1].strip()
                display_lot_size = 1
                component_fields = ("cfBuyQty", "flBuyQty", "cfSellQty", "flSellQty")
                if any(field in p and p[field] not in (None, "") for field in component_fields):
                    order_qty = (
                        _integer(p.get("cfBuyQty"))
                        + _integer(p.get("flBuyQty"))
                        - _integer(p.get("cfSellQty"))
                        - _integer(p.get("flSellQty"))
                    )
                    lot_size = _number(_first_value(p, "lotSz", "lotSize", default=1), 1)
                    if exchange_segment.endswith("_fo") and lot_size > 1 and lot_size.is_integer():
                        display_lot_size = int(lot_size)
                else:
                    net_qty = _first_value(p, "netQty", "netQuantity", "netPosition", "net_position", default=None)
                    if net_qty is not None:
                        # Net quantities already carry their direction; a side
                        # field may describe the most recent fill, not the net.
                        order_qty = _integer(net_qty)
                    else:
                        raw_qty = _first_value(p, "qty", "quantity", default=None)
                        fill_qty = _first_value(p, "fldQty", "filledQty", "filledQuantity", "tradeQty", default=None)
                        side = str(_first_value(p, "trnsTp", "transactionType", "side", default="")).strip().upper()
                        if fill_qty is not None or raw_qty is not None:
                            # fldQty is the executed quantity even when qty
                            # contains the larger submitted order quantity.
                            order_qty = _integer(fill_qty if fill_qty is not None else raw_qty)
                            if side in {"S", "SELL"}:
                                order_qty = -abs(order_qty)
                            elif side in {"B", "BUY"}:
                                order_qty = abs(order_qty)
                            elif fill_qty is not None and order_qty:
                                raise KotakClientError(f"Cannot determine the side of a position fill for {symbol}.")
                        else:
                            order_qty = _integer(p.get("buyQty")) - _integer(p.get("sellQty"))

                if order_qty == 0:
                    continue

                position = positions_by_identity.setdefault(
                    (symbol, exchange_segment, product),
                    {
                        "symbol": symbol,
                        "exchange_segment": exchange_segment,
                        "instrument_token": instrument_token,
                        "product": product,
                        "display_lot_size": display_lot_size,
                        "order_quantity": 0,
                        "buy_qty": 0,
                        "buy_value": 0.0,
                        "sell_qty": 0,
                        "sell_value": 0.0,
                        "current_price": 0.0,
                        "pnl": 0.0,
                        "pnl_pct": 0.0,
                    },
                )
                if position["instrument_token"] and instrument_token and position["instrument_token"] != instrument_token:
                    raise KotakClientError(f"Conflicting instrument tokens for position {symbol} ({exchange_segment}, {product}).")
                if not position["instrument_token"]:
                    position["instrument_token"] = instrument_token
                if position["display_lot_size"] != display_lot_size:
                    # Mixed response shapes must never add lots to units.
                    position["display_lot_size"] = 1
                avg_price = _number(_first_value(
                    p,
                    "avgPrc",
                    "avgPrice",
                    "averagePrice",
                    "buyAvgPrice",
                    "sellAvgPrice",
                ))
                if not avg_price and exchange_segment == "nse_fo" and product == "NRML":
                    avg_price = _carried_option_buy_price(p)
                if order_qty > 0:
                    position["buy_qty"] += order_qty
                    position["buy_value"] += order_qty * avg_price
                else:
                    position["sell_qty"] += abs(order_qty)
                    position["sell_value"] += abs(order_qty) * avg_price
                position["order_quantity"] += order_qty
                position["current_price"] = position["current_price"] or _number(
                    _first_value(p, "lastRate", "ltp", "lastPrice", "closingPrice")
                )
                position["pnl"] += _number(
                    _first_value(p, "mtom", "pnl", "unrealisedGainLoss", "unrealizedGainLoss")
                )
                position["pnl_pct"] = _number(
                    _first_value(p, "mtomPct", "pnlPct", "pnlPercentage"),
                    position["pnl_pct"],
                )

            missing_by_segment: dict[str, list[dict[str, Any]]] = {}
            for position in positions_by_identity.values():
                if position["order_quantity"] and not position["instrument_token"]:
                    segment = position["exchange_segment"]
                    if segment in {"nse_cm", "bse_cm", "nse_fo", "bse_fo"}:
                        missing_by_segment.setdefault(segment, []).append(position)

            for segment, missing_positions in missing_by_segment.items():
                try:
                    master_rows = self._load_scrip_master(segment)
                except KotakClientError as exc:
                    logger.warning("Could not resolve position tokens for %s: %s", segment, str(exc)[:180])
                    continue
                for position in missing_positions:
                    symbol_key = position["symbol"].upper()
                    match = next((row for row in master_rows if str(_first_value(
                        row, "pTrdSymbol", "trading_symbol", "trdSym", "symbol", default=""
                    )).upper() == symbol_key), None)
                    if not match and symbol_key.endswith("-EQ"):
                        base_symbol = symbol_key[:-3]
                        match = next((row for row in master_rows if
                            str(_first_value(row, "pSymbolName", "symbol_name", "symbol", default="")).upper() == base_symbol
                            and str(_first_value(row, "pGroup", "series", "pSeries", default="EQ")).upper() in {"EQ", "BL"}
                        ), None)
                    if match:
                        position["instrument_token"] = str(_first_value(
                            match, "pSymbol", "instrument_token", "token", default=""
                        )).split("|")[-1]

            positions = []
            for position in positions_by_identity.values():
                net_units = position["order_quantity"]
                if net_units == 0:
                    continue
                lot_size = position["display_lot_size"]
                position["qty"] = net_units // lot_size if net_units % lot_size == 0 else net_units / lot_size
                if net_units > 0 and position["buy_qty"]:
                    position["avg_price"] = position["buy_value"] / position["buy_qty"]
                elif net_units < 0 and position["sell_qty"]:
                    position["avg_price"] = position["sell_value"] / position["sell_qty"]
                else:
                    position["avg_price"] = 0.0
                positions.append({
                    "symbol": position["symbol"],
                    "qty": position["qty"],
                    "order_quantity": position["order_quantity"],
                    "avg_price": position["avg_price"],
                    "current_price": position["current_price"],
                    "pnl": position["pnl"],
                    "pnl_pct": position["pnl_pct"],
                    "exchange_segment": position["exchange_segment"],
                    "instrument_token": position["instrument_token"],
                    "product": position["product"],
                })

            return {"positions": positions}
        except Exception as exc:
            raise KotakClientError(f"Positions fetch failed: {exc}") from exc

    def get_holdings(self) -> Dict[str, Any]:
        """Fetch portfolio holdings."""
        self.ensure_logged_in()
        try:
            result = self.client.holdings()
            
            # Normalize broker response to frontend format
            if isinstance(result, dict):
                raw_holdings = _records(result)
            elif isinstance(result, list):
                raw_holdings = result
            else:
                return {"holdings": []}
            
            holdings = []
            for h in raw_holdings:
                quantity = _integer(_first_value(h, "quantity", "qty", default=0))
                average_price = _number(_first_value(h, "averagePrice", "avgPrice", "avgPrc", default=0))
                holding_cost = _number(_first_value(h, "holdingCost", "costValue", "investmentValue", default=0))
                if holding_cost <= 0 and quantity and average_price > 0:
                    holding_cost = average_price * quantity
                if average_price <= 0 and quantity and holding_cost > 0:
                    average_price = holding_cost / quantity

                current_price = _number(_first_value(h, "closingPrice", "lastPrice", "ltp", "lastRate", default=0))
                market_value = _number(_first_value(h, "mktValue", "marketValue", "currentValue", default=0))
                if market_value <= 0 and current_price > 0 and quantity:
                    market_value = current_price * quantity
                if current_price <= 0 and market_value > 0 and quantity:
                    current_price = market_value / quantity

                # Kotak's holdings response gives cost and market value rather
                # than a dedicated P&L field. Use those values as the source of
                # truth, with averagePrice as a fallback when holdingCost is absent.
                pnl = market_value - holding_cost
                pnl_pct = pnl / holding_cost * 100 if holding_cost > 0 else 0.0
                holding = {
                    "symbol": _first_value(h, "displaySymbol", "symbol", "commonScripCode", default=""),
                    "qty": quantity,
                    "avg_price": average_price,
                    "current_price": current_price,
                    "value": market_value,
                    "cost_value": holding_cost,
                    "pnl": pnl,
                    "pnl_pct": pnl_pct,
                }
                holdings.append(holding)
            
            return {"holdings": holdings}
        except Exception as exc:
            raise KotakClientError(f"Holdings fetch failed: {exc}") from exc

    def get_margin_and_funds(self) -> Dict[str, Any]:
        """Return available funds and margin values from Kotak's RMS limits."""
        self.ensure_logged_in()
        try:
            result = self.client.limits(segment="ALL", exchange="ALL", product="ALL")
            if not isinstance(result, (dict, list)):
                raise KotakClientError("Kotak returned an invalid limits response.")

            records = _records(result)
            if not records:
                raise KotakClientError("Kotak returned no account limits.")
            limit_record = records[0]

            for response_record in (result, limit_record):
                if not isinstance(response_record, dict):
                    continue
                error = _first_value(
                    response_record,
                    "Error Message",
                    "Error",
                    "error",
                    "emsg",
                    "errMsg",
                    default=None,
                )
                if error:
                    raise KotakClientError(f"Kotak limits request failed: {error}")

                status = str(
                    _first_value(response_record, "stat", "status", default="")
                ).strip().lower()
                if status and status not in {"ok", "success", "200"}:
                    raise KotakClientError(f"Kotak limits request returned status: {status}")

            # Kotak's v2 Limits response reports the remaining margin as Net.
            available_raw = _first_value(
                limit_record,
                "Net",
                "net",
                "AvailableMargin",
                "availableMargin",
                "available",
                "availableCash",
                "AvailableCash",
                default=None,
            )
            available = _optional_number(available_raw)
            if available is None:
                raise KotakClientError("Kotak limits response did not include a valid available-margin value.")

            margin_used_raw = _first_value(
                limit_record,
                "MarginUsed",
                "MarginUsedPrsnt",
                "marginUsed",
                "AmountUtilizedPrsnt",
                "AmtUntilizedPrsnt",
                "utilised",
                "Utilised",
                "utilized",
                "Utilized",
                default=None,
            )
            margin_used = _optional_number(margin_used_raw)
            if margin_used is None:
                raise KotakClientError("Kotak limits response did not include a valid MarginUsed value.")

            gross_raw = _first_value(
                limit_record,
                "GrossMarginAvailable",
                "grossMarginAvailable",
                "gross",
                "Gross",
                "CollateralValue",
                "collateralValue",
                default=None,
            )
            gross = _optional_number(gross_raw)
            if gross is None:
                # If Kotak omits a gross field, restore the utilized amount to Net.
                gross = available + margin_used

            realized_pnl = _optional_number(
                _first_value(limit_record, "RealizedMtomPrsnt", "realizedMtom", default=None)
            ) or 0.0
            unrealized_pnl = _optional_number(
                _first_value(limit_record, "UnrealizedMtomPrsnt", "unrealizedMtom", default=None)
            ) or 0.0

            return {
                "available": available,
                "utilised": margin_used,
                "gross": gross,
                "pnl": realized_pnl + unrealized_pnl,
            }
        except KotakClientError:
            raise
        except Exception as exc:
            raise KotakClientError(f"Margin fetch failed: {exc}") from exc

    def search_instruments(self, query: str, exchange: str = "NSE") -> Dict[str, Any]:
        """Search instruments by symbol or fuzzy match with a practical fallback."""
        search_key = (query or "").strip()
        if exchange.upper() == "OPTIONS":
            self.ensure_logged_in()
            if not search_key:
                return {"results": []}
            rows = self._load_scrip_master("nse_fo")
            if self._scrip_master_warnings.get("nse_fo"):
                raise KotakClientError("Current option contracts are unavailable. Please retry when the instrument master is available.")
            today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
            matches = []
            for row in rows:
                option_type = str(row.get("pOptionType") or "").upper()
                if option_type not in {"CE", "PE"}:
                    continue
                symbol = str(row.get("pTrdSymbol") or "")
                underlying = str(row.get("pSymbolName") or "")
                if not all(word in f"{underlying} {symbol}".upper() for word in search_key.upper().split()):
                    continue
                parsed_expiry = _nse_fo_row_expiry(row)
                expiry_date = parsed_expiry.date() if parsed_expiry else None
                lot_size = _integer(row.get("lLotSize"), 0)
                token = str(row.get("pSymbol") or "")
                if not expiry_date or expiry_date < today or lot_size <= 0 or not token or not symbol:
                    continue
                matches.append({"symbol": symbol, "trading_symbol": symbol,
                    "name": f"{underlying} · {expiry_date.isoformat()} · {option_type} · Lot {lot_size}",
                    "exchange": "NFO", "exchange_segment": "nse_fo",
                    "instrument_token": token, "lot_size": lot_size, "expiry": expiry_date.isoformat()})
            matches.sort(key=lambda item: (item["expiry"], item["symbol"]))
            return {"results": matches[:100], "message": "Showing first 100 contracts; add strike or CE/PE to narrow results." if len(matches) > 100 else ""}
        exchange_segment = {
            "NSE": "nse_cm",
            "BSE": "bse_cm",
            "NFO": "nse_fo",
        }.get(exchange.upper(), "nse_cm")

        try:
            self.ensure_logged_in()
            result = self.client.search_scrip(exchange_segment=exchange_segment, symbol=search_key)
            
            # Normalize broker response to frontend format
            results = []
            raw_results = []
            
            if isinstance(result, list):
                raw_results = result
            elif isinstance(result, dict):
                # Handle different possible response formats from broker
                if "results" in result and isinstance(result["results"], list):
                    raw_results = result["results"]
                elif "data" in result and isinstance(result["data"], list):
                    raw_results = result["data"]
                elif isinstance(result, dict) and "message" not in result and "error" not in result:
                    raw_results = [result]
            
            # Normalize each result using broker field names
            for item in raw_results:
                if not isinstance(item, dict):
                    continue
                    
                normalized_item = {
                    "symbol": item.get("pSymbolName") or item.get("symbol") or item.get("displaySymbol") or item.get("pTrdSymbol") or "",
                    "trading_symbol": item.get("pTrdSymbol") or item.get("trading_symbol") or item.get("symbol") or "",
                    "name": item.get("pSymbolName") or item.get("name") or item.get("pDesc") or "",
                    "exchange": "NSE",
                    "instrument_token": str(item.get("pSymbol") or item.get("instrument_token") or item.get("token") or ""),
                    "exchange_segment": item.get("pExchSeg") or exchange_segment,
                }
                
                if normalized_item["symbol"]:
                    results.append(normalized_item)
            
            if results:
                return {"results": results}
            
            # If broker returned nothing, try fallback
            fallback = self._fallback_search(search_key, exchange_segment)
            return {"results": fallback, "message": "No data found with the given search information.Please try with other combinations." if not fallback else ""}
            
        except Exception as exc:
            fallback = self._fallback_search(search_key, exchange_segment)
            return {"results": fallback, "message": f"Error during search: {exc}" if not fallback else ""}

    def _fallback_search(self, query: str, exchange_segment: str) -> List[Dict[str, Any]]:
        """Fallback symbol catalog to keep the terminal usable when broker search is empty."""
        aliases = {
            "nifty 50": "NIFTY 50",
            "nifty50": "NIFTY 50",
            "banknifty": "BANKNIFTY",
            "bank nifty": "BANKNIFTY",
            "reliance": "RELIANCE",
            "infy": "INFY",
            "tcs": "TCS",
            "icici": "ICICIBANK",
            "sbin": "SBIN",
            "hdfc": "HDFCBANK",
            "ltim": "LTIM",
            "axis": "AXISBANK",
        }

        normalized = query.lower().strip()
        symbol = aliases.get(normalized, query.upper().strip())

        catalog = [
            {"symbol": "NIFTY 50", "name": "Nifty 50 Index", "exchange": "NSE", "instrument_token": "", "exchange_segment": "nse_cm"},
            {"symbol": "BANKNIFTY", "name": "Bank Nifty Index", "exchange": "NSE", "instrument_token": "", "exchange_segment": "nse_cm"},
            {"symbol": "RELIANCE", "trading_symbol": "RELIANCE-EQ", "name": "Reliance Industries", "exchange": "NSE", "instrument_token": "2885", "exchange_segment": "nse_cm"},
            {"symbol": "TCS", "trading_symbol": "TCS-EQ", "name": "Tata Consultancy Services", "exchange": "NSE", "instrument_token": "11536", "exchange_segment": "nse_cm"},
            {"symbol": "INFY", "trading_symbol": "INFY-EQ", "name": "Infosys", "exchange": "NSE", "instrument_token": "1594", "exchange_segment": "nse_cm"},
            {"symbol": "HDFCBANK", "trading_symbol": "HDFCBANK-EQ", "name": "HDFC Bank", "exchange": "NSE", "instrument_token": "1333", "exchange_segment": "nse_cm"},
            {"symbol": "ICICIBANK", "trading_symbol": "ICICIBANK-EQ", "name": "ICICI Bank", "exchange": "NSE", "instrument_token": "4963", "exchange_segment": "nse_cm"},
            {"symbol": "SBIN", "trading_symbol": "SBIN-EQ", "name": "State Bank of India", "exchange": "NSE", "instrument_token": "3045", "exchange_segment": "nse_cm"},
        ]

        if not normalized:
            return catalog[:5]

        matches = [entry for entry in catalog if normalized in entry["symbol"].lower() or normalized in entry["name"].lower()]
        if not matches and symbol:
            matches = [entry for entry in catalog if entry["symbol"].startswith(symbol[:4]) or symbol in entry["symbol"]]
        return matches

    def _option_contract_search(self, segment: str, symbol: str, expiry: str | None):
        """Cache contract metadata only; option-chain quotes always remain fresh."""
        key = (segment, symbol, expiry, datetime.now(ZoneInfo("Asia/Kolkata")).date())
        now = time.monotonic()
        cache = getattr(self, "_option_contract_cache", {})
        cached = cache.get(key)
        if cached and now - cached[0] < 300:
            return cached[1]
        result = self.client.search_scrip(
            exchange_segment=segment, symbol=symbol, expiry=expiry,
            option_type="", strike_price="",
        )
        records = result if isinstance(result, list) else (
            result.get("results") or result.get("data") if isinstance(result, dict) else None
        )
        failed = isinstance(result, dict) and any(result.get(field) for field in ("error", "Error", "Error Message", "message"))
        if isinstance(records, list) and records and not failed:
            # Bound retained metadata, including old expiry/date selections.
            cache = {k: v for k, v in cache.items() if now - v[0] < 300}
            if len(cache) >= 32:
                cache.pop(next(iter(cache)))
            cache[key] = (time.monotonic(), result)
            self._option_contract_cache = cache
        return result

    def get_option_chain(self, symbol: str, expiry: str | None = None) -> Dict[str, Any]:
        """Fetch option chain information for index / F&O instruments."""
        self.ensure_logged_in()
        try:
            requested_symbol = " ".join(symbol.upper().strip().split())
            index_specs = {
                "NIFTY": ("NIFTY", "nse_fo", "nse_cm", "Nifty 50"),
                "NIFTY 50": ("NIFTY", "nse_fo", "nse_cm", "Nifty 50"),
                "NIFTY50": ("NIFTY", "nse_fo", "nse_cm", "Nifty 50"),
                "BANKNIFTY": ("BANKNIFTY", "nse_fo", "nse_cm", "Nifty Bank"),
                "NIFTY BANK": ("BANKNIFTY", "nse_fo", "nse_cm", "Nifty Bank"),
                "SENSEX": ("SENSEX", "bse_fo", "bse_cm", "SENSEX"),
            }
            spec = index_specs.get(requested_symbol)
            if not spec:
                raise KotakClientError(f"Option chains are supported for NIFTY, BANKNIFTY, and SENSEX; got {symbol}.")
            search_symbol, option_segment, underlying_segment, underlying_token = spec
            relative_expiry = expiry in {"next_week", "next_month"}
            resolved_expiry = "" if relative_expiry else (expiry or "")
            try:
                result = self._option_contract_search(option_segment, search_symbol, resolved_expiry)
            except Exception:
                time.sleep(0.5)
                result = self._option_contract_search(option_segment, search_symbol, resolved_expiry)

            if isinstance(result, dict):
                if result.get("error") or result.get("Error") or result.get("message"):
                    errors = result.get("error")
                    error_message = ""
                    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                        error_message = str(errors[0].get("message") or errors[0].get("error") or "")
                    return {
                        "chains": [],
                        "symbol": symbol,
                        "expiry": expiry or "current",
                        "message": result.get("message") or error_message or "No option contracts found.",
                    }
                contracts = result.get("results") or result.get("data") or []
            elif isinstance(result, list):
                contracts = result
            else:
                contracts = []

            exact_contracts = [
                contract for contract in contracts
                if isinstance(contract, dict)
                and str(contract.get("pSymbolName") or contract.get("symbol") or "").strip().upper() == search_symbol.upper()
            ]
            contracts = exact_contracts

            underlying_ltp = 0.0
            underlying_quote_error = ""
            try:
                underlying_quotes = self.get_quotes(
                    [underlying_token], exchange_segment=underlying_segment, quote_type="all"
                )["quotes"]
                if underlying_quotes:
                    underlying_ltp = _number(underlying_quotes[0].get("ltp"))
            except Exception as exc:
                underlying_quote_error = f"Underlying index quote unavailable: {exc}"

            grouped: dict[float, dict[str, Any]] = {}
            quote_tokens: list[dict[str, str]] = []
            contract_by_symbol: dict[str, tuple[dict[str, Any], str]] = {}
            dated_contracts = []
            today = datetime.now(ZoneInfo("Asia/Kolkata"))
            parse_expiry = _nse_fo_expiry if option_segment == "nse_fo" else _expiry_date
            for contract in contracts:
                contract_expiry = parse_expiry(contract.get("pExpiryDate") or contract.get("expiry"))
                if contract_expiry and contract_expiry.date() >= today.date():
                    dated_contracts.append((contract_expiry.date(), contract))

            available_expiries = sorted({item[0] for item in dated_contracts})
            selected_expiry = None
            if expiry == "next_week":
                selected_expiry = available_expiries[1] if len(available_expiries) > 1 else None
            elif expiry == "next_month":
                next_month = (today.year + (today.month == 12), today.month % 12 + 1)
                monthly = [day for day in available_expiries if (day.year, day.month) == next_month]
                selected_expiry = max(monthly, default=None)
            elif resolved_expiry:
                parsed = _expiry_date(resolved_expiry)
                selected_expiry = parsed.date() if parsed else None
            else:
                selected_expiry = available_expiries[0] if available_expiries else None
            contracts = [item[1] for item in dated_contracts if item[0] == selected_expiry]
            if not contracts:
                return {"chains": [], "symbol": search_symbol, "expiry": expiry or "current",
                        "exchange_segment": option_segment, "ltp": underlying_ltp,
                        "message": "No listed option contracts found for the selected expiry."}
            resolved_expiry = selected_expiry.strftime("%d%b%Y").upper()
            for contract in contracts:
                if not isinstance(contract, dict):
                    continue
                option_type = str(contract.get("pOptionType") or contract.get("option_type") or "").upper()
                if option_type not in {"CE", "PE"}:
                    continue
                raw_strike = contract.get("dStrikePrice;") or contract.get("strike_price") or contract.get("strikePrice")
                if raw_strike in (None, ""):
                    continue
                strike = float(raw_strike)
                if "dStrikePrice;" in contract:
                    strike /= 100
                row = grouped.setdefault(strike, {"strike_price": strike})
                prefix = "call" if option_type == "CE" else "put"
                row[f"{prefix}_symbol"] = contract.get("pTrdSymbol") or contract.get("trading_symbol") or ""
                row[f"{prefix}_expiry"] = contract.get("pExpiryDate") or contract.get("expiry") or ""
                row[f"{prefix}_lot_size"] = contract.get("lLotSize") or contract.get("lot_size") or 1
                instrument_token = contract.get("pSymbol") or contract.get("instrument_token") or contract.get("token")
                if instrument_token:
                    row[f"{prefix}_token"] = str(instrument_token).split("|")[-1]

            all_strikes = sorted(grouped)
            if all_strikes:
                atm_index = min(
                    range(len(all_strikes)),
                    key=lambda index: abs(all_strikes[index] - underlying_ltp),
                ) if underlying_ltp > 0 else len(all_strikes) // 2
                start = max(0, min(atm_index - 5, len(all_strikes) - 11))
                selected_strikes = all_strikes[start:start + 11]
            else:
                atm_index = 0
                selected_strikes = []
            selected_grouped = {strike: grouped[strike] for strike in selected_strikes}
            quote_tokens = []
            contract_by_symbol = {}
            for row in selected_grouped.values():
                for prefix in ("call", "put"):
                    token = row.get(f"{prefix}_token", "")
                    if token:
                        quote_tokens.append({"exchange_segment": option_segment, "instrument_token": token})
                        contract_by_symbol[token] = (row, prefix)

            quote_error = ""
            if quote_tokens:
                try:
                    quote_result = self.client.quotes(instrument_tokens=quote_tokens, quote_type="all")
                    if isinstance(quote_result, dict) and (quote_result.get("error") or quote_result.get("Error")):
                        self._raise_for_broker_error(quote_result, "Option quote fetch failed")
                    if isinstance(quote_result, dict) and quote_result.get("fault"):
                        raise KotakClientError(f"Option quote fetch returned a broker fault: {quote_result['fault']}")
                    for quote in _quote_records(quote_result):
                        token = _quote_token(quote)
                        target = contract_by_symbol.get(token)
                        if not target:
                            continue
                        row, prefix = target
                        row[f"{prefix}_bid"] = _number(_quote_value(quote, "bid", "bestBid", "best_bid", "buyPrice", "buy_price", "bp1", "bp"), 0)
                        row[f"{prefix}_ask"] = _number(_quote_value(quote, "ask", "bestAsk", "best_ask", "sellPrice", "sell_price", "sp1", "sp"), 0)
                        row[f"{prefix}_ltp"] = _number(_quote_value(quote, "ltp", "lastPrice", "lastTradedPrice", "last_traded_price", "lp"), 0)
                        row[f"{prefix}_volume"] = _integer(_quote_value(quote, "volume", "volumeTradedToday", "volume_traded_today", "tradedVolume", "traded_volume", "volume_traded", "last_volume", "vol", "v"))
                        reported_oi = _optional_integer(_quote_value(quote, "open_int", "openInt", "openInterest", "open_interest", "oi", "oi_day"))
                        row[f"{prefix}_oi"] = reported_oi if reported_oi is not None else 0
                        row[f"{prefix}_oi_available"] = reported_oi is not None
                except Exception as exc:
                    quote_error = f"Live option quotes unavailable: {exc}"
            chains = [selected_grouped[strike] for strike in selected_strikes]
            atm_strike = min(selected_strikes, key=lambda strike: abs(strike - underlying_ltp)) if selected_strikes and underlying_ltp > 0 else (selected_strikes[len(selected_strikes) // 2] if selected_strikes else 0)
            return {
                "chains": chains,
                "symbol": search_symbol,
                "expiry": resolved_expiry or "nearest",
                "exchange_segment": option_segment,
                "ltp": underlying_ltp,
                "atm_strike": atm_strike,
                "message": underlying_quote_error or quote_error or ("Live quote fields are unavailable." if not quote_tokens else ""),
            }
        except Exception as exc:
            raise KotakClientError(f"Option chain fetch failed: {exc}") from exc

    def modify_order(self, order_id: str, **kwargs: Any) -> Dict[str, Any]:
        """Modify an existing order."""
        self.ensure_logged_in()
        try:
            return kotak_mail.broker_action(self.client.modify_order, "Modify order", order_id=order_id, **kwargs)
        except Exception as exc:
            raise KotakClientError(f"Modify order failed: {exc}") from exc

    def cancel_order(self, order_id: str, amo: str = "NO") -> Dict[str, Any]:
        """Cancel one order."""
        self.ensure_logged_in()
        try:
            return kotak_mail.broker_action(self.client.cancel_order, "Cancel order", order_id=order_id, amo=amo, isVerify=True)
        except Exception as exc:
            raise KotakClientError(f"Cancel order failed: {exc}") from exc

    def get_order_book(self) -> Dict[str, Any]:
        """Fetch open / pending / historical order state."""
        self.ensure_logged_in()
        try:
            result = self.client.order_report()

            # Kotak's order report returns {stat, data: [...], stCode}. Treat
            # broker errors separately from a valid empty order list so the UI
            # cannot silently present a failed/malformed response as "No orders".
            if isinstance(result, dict):
                broker_code = str(result.get("stCode", "")).strip()
                broker_error = (
                    result.get("Error")
                    or result.get("Error Message")
                    or result.get("error")
                    or result.get("errMsg")
                    or result.get("emsg")
                )
                broker_status = str(result.get("stat", "")).strip().lower()
                if broker_code == "5203" or str(result.get("errMsg", "")).strip().lower() == "no data":
                    empty_signature = (
                        "no_data",
                        broker_code,
                        str(result.get("stat", "")),
                        str(result.get("errMsg", "")),
                        tuple(sorted(result.keys())),
                    )
                    if getattr(self, "_last_order_book_signature", None) != empty_signature:
                        logger.warning(
                            "Kotak order book returned no data: stCode=%r stat=%r errMsg=%r envelope_keys=%s",
                            broker_code,
                            result.get("stat"),
                            result.get("errMsg"),
                            empty_signature[4],
                        )
                        self._last_order_book_signature = empty_signature
                    return {
                        "orders": [],
                        "message": "Kotak returned No Data for the current order book. No orders were supplied by the broker.",
                    }

                if broker_error or broker_status in {"not_ok", "failed", "failure"}:
                    detail = str(broker_error or result.get("stat") or "unknown Kotak error")
                    raise KotakClientError(f"Kotak order report failed: {detail}")

                raw_orders = _records(result)
            elif isinstance(result, list):
                raw_orders = result
            else:
                raise KotakClientError(
                    f"Kotak returned an unsupported order report response ({type(result).__name__})."
                )

            # A successful envelope without order rows should not become a
            # fake, blank order card.
            raw_orders = [
                item for item in raw_orders
                if isinstance(item, dict)
                and _first_value(item, "orderId", "orderID", "order_id", "nOrdNo")
            ]
            response_signature = (
                str(result.get("stat", "")) if isinstance(result, dict) else "list",
                str(result.get("stCode", "")) if isinstance(result, dict) else "",
                tuple(sorted(result.keys())) if isinstance(result, dict) else (),
                len(raw_orders),
                tuple(sorted(raw_orders[0].keys())) if raw_orders else (),
            )
            if getattr(self, "_last_order_book_signature", None) != response_signature:
                logger.warning(
                    "Kotak order book response summary: stat=%r stCode=%r envelope_keys=%s rows=%d row_keys=%s",
                    response_signature[0],
                    response_signature[1],
                    response_signature[2],
                    response_signature[3],
                    response_signature[4],
                )
                self._last_order_book_signature = response_signature

            orders = []
            for o in raw_orders:
                validity = str(_first_value(o, "validity", "orderValidity", "ordValDt", "vldt", "vd", default="DAY") or "DAY").strip().upper()
                if validity in {"", "NA", "NONE"}:
                    validity = "DAY"
                order = {
                    "order_id": str(_first_value(o, "orderId", "orderID", "order_id", "nOrdNo") or ""),
                    "symbol": _first_value(o, "displaySymbol", "tradingSymbol", "pTrdSymbol", "trdSym", "symbol", "sym", "scripName", "scripCode"),
                    "side": str(_first_value(o, "transactionType", "transaction_type", "trnsTp", "side")).upper(),
                    "qty": _integer(_first_value(o, "quantity", "orderQuantity", "qty", "ordQty", "totalQuantity")),
                    "filled_qty": _optional_integer(_first_value(o, "fldQty", "filledQty", "filledQuantity", "filled_qty", default=None)),
                    "unfilled_qty": _optional_integer(_first_value(o, "unFldSz", "unfilledQty", "unfilledQuantity", "unfilled_qty", default=None)),
                    # Keep the submitted limit/request price separate from the
                    # average execution price so order modification continues
                    # to use the broker's original order price.
                    "price": _number(_first_value(o, "orderPrice", "price", "prc")),
                    "average_fill_price": _optional_number(_first_value(
                        o, "avgPrc", "average_fill_price", "averageFillPrice", "averagePrice", "avgPrice", default=None
                    )),
                    "order_type": str(_first_value(o, "orderType", "order_type", "ordTyp", "prcTp", "pt", default="L")).upper(),
                    "validity": validity,
                    "amo": "YES" if str(_first_value(o, "amo", "isAmo", "ordGenTp", "am", default="NO")).strip().upper() in {"YES", "TRUE", "1", "AMO"} else "NO",
                    "status": str(_first_value(o, "ordSt", "orderStatus", "order_status", "status", "stat", default="UNKNOWN") or "UNKNOWN").upper(),
                    "reason": str(_first_value(o, "rejRsn", "rejectionReason", "errMsg", "emsg")),
                    "timestamp": str(_first_value(o, "orderTime", "orderDateTime", "ordDtTm", "timestamp")),
                }
                if order["side"] == "B":
                    order["side"] = "BUY"
                elif order["side"] == "S":
                    order["side"] = "SELL"
                orders.append(order)
            
            return {"orders": orders}
        except Exception as exc:
            raise KotakClientError(f"Order book fetch failed: {exc}") from exc

    def get_trade_book(self) -> Dict[str, Any]:
        """Fetch executed trades."""
        self.ensure_logged_in()
        try:
            result = self.client.trade_report()
            
            # Normalize broker response to frontend format
            if isinstance(result, dict):
                # Check if broker returned "No Data" error
                if result.get("stCode") == 5203 or result.get("errMsg") == "No Data":
                    return {"trades": []}
                
                if (any(result.get(k) for k in ("Error", "error", "errMsg", "emsg")) or
                        str(result.get("stat", "")).lower() in {"not_ok", "failed", "failure"}):
                    raise KotakClientError("Kotak trade report failed.")
                raw_trades = _records(result)
            elif isinstance(result, list):
                raw_trades = result
            else:
                return {"trades": []}
            
            trades = []
            for t in raw_trades:
                trade_time = _first_value(t, "tradeTime", "tradeDateTime", "timestamp", "exTm", default="")
                if not trade_time:
                    trade_date = _first_value(t, "flDt", default="")
                    fill_time = _first_value(t, "flTm", default="")
                    trade_time = f"{trade_date} {fill_time}".strip()
                trade = {
                    "trade_id": str(_first_value(t, "tradeId", "trade_id", "flId", "nOrdNo", default="")),
                    "order_id": str(_first_value(t, "orderId", "orderID", "order_id", "nOrdNo", "orderNo", default="")),
                    "symbol": _first_value(t, "displaySymbol", "tradingSymbol", "pTrdSymbol", "trdSym", "sym", "symbol", "scripCode", default=""),
                    "side": str(_first_value(t, "transactionType", "trnsTp", "side", default="")).upper(),
                    "qty": _integer(_first_value(t, "tradeQty", "trdQty", "fldQty", "quantity", "qty")),
                    "price": _number(_first_value(t, "tradePrice", "flPrc", "avgPrc", "averagePrice", "price", "prc")),
                    "timestamp": str(trade_time),
                    "product": str(_first_value(t, "prod", "product", "pCode", "productCode", default="")).upper(),
                    "exchange_segment": str(_first_value(t, "exSeg", "exchange_segment", "exchangeSegment", default="")).lower(),
                }
                if trade["side"] == "B":
                    trade["side"] = "BUY"
                elif trade["side"] == "S":
                    trade["side"] = "SELL"
                trades.append(trade)
            
            return {"trades": trades}
        except Exception as exc:
            raise KotakClientError(f"Trade book fetch failed: {exc}") from exc
