"""VP live execution. Only verified VP signals cross the research/live boundary."""
import asyncio
from contextlib import closing
from datetime import datetime, time, timedelta
from decimal import Decimal
from email.message import EmailMessage
import json
import os
from pathlib import Path
import smtplib
import sqlite3
import ssl
from threading import RLock
from time import monotonic
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException
from backend.vp_sniper_feed import feed
from backend import kotak_mail, vp_trade_ledger
from backend.kotak_client import _nse_fo_row_expiry
from backend.managed_broker import FINAL, ManagedBroker, matches
from backend.managed_live_service import manual_order_guard
from backend.session_manager import get_session_manager
from backend.supertrend_options import IST, resolve_option

DATA = Path(__file__).resolve().parent / "data"
LIMIT = {"NIFTY": 10, "BANKNIFTY": 20}
router = APIRouter(prefix="/vp-sniper")
lock = RLock()


def now():
    return datetime.now(IST)


def session_open(t):
    return t.weekday() < 5 and time(9, 15) <= t.time() < time(15, 30)


def read_signal(index):
    item = feed.status(index)
    return item.get("signal") if item["verified"] else None


@router.post("/feed/show-browser", status_code=202)
def show_live_browser(x_strategy_workspace: str = Header()):
    if x_strategy_workspace != "vp-live":
        raise HTTPException(403, "Invalid strategy workspace")
    if not feed.thread or not feed.thread.is_alive():
        raise HTTPException(503, "Live VP reader is not running")
    feed.wake.set()
    return {"status": "queued"}


def contract_for(client, index, signal, lots):
    side = "CE" if signal["side"] == "BUY" else "PE"
    spot_token = "Nifty 50" if index == "NIFTY" else "Nifty Bank"
    rows = []
    for r in client._load_scrip_master("nse_fo"):
        if r.get("pSymbolName") != index or r.get("pOptionType") != side:
            continue
        expiry = _nse_fo_row_expiry(r)
        scaled = r.get("dStrikePrice;") or r.get("dStrikePrice")
        if expiry:
            rows.append(dict(EXCH="NSE", INSTRUMENT_NAME="OPTIDX", UNDERLYING_SCRIP_NAME=index,
                             OPTION_TYPE=side, EXPIRY_DATE=expiry.strftime("%m/%d/%Y %H:%M"),
                             STRIKE_PRICE=float(scaled)/100 if scaled else r["strike_price"],
                             SECURITY_ID=r["pSymbol"], TRADING_SYMBOL=r["pTrdSymbol"], LOT_UNITS=r["lLotSize"]))
    spot = client.get_quotes([spot_token], "nse_cm")["quotes"][0]["ltp"]
    c = resolve_option(rows, index, side, spot, now(), lots, itm_offset=5, skip_same_day=True,
                       monthly_only=index == "BANKNIFTY")
    return dict(symbol=c["symbol"], instrument_token=c["code"][4:], exchange_segment="nse_fo",
                product="NRML", lots=lots, quantity=c["quantity"], expiry=c["expiry"])


def spread_check(client, index, c):
    start = monotonic()
    rows = client.get_quotes([c["instrument_token"]], "nse_fo", quote_type="all")["quotes"]
    if len(rows) != 1 or rows[0]["instrument_token"] != c["instrument_token"] or monotonic()-start > 3:
        raise ValueError("No timely depth for the selected contract")
    bid, ask = (Decimal(str(rows[0][k])) for k in ("bid", "ask"))
    if not all(p.is_finite() for p in (bid, ask)) or not 0 < bid <= ask:
        raise ValueError("Missing or crossed option depth")
    if ask-bid > LIMIT[index]:
        return f"Bid {bid}, ask {ask}: spread {ask-bid} exceeds {LIMIT[index]} points."
    return None


def send_alert(message, *, subject="VP Sniper: Kotak order withheld"):
    mail = EmailMessage()
    mail["From"] = os.environ["VP_SMTP_FROM"]
    mail["To"] = os.environ["VP_ALERT_TO"]
    mail["Subject"] = subject
    mail.set_content(message)
    with smtplib.SMTP_SSL(os.environ["VP_SMTP_HOST"], int(os.getenv("VP_SMTP_PORT", "465")),
                          timeout=6, context=ssl.create_default_context()) as smtp:
        smtp.login(os.environ["VP_SMTP_USER"], os.environ["VP_SMTP_PASSWORD"])
        smtp.send_message(mail)


