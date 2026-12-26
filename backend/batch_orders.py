"""Durable, sequential terminal batches. Acknowledgement never implies a fill."""
import asyncio
import hashlib
import json
import math
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from backend.kotak_client import _first_value, _nse_fo_row_expiry, _expiry_date
from backend.managed_broker import FINAL, ManagedBroker, integer, records, order_row
from backend.managed_live_service import manual_order_guard
from backend.session_manager import get_session_manager
from backend.batch_reconciliation import broker_time, fills_confirm_position, read_exit_history, terminal_order

BATCH_DB_PATH = Path(__file__).resolve().parent / "data" / "batch_orders.sqlite3"
BUY_FILL_WAIT_SECONDS = 60
BUY_FILL_POLL_SECONDS = 0.5
FILLED_STATUSES = {"complete", "completed", "filled", "traded"}


class BatchLeg(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    exchange_segment: Literal["nse_cm", "bse_cm", "nse_fo", "bse_fo"]
    product: Literal["CNC", "MIS", "NRML"]
    order_type: Literal["MKT", "L"]
    transaction_type: Literal["BUY", "SELL"]
    quantity: StrictInt = Field(gt=0)
    price: float | None = None
    trading_symbol: str = Field(min_length=1, max_length=100)
    scrip_token: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9]+$")
    expected_quantity: StrictInt | None = None

    @model_validator(mode="after")
    def validate_price_product(self):
        if self.price is not None and (not math.isfinite(self.price) or self.price <= 0):
            raise ValueError("Limit price must be positive and finite.")
        if self.order_type == "L" and self.price is None:
            raise ValueError("Every limit leg needs a price.")
        if self.order_type == "L" and self.exchange_segment.endswith("_fo") and Decimal(str(self.price)) % Decimal("0.05"):
            raise ValueError("Derivative limit prices must be multiples of 0.05.")
        if (self.exchange_segment.endswith("_fo") and self.product == "CNC") or (
            self.exchange_segment.endswith("_cm") and self.product == "NRML"
        ):
            raise ValueError("Use MIS/NRML for derivatives and MIS/CNC for equities.")
        return self


class BatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    mode: Literal["basket", "exit"]
    legs: list[BatchLeg] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def validate_exit(self):
        keys = [leg_key(leg.model_dump()) for leg in self.legs]
        if len(set(keys)) != len(keys):
            raise ValueError("Each contract/product may appear only once in a batch.")
        for leg in self.legs:
            if self.mode == "exit":
                if not leg.expected_quantity or leg.quantity != abs(leg.expected_quantity):
                    raise ValueError("Exit quantity must equal the reviewed signed open position.")
                if leg.transaction_type != ("SELL" if leg.expected_quantity > 0 else "BUY"):
                    raise ValueError("Exit side must oppose the reviewed open position.")
            elif leg.expected_quantity is not None:
                raise ValueError("Expected position quantity is only used for exits.")
        return self


def leg_key(leg):
    return (leg["exchange_segment"], leg["trading_symbol"], leg["product"])


def same_instrument(order, leg):
    return order["symbol"] == leg["trading_symbol"] or (
        order["token"].split("|")[-1] == leg["scrip_token"] and order["segment"] == leg["exchange_segment"]
    )


def read_orders(client):
    result = []
    for row in records(client.client.order_report()):
        if not isinstance(row, dict):
            raise ValueError("Order report contains an unreadable row.")
        item = order_row(row)
        at = broker_time(row)
        if at:
            item["final_at"] = at.isoformat()
        if not item["id"] or not (item["symbol"] or (item["token"] and item["segment"])):
            raise ValueError("Order report is missing identity; pending orders cannot be checked.")
        result.append(item)
    return result


def order_matches_leg(order, leg):
    return (order["symbol"] == leg["trading_symbol"] and order["segment"] == leg["exchange_segment"]
            and order["product"] == leg["product"] and order["token"].split("|")[-1] == leg["scrip_token"]
            and order["side"] in ({"B", "BUY"} if leg["transaction_type"] == "BUY" else {"S", "SELL"})
            and order["quantity"] == leg["quantity"])


