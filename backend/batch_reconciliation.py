"""Read-only proof for a previously submitted exit. Never infer fills from age."""
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from backend.managed_broker import FINAL, integer, order_row, records
from backend.kotak_client import _first_value

INDIA_TZ = ZoneInfo("Asia/Kolkata")
FILLED = {"complete", "completed", "filled", "traded"}


def broker_time(row):
    for field in ("flDtTm", "exchTmstp", "exCfmTm", "ordDtTm", "ordEntTm"):
        value = re.sub(r":\s+", ":", str(row.get(field) or "").strip())
        for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M:%S.%f", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(value, fmt).replace(tzinfo=INDIA_TZ)
            except ValueError:
                pass
    return None


def terminal_order(order):
    filled, quantity = order.get("filled"), order.get("quantity")
    return (order.get("status") in FINAL and isinstance(filled, int) and not isinstance(filled, bool)
            and isinstance(quantity, int) and quantity > 0 and 0 <= filled <= quantity
            and (order["status"] not in FILLED or filled == quantity))


def matches_exit(order, leg):
    return (order["id"] == str(leg.get("order_id") or "")
            and order["symbol"] == leg["trading_symbol"] and order["segment"] == leg["exchange_segment"]
            and order["product"] == leg["product"] and order["token"].split("|")[-1] == leg["scrip_token"]
            and order["side"] in ({"B", "BUY"} if leg["transaction_type"] == "BUY" else {"S", "SELL"})
            and order["quantity"] == leg["quantity"])


def read_exit_history(client, leg):
    if not leg.get("order_id") or not callable(getattr(client.client, "order_history", None)):
        return None
    try:
        payload = client.client.order_history(order_id=leg["order_id"])
        # The SDK adds its own data wrapper around the broker's envelope.
        for _ in range(4):
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
                break
            if (any(payload.get(k) for k in ("error", "Error", "Error Message", "errMsg", "emsg"))
                    or str(payload.get("stat", "")).lower() in {"not_ok", "failed", "failure"}):
                raise ValueError("Order history request failed.")
            payload = payload["data"]
        rows = records(payload)
        finals, events = [], []
        for raw in rows:
            if not isinstance(raw, dict):
                raise ValueError("Unreadable order history row.")
            order = order_row(raw)
            if order["id"] != leg["order_id"]:
                raise ValueError("Order history returned a different order ID.")
            at = broker_time(raw)
            events.append((order, at))
            if order["status"] in FINAL:
                if not matches_exit(order, leg) or not terminal_order(order):
                    raise ValueError("Order history final identity or filled quantity does not match the exit.")
                if at:
                    order["final_at"] = at.isoformat()
                finals.append(order)
        if not finals:
            return None
        signatures = {(row["status"] if row["status"] not in FILLED else "filled", row["filled"]) for row in finals}
        if len(signatures) != 1:
            raise ValueError("Order history contains conflicting final results.")
        result = max(finals, key=lambda row: row.get("final_at", ""))
        final_at = datetime.fromisoformat(result["final_at"]) if result.get("final_at") else None
        if any(row["status"] not in FINAL and (not at or not final_at or at > final_at) for row, at in events):
            raise ValueError("Order history cannot establish that the final result is the latest event.")
        return result
    except Exception as exc:
        raise ValueError("Kotak order history could not confirm this exit: " + str(exc)[:160]) from exc


def fills_confirm_position(payload, leg, filled, units):
    """A later same-day trade can change net units after the confirmed exit.

    Require the complete intraday execution net to match the current position,
    including this exact exit's cumulative fills. Carry-in/missing data fails.
    """
    net, exit_filled, seen = 0, 0, {}
    for row in records(payload):
        if not isinstance(row, dict):
            return False
        symbol = str(_first_value(row, "trdSym", "tradingSymbol", "pTrdSymbol", "symbol", "sym"))
        if symbol != leg["trading_symbol"]:
            continue
        segment = str(_first_value(row, "exSeg", "exchange_segment", "exchangeSegment")).lower()
        product = str(_first_value(row, "prod", "product", "pCode")).upper()
        if not segment or not product:
            return False
        if segment != leg["exchange_segment"] or product != leg["product"]:
            continue
        token = str(_first_value(row, "tok", "tk", "instrument_token", "pSymbol")).split("|")[-1]
        if token and token != leg["scrip_token"]:
            return False
        trade_id = str(_first_value(row, "flId", "trade_id", "tradeId"))
        order_id = str(_first_value(row, "nOrdNo", "order_id", "orderId"))
        side = str(_first_value(row, "trnsTp", "side", "transactionType")).upper()
        qty = integer(_first_value(row, "fldQty", "filledQty", "filledQuantity", "qty", default=0))
        if not trade_id or not order_id or side not in {"BUY", "B", "SELL", "S"} or qty <= 0:
            return False
        sign = 1 if side in {"BUY", "B"} else -1
        fingerprint = (order_id, sign, qty)
        if trade_id in seen:
            if seen[trade_id] != fingerprint:
                return False
            continue
        seen[trade_id] = fingerprint
        net += sign * qty
        if order_id == leg.get("order_id"):
            if sign != (1 if leg["transaction_type"] == "BUY" else -1):
                return False
            exit_filled += qty
    return net == units and exit_filled == filled
