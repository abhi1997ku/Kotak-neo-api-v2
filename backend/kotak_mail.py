"""Mail delivery is independent of trading: retry mail, never the broker operation."""
import asyncio
from contextlib import closing
from datetime import datetime
import json
import logging
from pathlib import Path
import sqlite3
import time
from uuid import uuid4
from zoneinfo import ZoneInfo

LOG = logging.getLogger(__name__)
PATH = Path(__file__).resolve().parent / "data" / "kotak_mail.sqlite"
enabled = False


def connect():
    db = sqlite3.connect(PATH, timeout=3)
    db.execute("CREATE TABLE IF NOT EXISTS mail (id TEXT PRIMARY KEY, title TEXT, body TEXT, due REAL, attempts INTEGER DEFAULT 0)")
    db.execute("CREATE TABLE IF NOT EXISTS incidents (scope TEXT PRIMARY KEY, message TEXT)")
    return db


def queue(db, title, body, key=None):
    stamp = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(timespec="seconds")
    db.execute("INSERT OR IGNORE INTO mail(id,title,body,due) VALUES(?,?,?,0)",
               (key or uuid4().hex, title, f"{stamp}\n{body}",))


def notify(title, body, key=None):
    if enabled:
        try:
            with closing(connect()) as db, db:
                queue(db, title, body, key)
        except sqlite3.Error:
            LOG.exception("Could not queue Kotak email")


def incident(scope, message, *, title="Trading issue", once_until_recovery=False):
    """A continuing failure is one incident; a recovery allows a later alert."""
    if not enabled:
        return
    try:
        with closing(connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT message FROM incidents WHERE scope=?", (scope,)).fetchone()
            if not message:
                if row:
                    db.execute("DELETE FROM incidents WHERE scope=?", (scope,))
                return
            if row and (once_until_recovery or row[0] == message):
                return
            db.execute("INSERT OR REPLACE INTO incidents VALUES(?,?)", (scope,message))
            queue(db, title, f"{scope}: {message}")
    except sqlite3.Error:
        LOG.exception("Could not record Kotak incident")


def vp_stop_observed(index, signal):
    """Persist the verified baseline and its alert together, including across restarts."""
    if not enabled:
        return
    identity = json.dumps([signal.at.isoformat(), signal.side, signal.entry])
    stop = signal.stop if signal.active else None
    try:
        with closing(connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS vp_stops (idx TEXT PRIMARY KEY, signal TEXT, stop REAL)")
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT signal,stop FROM vp_stops WHERE idx=?", (index,)).fetchone()
            if previous == (identity, stop):
                return
            if previous and previous[0] == identity and previous[1] is not None and stop is not None:
                queue(db, f"{index} trailing SL changed",
                      f"{index} {signal.side} | Futures entry: {signal.entry} | Signal since: {signal.at.isoformat()}\n"
                      f"VP futures stop: {previous[1]} -> {stop}.")
            db.execute("INSERT OR REPLACE INTO vp_stops VALUES (?,?,?)", (index, identity, stop))
    except sqlite3.Error:
        LOG.exception("Could not record VP stop update")


def broker_action(call, action, **kwargs):
    """Observe each actual SDK request without altering its result or exceptions."""
    if not enabled:
        return call(**kwargs)
    context = " ".join(str(kwargs[k]) for k in ("transaction_type","trading_symbol","quantity","order_id","tag") if kwargs.get(k))
    try:
        result = call(**kwargs)
    except Exception as exc:
        notify(f"{action}: outcome unknown", f"{context}\n{type(exc).__name__}. Check Kotak order book before retrying.")
        raise
    from backend.routes.orders import broker_action_error
    if isinstance(result, dict):
        reason = broker_action_error(result) or result.get("rejRsn")
        order_id = result.get("nOrdNo") or kwargs.get("order_id")
        if reason:
            notify(f"{action}: broker error", f"{context}\n{str(reason)[:450]}")
        elif str(result.get("stat","")).lower() == "ok" and order_id:
            notify(f"{action} acknowledged", f"{context}\nKotak order ID: {order_id}. This is not a fill confirmation.")
        else:
            notify(f"{action}: acknowledgement unclear", f"{context}\nCheck the Kotak order book.")
    else:
        notify(f"{action}: acknowledgement unclear", context)
    return result


def poll():
    from backend.session_manager import get_session_manager
    from backend.managed_broker import ManagedBroker
    manager = get_session_manager()
    health = manager.status()
    incident("Kotak session", health["message"] if health["session_health"] in {"expired","degraded"} else None)
    from backend.managed_live_service import get_live_service
    service = get_live_service()
    for feed, state in (("Price", service.price_state), ("Order", service.order_state)):
        incident("Managed " + feed + " feed", "Disconnected" if state in {"disconnected", "error"} else None)
    incident("Managed trading", service.error if service.error.startswith("Management waiting") else None)
    client = manager.get_client()
    if not client:
        return
    account = ManagedBroker(client).account
    try:
        orders = client.get_order_book()["orders"]
    except Exception:
        incident("Kotak order book", "Cannot read order status. Check connection and login.")
        orders = []
    else:
        incident("Kotak order book", None)
    with closing(connect()) as db, db:
        for order in orders:
            identity = [account,order["order_id"],order["status"],order["filled_qty"],order.get("reason")]
            body = (f"{order['side']} {order['symbol']} | order {order['order_id']}\n"
                    f"Status: {order['status']} | Filled: {order['filled_qty']} of {order['qty']}\n"
                    f"Average fill price: {order['average_fill_price']}\n{order.get('reason') or ''}")
            queue(db, "Order " + order["status"], body, json.dumps(identity))

    try:
        trades = client.get_trade_book()["trades"]
    except Exception:
        incident("Kotak trade book", "Cannot read trade confirmations. Check connection and login.")
        return
    incident("Kotak trade book", None)
    with closing(connect()) as db, db:
        for trade in trades:
            identity = ["fill", account, trade["order_id"], trade["trade_id"], trade["timestamp"],
                        trade["qty"], trade["price"]]
            body = (f"{trade['side']} {trade['symbol']}: {trade['qty']} units at {trade['price']}\n"
                    f"Order {trade['order_id']} | Trade {trade['trade_id']} | {trade['timestamp']}")
            queue(db, "Trade executed", body, json.dumps(identity))


def deliver():
    from backend.vp_sniper_live import send_alert
    with closing(connect()) as db, db:
        row = db.execute("SELECT id,title,body,attempts FROM mail WHERE due>=0 AND due<=? ORDER BY rowid LIMIT 1",
                         (time.time(),)).fetchone()
        if not row:
            return False
        key,title,body,attempts = row
        if not db.execute("UPDATE mail SET due=? WHERE id=? AND due<=?",(time.time()+120,key,time.time())).rowcount:
            return True
        db.commit()
        try:
            send_alert(body, subject="VP Sniper | Kotak: " + title)
        except Exception as exc:
            LOG.warning("Kotak email delivery failed: %s", type(exc).__name__)
            db.execute("UPDATE mail SET attempts=attempts+1,due=? WHERE id=?",
                       (time.time()+min(900, 15 * 2**min(attempts,6)),key))
        else:
            db.execute("UPDATE mail SET due=-1 WHERE id=?", (key,))
        return True


async def worker(delivery=False):
    while True:
        try:
            busy = await asyncio.to_thread(deliver if delivery else poll)
        except Exception:
            LOG.exception("Kotak notification worker unavailable")
            busy = False
        await asyncio.sleep(0.1 if busy else 2 if delivery else 5)