def position_units(client, leg, report=None):
    """Exact signed contract units, never the UI's rounded lots or symbol merge."""
    total = 0
    for row in records(client.client.positions() if report is None else report):
        if not isinstance(row, dict):
            raise ValueError("Position report contains an unreadable row.")
        symbol = str(_first_value(row, "trdSym", "tradingSymbol", "pTrdSymbol", "symbol", "sym", "displaySymbol"))
        token = str(_first_value(row, "tok", "tk", "pSymbol", "instrument_token", "instrumentToken")).split("|")[-1]
        segment = str(_first_value(row, "exSeg", "exchange_segment", "exchangeSegment")).lower()
        product = str(_first_value(row, "prod", "product", "pCode", "productCode", "prd")).upper()
        if not symbol and not token:
            raise ValueError("Position report is missing instrument identity.")
        if symbol != leg["trading_symbol"] and not (token == leg["scrip_token"] and segment == leg["exchange_segment"]):
            continue
        if not segment or not product or not token:
            raise ValueError("Matching position is missing its product, segment or token. Exit it individually after checking Kotak.")
        if segment != leg["exchange_segment"] or product != leg["product"]:
            continue
        if token != leg["scrip_token"] or (symbol and symbol != leg["trading_symbol"]):
            raise ValueError("Matching position token and trading symbol disagree.")
        components = ("cfBuyQty", "flBuyQty", "cfSellQty", "flSellQty")
        net = _first_value(row, "netQty", "netQuantity", "netPosition", "net_position", default=None)
        if any(row.get(field) not in (None, "") for field in components):
            if not all(row.get(field) not in (None, "") for field in components):
                raise ValueError("Matching position has incomplete buy/sell component quantities.")
            amounts = [integer(row[field]) for field in components]
            if any(value < 0 for value in amounts):
                raise ValueError("Position components have invalid negative quantities.")
            component_net = amounts[0] + amounts[1] - amounts[2] - amounts[3]
            if net is not None and integer(net) != component_net:
                raise ValueError("Position net quantity disagrees with its buy/sell components.")
            total += component_net
        elif net is not None:
            total += integer(net)
        elif row.get("fldQty") is not None and row.get("trnsTp") in {"B", "S"}:
            quantity = integer(row["fldQty"])
            if quantity < 0:
                raise ValueError("Fill quantity is invalid.")
            total += quantity * (1 if row["trnsTp"] == "B" else -1)
        else:
            raise ValueError("Cannot establish exact signed contract units for this position.")
    return total


