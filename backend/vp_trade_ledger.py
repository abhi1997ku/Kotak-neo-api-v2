"""Account-scoped VP round trips. Updated in the same transaction as live state."""
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo


def prepare(db):
    db.execute("""CREATE TABLE IF NOT EXISTS vp_trade_ledger (
        id INTEGER PRIMARY KEY, account TEXT NOT NULL, idx TEXT NOT NULL,
        symbol TEXT NOT NULL, source TEXT NOT NULL, signal_side TEXT, signal_entry REAL,
        entry_at TEXT, exit_at TEXT, quantity INTEGER NOT NULL, remaining INTEGER NOT NULL,
        entry_price REAL, exit_value REAL, entry_order TEXT, exit_order TEXT, exit_reason TEXT
    )""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS vp_one_open_trade
                  ON vp_trade_ledger(account,idx) WHERE remaining>0""")


def record(db, account, index, before, after):
    old, new = before.get("position"), after.get("position")
    stamp = datetime.now(ZoneInfo("Asia/Kolkata")).isoformat(timespec="seconds")
    order = before.get("order") or {}
    signal = after.get("signal") or before.get("signal") or [None, None, None]
    row = db.execute("SELECT id FROM vp_trade_ledger WHERE account=? AND idx=? AND remaining>0",
                     (account, index)).fetchone()
    if not row and (old or new):
        p = old or new
        if not p.get("symbol") or not p.get("quantity"):
            return
        source = "Existing position" if old else "Automatic" if order else "Attached"
        entry = p.get("entry_price") or p.get("matched_buy_price")
        if not old and order.get("side") == "B":
            entry_order = after.get("last_fill_order") or order.get("id")
        else:
            entry_order = None
        row = (db.execute("""INSERT INTO vp_trade_ledger
            (account,idx,symbol,source,signal_side,signal_entry,entry_at,quantity,remaining,entry_price,entry_order)
            VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (account,index,p["symbol"],source,signal[1],signal[2],None if old else stamp,
             p["quantity"],p["quantity"],entry,entry_order)).lastrowid,)
    if not old or order.get("side") != "S" or after.get("order"):
        return
    remaining = new["quantity"] if new else 0
    sold = old["quantity"] - remaining
    if sold <= 0:
        return
    price = after.get("last_fill_price")
    reason = "Expiry roll" if order.get("roll") else "VP signal exit"
    db.execute("""UPDATE vp_trade_ledger SET remaining=?,exit_at=?,exit_order=?,exit_reason=?,
        exit_value=CASE WHEN ? IS NULL THEN NULL WHEN remaining=quantity THEN ?
                        ELSE exit_value+? END WHERE id=?""",
        (remaining,stamp,after.get("last_fill_order") or order.get("id"),reason,price,
         sold*price if price else None,sold*price if price else None,row[0]))


def rows(db, account):
    db.row_factory = sqlite3.Row
    return [dict(r) for r in db.execute("""SELECT id,idx,symbol,source,signal_side,signal_entry,
        entry_at,exit_at,quantity,remaining,entry_price,entry_order,exit_order,exit_reason,
        exit_value / NULLIF(quantity-remaining,0) AS exit_price,
        ROUND(exit_value - entry_price*(quantity-remaining),2) AS realized
        FROM vp_trade_ledger WHERE account=? ORDER BY id DESC""",(account,))]