def update(account, index, action):
    """Serialize updates across workers. Commit intent before the network submission."""
    DATA.mkdir(exist_ok=True)
    with lock, closing(sqlite3.connect(DATA / "vp_live.sqlite", timeout=15)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS state(account TEXT, idx TEXT, payload TEXT, PRIMARY KEY(account,idx))")
        vp_trade_ledger.prepare(db)
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT payload FROM state WHERE account=? AND idx=?", (account,index)).fetchone()
        state = json.loads(row[0]) if row else {"enabled":False,"status":"Off"}
        persisted = json.dumps(state)
        if state.get("position"):
            vp_trade_ledger.record(db, account, index, state, state)

        def save():
            nonlocal persisted
            payload = json.dumps(state)
            if payload == persisted:
                return
            vp_trade_ledger.record(db, account, index, json.loads(persisted), state)
            db.execute("INSERT OR REPLACE INTO state VALUES (?,?,?)", (account,index,payload))
            persisted = payload
            db.commit()
            db.execute("BEGIN IMMEDIATE")
        action(state, save)
        save()
        db.commit()
        return state


def reconcile(broker, s):
    order = s["order"]
    rows = [r for r in broker.orders() if r["tag"] == order["tag"] or
            (order.get("id") and r["id"] == order["id"])]
    if len(rows) != 1 or rows[0]["status"] not in FINAL:
        s["status"] = "Awaiting Kotak final order report; no resubmission"
        return
    r = rows[0]
    qty = r["filled"]
    c = order["contract"]
    if not matches(r,c) or qty is None or not 0 <= qty <= c["quantity"]:
        raise ValueError("Unverified broker fill")
    s["last_fill_order"] = r["id"]
    s["last_fill_price"] = r.get("average") or None
    remaining = qty if order["side"] == "B" else c["quantity"] - qty
    if remaining:
        s["position"] = dict(c, quantity=remaining)
        if order["side"] == "B" and r.get("average", 0) > 0:
            s["position"]["entry_price"] = r["average"]
    else:
        s.pop("position", None)
    if not remaining and not order.get("roll") and s.pop("attached_only", False):
        s["enabled"] = False
    if order.get("roll") and not remaining:
        s["roll_date"] = order["date"]
        s["roll_lots"] = c.get("lots", s.get("lots", 1))
    s.pop("exit_pending", None)
    del s["order"]
    s["status"] = f"Kotak {r['status']}: {qty} filled"
    if qty < c["quantity"]:
        s["blocked"] = s["status"] + "; review broker position"


def cycle(broker, index, s, save):
    if s.get("order"):
        reconcile(broker,s)
        return
    if not s["enabled"] or s.get("blocked") or not session_open(now()):
        return
    sig = read_signal(index)
    pos = s.get("position")
    current = now()
    today = current.date().isoformat()
    key = [sig["at"],sig["side"],sig["entry"]] if sig else None
    if not pos and s.get("attached_only"):
        if s.get("roll_date") != today or (sig and (not sig["active"] or key != s.get("signal"))):
            s.update(enabled=False, status="Attached trade finished; automatic entries off")
            s.pop("attached_only", None)
            s.pop("roll_date", None)
            return
    roll = bool(pos and pos["expiry"] == today and current.time() >= time(15))
    if pos:
        if pos["expiry"] < today:
            s["blocked"] = "Expired contract: reconcile the Kotak position"
            return
        held = s["signal"]
        if sig and not sig["active"] and key[1:] == held[1:] and key[0] >= held[0]:
            s["exit_pending"] = True
        if not roll and not s.get("exit_pending"):
            s["status"] = "Holding " + pos["symbol"] + ("" if sig else "; VP reader unavailable")
            return
        c, side = pos, "S"
    else:
        if not sig:
            s["status"] = "Waiting for the signed-in live VP reader"
            return
        previous = s.get("seen")
        s["seen"] = key
        rolling = s.get("roll_date") == today and key == s.get("signal")
        if not sig["active"]:
            s["last_exit_at"] = key[0]
            s.pop("candidate",None)
            s.pop("roll_date",None)
            return
        if key[0] <= s.get("last_exit_at", ""):
            return
        if previous is not None and key != previous:
            s["candidate"] = key
        if not rolling and (s.get("candidate") != key or not timedelta(0) <= current-datetime.fromisoformat(key[0]) <= timedelta(minutes=2)):
            s["status"] = "Waiting for a fresh VP signal"
            return
        lots = s.get("roll_lots", s.get("lots", 1)) if rolling else s.get("lots", 1)
        c, side = contract_for(broker.client, index, sig, lots), "B"
    with manual_order_guard(broker.client, symbol=c["symbol"]):
        if broker.position(c) != (c["quantity"] if pos else 0) or any(matches(r,c) and r["status"] not in FINAL for r in broker.orders()):
            raise ValueError("Kotak position or open order conflicts with strategy")
        reason = spread_check(broker.client,index,c)
        if reason:
            msg = f"{index} {'exit' if pos else 'entry'} {c['symbol']}: {reason} No order sent."
            s["alert"] = msg
            s["mail"] = "Delivery not confirmed"
            s.pop("candidate",None)
            s.pop("roll_date",None)
            if pos:
                s["blocked"] = msg
            save()
            try:
                send_alert(msg)
                s["mail"] = "Accepted by mail server"
            except (OSError, KeyError, ValueError, smtplib.SMTPException):
                s["mail"] = "Email not delivered; check SMTP configuration"
            return
        if not session_open(now()) or (not pos and not rolling and now()-datetime.fromisoformat(key[0]) > timedelta(minutes=2)):
            return
        if not pos:
            if read_signal(index) != sig:
                return
            s["signal"] = key
        broker.check_session()
        tag = "VP" + uuid4().hex[:14]
        s["order"] = dict(tag=tag,side=side,contract=c,roll=roll,date=today)
        s.pop("candidate",None)
        s.pop("roll_date",None)
        s["status"] = "Market order submitted; awaiting reconciliation"
        save()
        result = kotak_mail.broker_action(broker.client.client.place_order, "VP Sniper order",exchange_segment="nse_fo", product="NRML",
            order_type="MKT", transaction_type=side, quantity=str(c["quantity"]), price="0",
            trading_symbol=c["symbol"], scrip_token=c["instrument_token"], validity="DAY",
            amo="NO", disclosed_quantity="0", market_protection="0", trigger_price="0", tag=tag)
        if isinstance(result,dict) and result.get("nOrdNo"):
            s["order"]["id"] = str(result["nOrdNo"])


def broker_session():
    client = get_session_manager().get_client()
    if not client:
        raise HTTPException(401, "Log in to Kotak first")
    return ManagedBroker(client)


def tick():
    broker = broker_session()
    for index in LIMIT:
        def step(s,save):
            try:
                cycle(broker,index,s,save)
                kotak_mail.incident("VP Sniper " + index, s.get("blocked") if s.get("blocked") != s.get("alert") else None)
            except Exception as exc:
                s["status"] = str(exc) if isinstance(exc, ValueError) else "Broker or signal data unavailable; check order status"
                kotak_mail.incident("VP Sniper " + index, s["status"])
        update(broker.account,index,step)


async def run():
    while True:
        try:
            await asyncio.to_thread(tick)
        except HTTPException:
            pass
        except Exception:
            import logging
            logging.getLogger(__name__).exception("VP live cycle unavailable")
        await asyncio.sleep(3)


def matched_historical_buy(account, position):
    """Display-only fallback when today's trade book omits an overnight buy."""
    if not kotak_mail.PATH.exists():
        return None
    with closing(sqlite3.connect(kotak_mail.PATH.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT id,body FROM mail WHERE title='Trade executed' AND instr(body,?)>0",
                          (" " + position["symbol"] + ":",))
        fills = []
        for key, body in rows:
            identity = json.loads(key)
            if len(identity) == 7 and identity[:2] == ["fill", account]:
                fills.append((identity, body.splitlines()[1]))
    if len(fills) == 1:
        identity, detail = fills[0]
        if (detail.startswith("BUY " + position["symbol"] + ":") and
                identity[5] == position["quantity"] and identity[6] > 0):
            return identity[6]
    return None


@router.get("/ledger")
def trade_ledger():
    account = broker_session().account
    with closing(sqlite3.connect(DATA / "vp_live.sqlite")) as db:
        vp_trade_ledger.prepare(db)
        return {"trades": vp_trade_ledger.rows(db, account)}


@router.get("")
def snapshot():
    account = broker_session().account
    result = {i:update(account,i,lambda s,save:None) for i in LIMIT}
    for index, s in result.items():
        s["feed"] = feed.status(index)
        s["lots_locked"] = lots_locked(s)
    return result


def lots_locked(s):
    return bool(s.get("position") or s.get("order") or s.get("roll_date") == now().date().isoformat())


def attachment_options(broker, index):
    sig = read_signal(index)
    if not sig or not sig["active"] or sig["side"] not in {"BUY", "SELL"}:
        raise ValueError("A currently verified active VP signal is required.")
    side = "CE" if sig["side"] == "BUY" else "PE"
    positions = {(str(p["instrument_token"]), p["symbol"]): p["order_quantity"]
                 for p in broker.client.get_positions()["positions"]
                 if p["exchange_segment"] == "nse_fo" and p["product"] == "NRML" and p["order_quantity"] > 0}
    options = []
    for row in broker.client._load_scrip_master("nse_fo") if positions else ():
        token, symbol = str(row.get("pSymbol")), row.get("pTrdSymbol")
        qty = positions.get((token, symbol))
        if not qty or row.get("pSymbolName") != index or row.get("pOptionType") != side:
            continue
        expiry = _nse_fo_row_expiry(row)
        lot = int(row.get("lLotSize") or 0)
        if expiry and expiry.date() >= now().date() and lot > 0 and qty % lot == 0:
            options.append(dict(symbol=symbol, instrument_token=token, quantity=qty, lots=qty // lot,
                                exchange_segment="nse_fo", product="NRML", expiry=expiry.date().isoformat()))
    broker.check_session()
    return {"account": broker.account, "signal": [sig["at"], sig["side"], sig["entry"]], "positions": options}


@router.get("/{index}/attach-options")
def attach_options(index: str):
    if index not in LIMIT:
        raise HTTPException(400, "Unsupported index")
    try:
        return attachment_options(broker_session(), index)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{index}/attach")
def attach(index: str, request: dict, x_strategy_workspace: str = Header()):
    if index not in LIMIT or x_strategy_workspace != "vp-live":
        raise HTTPException(400, "Invalid attachment request")
    broker = broker_session()

    def adopt(s, save):
        if s.get("order") or s.get("position") or s.get("blocked"):
            raise ValueError("This index already has a VP order, position, or unresolved issue.")
        options = attachment_options(broker, index)
        if request.get("account") != broker.account or request.get("signal") != options["signal"]:
            raise ValueError("Account or VP signal changed. Refresh the position list.")
        c = next((c for c in options["positions"] if c == request.get("position")), None)
        if not c:
            raise ValueError("Selected position changed or is no longer eligible.")
        from backend.batch_orders import batch_order_guard
        with batch_order_guard(broker.client, symbol=c["symbol"]), manual_order_guard(broker.client, symbol=c["symbol"]):
            if broker.position(c) != c["quantity"] or any(matches(r,c) and r["status"] not in FINAL for r in broker.orders()):
                raise ValueError("Position quantity changed or there is an open order for this contract.")
            sig = read_signal(index)
            if not sig or not sig["active"] or [sig["at"], sig["side"], sig["entry"]] != options["signal"]:
                raise ValueError("VP signal changed. Refresh before attaching.")
            broker.check_session()
            for field in ("candidate", "roll_date", "exit_pending"):
                s.pop(field, None)
            s["attached_only"] = not s["enabled"]
            try:
                matched = matched_historical_buy(broker.account, c)
            except (OSError, sqlite3.Error, ValueError, IndexError):
                matched = None
            if matched:
                c["matched_buy_price"] = matched
            s.update(enabled=True, signal=options["signal"], seen=options["signal"], position=c,
                     status="Existing Kotak position attached; monitoring automatically")
            save()

    try:
        return update(broker.account, index, adopt)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.put("/{index}/lots")
def set_lots(index: str, request: dict, x_strategy_workspace: str = Header()):
    lots = request.get("lots")
    if index not in LIMIT or x_strategy_workspace != "vp-live" or type(lots) is not int or lots < 1:
        raise HTTPException(400, "Choose a positive whole number of lots.")

    def change(s, save):
        if lots_locked(s):
            raise HTTPException(409, "Lot count is locked while a position, order or expiry roll is active.")
        s["lots"] = lots

    return update(broker_session().account, index, change)


@router.post("/{index}/{action}")
def control(index:str, action:str, x_strategy_workspace:str=Header()):
    if x_strategy_workspace != "vp-live" or index not in LIMIT or action not in {"enable","pause","retry-exit"}:
        raise HTTPException(400,"Invalid strategy control")
    def change(s,save):
        if action == "retry-exit":
            if s.get("position") and s.get("blocked") == s.get("alert"):
                s.pop("blocked",None)
        elif action == "pause":
            s["enabled"] = False
            s["status"] = "Paused; no automatic entries or exits"
        elif not s["enabled"]:
            s["enabled"] = True
            s.pop("seen",None)
            s.pop("candidate",None)
            s["status"] = "Waiting for baseline"
    return update(broker_session().account,index,change)