class BatchManager:
    def __init__(self, path, current_client=None):
        self.path = str(path)
        self.lock = threading.RLock()
        self.current_client = current_client or (lambda: get_session_manager().get_client())
        self._history_checked = {}
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS batches (account TEXT, request_id TEXT, fingerprint TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(account, request_id))")
            for account, request_id, body in db.execute("SELECT account, request_id, body FROM batches").fetchall():
                batch = json.loads(body)
                if batch["state"] not in {"SUBMITTING", "WAITING_BUY_FILLS"}:
                    continue
                batch["state"] = "UNKNOWN"
                batch["message"] = "Server restarted during submission. No legs will be retried; check Order Book."
                for leg in batch["legs"]:
                    if leg["status"] == "PENDING":
                        leg["status"] = "NOT_SENT"
                db.execute("UPDATE batches SET body=? WHERE account=? AND request_id=?", (json.dumps(batch), account, request_id))

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    def save(self, account, batch):
        if batch["state"] == "UNKNOWN" and all(leg["status"] != "UNKNOWN" for leg in batch["legs"]):
            batch["state"] = "ACKNOWLEDGED" if all(leg["status"] in {"ACKNOWLEDGED", "FILLED"} for leg in batch["legs"]) else "PARTIAL"
        with self.db() as db:
            db.execute("UPDATE batches SET body=? WHERE account=? AND request_id=?", (json.dumps(batch), account, batch["request_id"]))

    @staticmethod
    def public(batch):
        return {**{key: value for key, value in batch.items() if not key.startswith("_")},
                "legs": [{key: value for key, value in leg.items() if not key.startswith("_")} for leg in batch["legs"]]}

    def get(self, account, request_id, client=None):
        with self.lock:
            with self.db() as db:
                row = db.execute("SELECT body FROM batches WHERE account=? AND request_id=?", (account, str(request_id))).fetchone()
            if not row:
                return None
            batch = json.loads(row[0])
            if client is not None and batch["state"] not in {"SUBMITTING", "WAITING_BUY_FILLS"} and any(leg["status"] == "UNKNOWN" for leg in batch["legs"]):
                self.check_session(client)
                orders = read_orders(client)
                changed = False
                for leg in batch["legs"]:
                    if leg["status"] != "UNKNOWN":
                        continue
                    matching = [order for order in orders if order["tag"] == leg.get("_tag") or (leg.get("order_id") and order["id"] == leg["order_id"])]
                    if len(matching) == 1 and order_matches_leg(matching[0], leg):
                        leg.update(status="ACKNOWLEDGED", order_id=matching[0]["id"], message="Located in Kotak Order Book after an uncertain response; check its fill/status there.")
                        changed = True
                if changed:
                    states = {leg["status"] for leg in batch["legs"]}
                    batch["state"] = "UNKNOWN" if "UNKNOWN" in states else "ACKNOWLEDGED" if states <= {"ACKNOWLEDGED", "FILLED"} else "PARTIAL"
                    batch["message"] = "Broker report reconciliation completed. No orders were resent."
                    self.save(account, batch)
            if client is not None and batch["state"] not in {"SUBMITTING", "WAITING_BUY_FILLS"} and any(leg.get("_reserved") for leg in batch["legs"]):
                self.check_session(client)
                orders = read_orders(client)
                positions = client.client.positions()
                for leg in batch["legs"]:
                    if not leg.get("_reserved"):
                        continue
                    try:
                        self.check_reservations(account, leg, orders, position_units(client, leg, positions), client)
                    except ValueError:
                        # The reconciliation reason is persisted for the review UI.
                        pass
                with self.db() as db:
                    batch = json.loads(db.execute("SELECT body FROM batches WHERE account=? AND request_id=?", (account, str(request_id))).fetchone()[0])
            return self.public(batch)

    def check_session(self, client):
        if self.current_client() is not client:
            raise ValueError("Trading session changed. Review the batch after logging in again.")
        client.ensure_logged_in()

    def validate_contract(self, client, leg, masters):
        segment = leg["exchange_segment"]
        if segment not in masters:
            masters[segment] = client._load_scrip_master(segment)
        if getattr(client, "_scrip_master_warnings", {}).get(segment):
            raise ValueError("Current instrument master is unavailable; basket was not submitted.")
        contract = next((row for row in masters[segment] if str(row.get("pSymbol")) == leg["scrip_token"] and row.get("pTrdSymbol") == leg["trading_symbol"]), None)
        if not contract:
            raise ValueError("Contract token and trading symbol do not match the current instrument master.")
        lot = integer(contract.get("lLotSize") or (0 if segment.endswith("_fo") else 1))
        if lot <= 0 or leg["quantity"] % lot:
            raise ValueError(f"Quantity must be a whole multiple of the current lot size ({lot}).")
        if segment.endswith("_fo"):
            if leg["order_type"] == "L" and Decimal(str(leg["price"])) % Decimal("0.05"):
                raise ValueError("Derivative limit prices must be multiples of 0.05.")
            expiry = _nse_fo_row_expiry(contract) if segment == "nse_fo" else max(
                (value for value in (_expiry_date(contract.get(field)) for field in ("pExpiryDate", "lExpiryDate")) if value), default=None)
            if not expiry or expiry.date() < datetime.now(ZoneInfo("Asia/Kolkata")).date():
                raise ValueError("Derivative expiry is expired or cannot be verified.")

    def check_active_exits(self, account, client, leg):
        with self.db() as db:
            batches = [json.loads(body) for (body,) in db.execute("SELECT body FROM batches WHERE account=?", (account,)).fetchall()]
        reserved = [previous for batch in batches for previous in batch["legs"]
                    if previous.get("_reserved") and leg_key(previous) == leg_key(leg)]
        if reserved:
            orders = read_orders(client)
            for previous in reserved:
                self.check_reservations(account, previous, orders, position_units(client, previous), client)

    def check_inflight_baskets(self, account, symbol=None, exclude_request_id=None):
        with self.db() as db:
            rows = db.execute("SELECT body FROM batches WHERE account=?", (account,)).fetchall()
        for (body,) in rows:
            pending = json.loads(body)
            if (pending["request_id"] != exclude_request_id and pending["mode"] == "basket"
                    and pending["state"] in {"SUBMITTING", "WAITING_BUY_FILLS"}
                    and any(not symbol or leg["trading_symbol"] == symbol for leg in pending["legs"])):
                raise ValueError("This contract is part of a basket still being submitted or waiting for BUY fills. Wait for its result before another order.")

    def buys_filled(self, account, client, batch):
        """Check exact broker order identities plus retained position quantities."""
        self.check_session(client)
        orders = read_orders(client)
        buys = [leg for leg in batch["legs"] if leg["transaction_type"] == "BUY"]
        ready = True
        for buy in buys:
            if any(same_instrument(order, buy) and order["id"] != buy.get("order_id") and order["status"] not in FINAL for order in orders):
                raise ValueError("Another pending order can change a BUY hedge. SELL legs were not unlocked; reconcile Order Book first.")
            matching = [order for order in orders if order["id"] == buy.get("order_id")]
            if not matching:  # Order report may lag the placement acknowledgement.
                ready = False
                continue
            if len(matching) != 1 or not order_matches_leg(matching[0], buy):
                raise ValueError("BUY order identity changed or is ambiguous. SELL legs were not unlocked.")
            order = matching[0]
            filled = order["filled"]
            if filled is None or not 0 <= filled <= buy["quantity"] or not order["status"]:
                raise ValueError("BUY fill quantity/status is unavailable. SELL legs were not unlocked.")
            buy["filled_quantity"] = filled
            if order["status"] in FINAL and order["status"] not in FILLED_STATUSES:
                raise ValueError(f"BUY {buy['trading_symbol']} was {order['status']} ({filled}/{buy['quantity']} filled). Remaining SELL legs were not sent.")
            if order["status"] in FILLED_STATUSES and filled == buy["quantity"]:
                buy.update(status="FILLED", message=f"BUY fully filled: {filled}/{buy['quantity']} units.")
            else:
                ready = False
                buy["message"] = f"Waiting for BUY fill: {filled}/{buy['quantity']} units. SELL legs are held."
        if ready:
            positions = client.client.positions()
            for buy in buys:
                actual = position_units(client, buy, positions)
                expected = buy["_buy_baseline"] + buy["quantity"]
                if actual != expected:
                    ready = False
                    buy["message"] = f"BUY filled; waiting for position confirmation ({actual}/{expected} net units). SELL legs are held."
        self.save(account, batch)
        return ready

    def wait_for_buys(self, account, client, batch):
        deadline = time.monotonic() + BUY_FILL_WAIT_SECONDS
        while True:
            # Release the shared order lock between polls so unrelated trading
            # and GET status remain responsive while a limit buy waits.
            with self.lock:
                batch["state"] = "WAITING_BUY_FILLS"
                batch["message"] = "BUY orders submitted. Waiting up to 60 seconds for full fills before SELL orders."
                self.save(account, batch)
                if self.buys_filled(account, client, batch):
                    batch["state"] = "SUBMITTING"
                    self.save(account, batch)
                    return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("BUY orders did not fully fill within 60 seconds. SELL legs were not sent. Check Order Book: unfilled BUY orders remain live and were not cancelled.")
            time.sleep(min(BUY_FILL_POLL_SECONDS, remaining))

    def release_operator_confirmed_exit(self, account, client, previous, orders, units):
        """Finish a specific operator-confirmed recovery only after fresh checks.

        This does not turn human confirmation into a broker fill confirmation.
        It releases a local guard, sends no order, and retains the original state.
        """
        pending = previous.get("_operator_resolution_pending")
        if not isinstance(pending, dict) or pending.get("order_id") != previous.get("order_id"):
            return False
        if pending.get("confirmed_status") not in {"CANCELLED_OR_REJECTED", "COMPLETE", "CANCELLED", "REJECTED", "EXPIRED"}:
            return False
        if (pending.get("trading_symbol") != previous["trading_symbol"]
                or pending.get("quantity") != previous["quantity"] or not pending.get("confirmed_at")):
            return False
        self.check_session(client)
        self.check_inflight_baskets(account, previous["trading_symbol"])
        with self.db() as db:
            active = [json.loads(body) for (body,) in db.execute("SELECT body FROM batches WHERE account=?", (account,))]
        if any(batch["state"] in {"SUBMITTING", "WAITING_BUY_FILLS"}
               and any(row["trading_symbol"] == previous["trading_symbol"] for row in batch["legs"]) for batch in active):
            return False
        if units != 0 or any((same_instrument(order, previous) or order["id"] == previous["order_id"])
                             and order["status"] not in FINAL for order in orders):
            return False
        # A malformed/conflicting record for this exact ID cannot be overruled.
        if any(order["id"] == previous["order_id"] and (not order_matches_leg(order, previous) or not terminal_order(order)) for order in orders):
            return False
        with manual_order_guard(client, symbol=previous["trading_symbol"]):
            now = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
            previous["_operator_resolution"] = {**pending, "released_at": now,
                "position_flat": True, "matching_pending_orders": 0,
                "original_local_status": previous["status"]}
            previous.update(_reserved=False, _released_at=now, resolution_source="user_confirmed_final",
                            message="Local exit block released after user verified the final order status in Kotak Neo and fresh reports confirmed a flat position with no pending order. No broker fill was inferred or order sent.")
            previous.pop("_operator_resolution_pending", None)
            previous.pop("_reconciliation_error", None)
        return True

    def reconcile_exit(self, previous, orders, units, history=None, trades=None):
        """Apply verified evidence to one saved leg; no broker calls or resends."""
        now = datetime.now(ZoneInfo("Asia/Kolkata"))
        matching = [order for order in orders if (previous.get("order_id") and order["id"] == previous["order_id"])
                    or (previous.get("_tag") and order["tag"] == previous["_tag"])]
        if len(matching) > 1:
            return "Kotak returned multiple matching orders."
        proof = None
        source = "order_book"
        if matching:
            order = matching[0]
            if (not order_matches_leg(order, previous)
                    or (previous.get("order_id") and order["id"] != previous["order_id"])):
                return "The broker order identity does not match the saved exit."
            previous["order_id"] = order["id"]
            if not terminal_order(order):
                previous.pop("_terminal_proof", None)
                previous.pop("_terminal_observed_at", None)
                return f"Broker status is {order['status'] or 'unknown'}; filled {order['filled']}/{previous['quantity']}."
            proof = order
        elif isinstance(history, dict):
            if not order_matches_leg(history, previous) or history["id"] != previous.get("order_id") or not terminal_order(history):
                return "Order history does not match the saved exit."
            proof, source = history, "order_history"
        elif previous.get("_terminal_proof"):
            proof, source = previous["_terminal_proof"], previous.get("_terminal_source", "saved_confirmation")
        if proof is None:
            return str(history) if isinstance(history, Exception) else "The old order is absent from today's book and its final history is not yet available."
        if not order_matches_leg(proof, previous) or proof["id"] != previous.get("order_id") or not terminal_order(proof):
            return "Saved terminal evidence does not match this exit."
        if previous.get("_terminal_proof"):
            saved = previous["_terminal_proof"]
            if saved["filled"] != proof["filled"] or (saved["status"] != proof["status"] and not {saved["status"], proof["status"]} <= FILLED_STATUSES):
                previous.pop("_terminal_proof", None)
                previous.pop("_terminal_observed_at", None)
                return "The broker's final result conflicts with the previously confirmed result."
        previous["_terminal_proof"] = proof
        previous["_terminal_source"] = source
        previous.setdefault("_terminal_observed_at", now.isoformat())
        previous.update(order_status=proof["status"], filled_quantity=proof["filled"])
        expected_now = previous["expected_quantity"] + proof["filled"] * (1 if previous["transaction_type"] == "BUY" else -1)
        # A verified terminal order from a previous session cannot fill again.
        # Today's position may legitimately be a new trade in that same contract.
        prior_session = False
        for stamp in (proof.get("final_at"), previous.get("_terminal_observed_at")):
            try:
                at = datetime.fromisoformat(stamp)
                if at.tzinfo and at.astimezone(ZoneInfo("Asia/Kolkata")).date() < now.date():
                    prior_session = True
            except (TypeError, ValueError):
                pass
        fills_match = False
        if trades is not None and units != expected_now and not prior_session:
            try:
                fills_match = fills_confirm_position(trades, previous, proof["filled"], units)
            except (ValueError, TypeError):
                pass
        if units != expected_now and not prior_session and not fills_match:
            return f"Exit is {proof['status']}, but position confirmation is pending (expected {expected_now}, broker reports {units} units)."
        previous.update(_reserved=False, _released_at=now.isoformat(), exit_reconciled=True,
                        status="FILLED" if proof["status"] in FILLED_STATUSES else "ACKNOWLEDGED",
                        message=f"Exit reconciled: {proof['status']}, {proof['filled']}/{previous['quantity']} filled. This exit no longer blocks new trades.")
        previous.pop("_reconciliation_error", None)
        return None

    def check_reservations(self, account, leg, orders, units, client=None):
        with self.db() as db:
            saved = db.execute("SELECT body FROM batches WHERE account=?", (account,)).fetchall()
        for (body,) in saved:
            batch = json.loads(body)
            for previous in batch["legs"]:
                if not previous.get("_reserved") or leg_key(previous) != leg_key(leg):
                    continue
                if client is not None and self.release_operator_confirmed_exit(account, client, previous, orders, units):
                    self.save(account, batch)
                    continue
                history = None
                if client is not None and not previous.get("_terminal_proof") and not any(
                        (previous.get("order_id") and order["id"] == previous["order_id"]) or
                        (previous.get("_tag") and order["tag"] == previous["_tag"]) for order in orders):
                    try:
                        history = read_exit_history(client, previous)
                    except ValueError as exc:
                        history = exc
                reason = self.reconcile_exit(previous, orders, units, history)
                if reason and client is not None and previous.get("_terminal_proof") and "position confirmation is pending" in reason:
                    try:
                        reason = self.reconcile_exit(previous, orders, units, history, client.client.trade_report())
                    except Exception:
                        pass
                if reason:
                    previous["_reconciliation_error"] = reason
                    previous["message"] = reason
                self.save(account, batch)
                if reason:
                    raise ValueError(f"A prior batch exit for {previous['trading_symbol']} is still unconfirmed "
                                     f"(order {previous.get('order_id') or 'ID unavailable'}). {reason} "
                                     "Check this order in Kotak Order Book/history. No new order was sent.")

    def validate_exit(self, account, client, leg, orders=None, positions=None):
        orders = read_orders(client) if orders is None else orders
        units = position_units(client, leg, positions)
        self.check_reservations(account, leg, orders, units, client)
        if any(same_instrument(order, leg) and order["status"] not in FINAL for order in orders):
            raise ValueError("This contract has a pending or unconfirmed order. Cancel/reconcile it in Order Book before a batch exit.")
        if units != leg["expected_quantity"] or units == 0:
            raise ValueError(f"Position changed: reviewed {leg['expected_quantity']} units, broker now reports {units}. Refresh positions and review again.")
        if leg["quantity"] != abs(units) or leg["transaction_type"] != ("SELL" if units > 0 else "BUY"):
            raise ValueError("Exit side/quantity no longer matches the broker position.")

    def reconcile_account(self, client):
        """Background reports run outside the order lock; commits never resend orders."""
        account = ManagedBroker(client).account
        if not self.lock.acquire(blocking=False):
            return
        try:
            with self.db() as db:
                snapshot = [json.loads(body) for (body,) in db.execute("SELECT body FROM batches WHERE account=?", (account,))]
            reserved = [leg for batch in snapshot if batch["state"] not in {"SUBMITTING", "WAITING_BUY_FILLS"}
                        for leg in batch["legs"] if leg.get("_reserved")]
        finally:
            self.lock.release()
        if not reserved:
            return
        self.check_session(client)
        orders = read_orders(client)
        positions = client.client.positions()
        histories = {}
        trades = None
        if any(leg.get("_terminal_proof") or any(order["id"] == leg.get("order_id") and terminal_order(order) for order in orders) for leg in reserved):
            try:
                trades = client.client.trade_report()
            except Exception:
                pass
        # At most one history request per pass. Missing legacy reports get a
        # cooldown rather than repeatedly slowing the broker with old requests.
        candidates = [leg for leg in reserved if leg.get("order_id") and not leg.get("_terminal_proof") and not leg.get("_operator_resolution_pending")
                      and not any(order["id"] == leg["order_id"] or order["tag"] == leg.get("_tag") for order in orders)
                      and time.monotonic() - self._history_checked.get((account, leg["_tag"]), -float("inf")) >= 60]
        if candidates:
            # Most recently recorded exits first; older expired-contract records
            # must not delay recovery of yesterday's actively traded contracts.
            leg = min(enumerate(candidates), key=lambda pair: (
                self._history_checked.get((account, pair[1]["_tag"]), -float("inf")), -pair[0]))[1]
            self._history_checked[(account, leg["_tag"])] = time.monotonic()
            try:
                histories[leg["_tag"]] = read_exit_history(client, leg)
            except ValueError as exc:
                histories[leg["_tag"]] = exc
        if not self.lock.acquire(blocking=False):
            return
        try:
            self.check_session(client)
            with self.db() as db:
                current = [json.loads(body) for (body,) in db.execute("SELECT body FROM batches WHERE account=?", (account,))]
            snapshot_tags = {leg["_tag"] for leg in reserved}
            for batch in current:
                if batch["state"] in {"SUBMITTING", "WAITING_BUY_FILLS"}:
                    continue
                before = json.dumps(batch)
                for leg in batch["legs"]:
                    if not leg.get("_reserved") or leg["_tag"] not in snapshot_tags:
                        continue
                    try:
                        units = position_units(client, leg, positions)
                        if self.release_operator_confirmed_exit(account, client, leg, orders, units):
                            continue
                        reason = self.reconcile_exit(leg, orders, units, histories.get(leg["_tag"]), trades)
                    except ValueError as exc:
                        reason = str(exc)
                    if reason:
                        leg["_reconciliation_error"] = reason
                        leg["message"] = reason
                if json.dumps(batch) != before:
                    self.save(account, batch)
        finally:
            self.lock.release()

    def submit(self, request: BatchRequest, client):
        account = ManagedBroker(client).account
        payload = request.model_dump(mode="json")
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        with self.lock:
            with self.db() as db:
                previous = db.execute("SELECT fingerprint, body FROM batches WHERE account=? AND request_id=?", (account, payload["request_id"])).fetchone()
                if previous:
                    if previous[0] != fingerprint:
                        raise ValueError("This request ID was already used for a different batch. Create a new reviewed batch.")
                    return self.public(json.loads(previous[1]))
                ordered_legs = sorted(payload["legs"], key=lambda leg: leg["transaction_type"] != "BUY") if request.mode == "basket" else payload["legs"]
                batch = {**payload, "created_at": datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(), "state": "SUBMITTING", "message": "Checking all legs before submission.",
                         "legs": [{**leg, "status": "PENDING", "_tag": "batch" + hashlib.sha256(f"{account}:{payload['request_id']}:{index}".encode()).hexdigest()[:15]} for index, leg in enumerate(ordered_legs)]}
                db.execute("INSERT INTO batches VALUES (?, ?, ?, ?)", (account, payload["request_id"], fingerprint, json.dumps(batch)))
            mixed_basket = request.mode == "basket" and {leg["transaction_type"] for leg in batch["legs"]} == {"BUY", "SELL"}
            masters = {}
            # Share one report snapshot for the full review; each exit is still
            # checked against fresh reports immediately before its submission.
            leg = batch["legs"][0]
            try:
                self.check_session(client)
                preflight_orders = read_orders(client) if request.mode == "exit" else None
                preflight_positions = client.client.positions() if request.mode == "exit" else None
                for leg in batch["legs"]:
                    self.check_session(client)
                    self.check_inflight_baskets(account, leg["trading_symbol"], batch["request_id"])
                    with manual_order_guard(client, symbol=leg["trading_symbol"]):
                        if request.mode == "exit":
                            self.validate_exit(account, client, leg, preflight_orders, preflight_positions)
                        else:
                            self.validate_contract(client, leg, masters)
                            self.check_active_exits(account, client, leg)
                            if mixed_basket and leg["transaction_type"] == "BUY":
                                if any(same_instrument(order, leg) and order["status"] not in FINAL for order in read_orders(client)):
                                    raise ValueError("A BUY contract already has a pending order. Reconcile it before using it as a basket hedge.")
                                leg["_buy_baseline"] = position_units(client, leg)
                                if leg["_buy_baseline"] < 0:
                                    raise ValueError("A BUY contract already has a short position. Cover that short separately before using this BUY-first basket to establish a hedge.")
            except Exception as exc:
                batch["state"] = "BLOCKED"
                batch["message"] = "No orders sent. " + str(exc)[:400]
                for item in batch["legs"]:
                    item["status"] = "BLOCKED" if item is leg else "NOT_SENT"
                    item["message"] = str(exc)[:400] if item is leg else "Batch preflight did not pass."
                self.save(account, batch)
                return self.public(batch)
            self.save(account, batch)
        buys_checked = False
        for index, leg in enumerate(batch["legs"]):
            attempted = False
            try:
                if mixed_basket and leg["transaction_type"] == "SELL" and not buys_checked:
                    self.wait_for_buys(account, client, batch)
                    buys_checked = True
                with self.lock:
                    self.check_session(client)
                    self.check_inflight_baskets(account, leg["trading_symbol"], batch["request_id"])
                    with manual_order_guard(client, symbol=leg["trading_symbol"]):
                        if mixed_basket and leg["transaction_type"] == "SELL" and not self.buys_filled(account, client, batch):
                            raise ValueError("BUY fills or positions changed before this SELL. Remaining legs were not sent.")
                        if request.mode == "exit":
                            self.validate_exit(account, client, leg)
                        else:
                            self.check_active_exits(account, client, leg)
                        # Persist intent before crossing the broker boundary. If the
                        # process dies, this leg remains UNKNOWN and is never retried.
                        leg["status"] = "UNKNOWN"
                        leg["message"] = "Awaiting broker acknowledgement; do not resend."
                        leg["_reserved"] = request.mode == "exit"
                        leg["_submitted_at"] = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat()
                        leg["_validity"] = "DAY"
                        self.save(account, batch)
                        attempted = True
                        result = client.place_order(**{key: leg[key] for key in (
                            "exchange_segment", "product", "order_type", "transaction_type", "quantity", "trading_symbol", "scrip_token")},
                            price=leg["price"] if leg["order_type"] == "L" else None,
                            amo="NO", validity="DAY", tag="batch", client_order_id=leg["_tag"])
                        if not isinstance(result, dict) or not result.get("order_id"):
                            raise ValueError("Broker returned no unambiguous order acknowledgement.")
                        leg.update(status="ACKNOWLEDGED", order_id=str(result["order_id"]), message="Broker acknowledged; check Order Book for fills.")
                        self.save(account, batch)
            except Exception as exc:
                with self.lock:
                    leg.update(status="UNKNOWN" if attempted else "BLOCKED", message=str(exc)[:400])
                    for remaining in batch["legs"][index + 1:]:
                        remaining.update(status="NOT_SENT", message="Stopped after an earlier leg failed or became uncertain.")
                    batch["state"] = "UNKNOWN" if attempted else "PARTIAL" if index else "BLOCKED"
                    batch["message"] = "Remaining legs were not sent. Check Order Book before any new submission."
                    self.save(account, batch)
                    from backend.kotak_mail import notify
                    notify("Batch stopped", str(leg["trading_symbol"]) + ": " + leg["message"] + "\n" + batch["message"])
                    return self.public(batch)
        with self.lock:
            batch["state"] = "ACKNOWLEDGED"
            batch["message"] = "All legs acknowledged individually. BUY fills were confirmed before SELL submission." if mixed_basket else "All legs acknowledged individually. This is not a fill confirmation or an atomic basket."
            self.save(account, batch)
            return self.public(batch)


_manager = None
_manager_lock = threading.Lock()


def get_batch_manager():
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = BatchManager(BATCH_DB_PATH)
        return _manager


async def reconcile_batch_exits():
    """Capture final confirmations even after the batch review popup is closed."""
    while True:
        await asyncio.sleep(10)
        client = get_session_manager().get_client()
        if client is None or not BATCH_DB_PATH.exists():
            continue
        try:
            await asyncio.to_thread(get_batch_manager().reconcile_account, client)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Failed reports cannot release a lock; the next pass rechecks.
            continue


@contextmanager
def batch_order_guard(client, *, symbol=None):
    """Acquire before manual_order_guard; cancellations must remain available."""
    if _manager is None and BATCH_DB_PATH.exists():
        get_batch_manager()
    if _manager is None:
        yield
        return
    account = ManagedBroker(client).account
    with _manager.lock:
        _manager.check_inflight_baskets(account, symbol)
        with _manager.db() as db:
            batches = [json.loads(body) for (body,) in db.execute("SELECT body FROM batches WHERE account=?", (account,)).fetchall()]
        reserved = [leg for batch in batches for leg in batch["legs"]
                    if leg.get("_reserved") and (not symbol or leg["trading_symbol"] == symbol)]
        if reserved:
            _manager.check_session(client)
            orders = read_orders(client)
            for leg in reserved:
                _manager.check_reservations(account, leg, orders, position_units(client, leg), client)
        yield
