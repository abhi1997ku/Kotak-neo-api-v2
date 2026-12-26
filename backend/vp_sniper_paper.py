"""Isolated overnight paper strategy for the rendered VP Financials signal cards."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, time, timedelta
import json
import logging
import os
from pathlib import Path
import sqlite3
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

import pandas as pd

from backend.vp_sniper_reader import BrowserReader, Signal, SYMBOLS, URL, parse_card
from backend.indstocks_data import client
from backend.market_freshness import MAX_QUOTE_AGE_SECONDS
from backend.supertrend_options import IST, PaperFillError, paper_fill, resolve_option
from backend.supertrend_paper import Config, Journal
from backend.supertrend_worker import WorkerLock, data_error, worker as spot_worker
from backend.trendikaterr_paper import instruments_for

ROOT = Path(__file__).resolve().parent / "data" / "vp_sniper_paper"
ROLL_TIME = time(15)
ENTRY_MAX_AGE = timedelta(minutes=2)
POLL_SECONDS = 10
READER_MAX_AGE = timedelta(seconds=45)
LOG = logging.getLogger(__name__)


def market_open(now):
    return now.weekday() < 5 and time(9, 15) <= now.time() < time(15, 30)


def initial_state():
    return {"symbols": {index: {"status": "Waiting for VP Financials", "position": None,
                                "pending": None, "exit_reason": None} for index in SYMBOLS},
            "trades": [], "events": [], "updated_at": None}


class Portfolio:
    def __init__(self, journal, *, clock=None, provider=client, spot=spot_worker.fresh_spot, instruments=None):
        self.journal = journal
        self.clock = clock or (lambda: datetime.now(IST))
        self.provider = provider
        self.spot = spot
        self.instruments = instruments or instruments_for(journal)
        saved = journal.load(Config())
        self.state = saved if saved.get("strategy") == "VP_SNIPER" else initial_state()
        self.state["strategy"] = "VP_SNIPER"
        self.baselined = set()

    def save(self):
        self.state["updated_at"] = self.clock().isoformat()
        self.journal.save(self.state)

    def observe(self, index, signal, now):
        item = self.state["symbols"][index]
        if signal.at > now:
            raise ValueError("The signal timestamp is in the future")
        id_key = "last_active" if signal.active else "last_exit"
        previous = item.get(id_key)
        if previous and signal.at < datetime.fromisoformat(previous[0]):
            raise ValueError("VP signal snapshot went backwards")
        if signal.active and item.get("last_exit") and signal.at < datetime.fromisoformat(item["last_exit"][0]):
            raise ValueError("VP active signal predates the last confirmed exit")
        item["signal"] = {"side": signal.side, "active": signal.active, "at": signal.at.isoformat(),
                          "entry": signal.entry, "stop": signal.stop}
        identity = signal.identity()
        item[id_key] = identity
        position = item["position"]
        first = index not in self.baselined
        self.baselined.add(index)
        if not signal.active:
            item["pending"] = None
            if position:
                active = position["signal"]
                if (signal.side == active[1] and signal.entry == active[2]
                        and signal.at >= datetime.fromisoformat(active[0])):
                    item["exit_reason"] = "VP_SIGNAL_EXIT"
                    item.pop("position_alert", None)
                else:
                    item["position_alert"] = "VP exit does not match the saved position. No exit was inferred."
                    return
            item["status"] = "Waiting for a fresh VP signal"
            return
        if position:
            if position["signal"] == identity:
                item.pop("position_alert", None)
            else:
                item["position_alert"] = (
                    "Possible missed exit: VP shows a different active trade. "
                    "The saved position is held pending a matching exit or expiry roll."
                )
            item["status"] = "Position open"
            return
        if item["pending"] and item["pending"]["signal"] != identity:
            item["pending"] = None
        if item.get("last_exit") and signal.at == datetime.fromisoformat(item["last_exit"][0]):
            # VP publishes minute precision. A distinct entry at the same minute
            # cannot be ordered reliably against an exit after a reload.
            item["status"] = "VP entry and exit have the same timestamp; waiting for a fresh signal"
            return
        if not first and identity != previous and market_open(now) and now - signal.at <= ENTRY_MAX_AGE:
            item["pending"] = {"signal": identity, "kind": "ENTRY"}
        item["status"] = "Waiting for a fresh VP signal" if not item["pending"] else "Waiting for option fill"

    def fill(self, contract, action):
        if not market_open(self.clock()):
            raise PaperFillError("OUTSIDE_MARKET_SESSION")
        started = monotonic()
        response = self.provider.quotes([contract["code"]])
        duration = (response.get("request_timing") or {}).get("http_seconds", monotonic() - started)
        now = self.clock()
        if not market_open(now):
            raise PaperFillError("OUTSIDE_MARKET_SESSION")
        return paper_fill(contract["code"], response, action, contract["quantity"], now, duration,
                          MAX_QUOTE_AGE_SECONDS, MAX_QUOTE_AGE_SECONDS, require_market_timestamp=False)

    def execute(self, index, signal):
        item = self.state["symbols"][index]
        now = self.clock()
        position = item["position"]
        if position:
            expiry = datetime.fromisoformat(position["contract"]["expiry"]).date()
            if expiry < now.date():
                item["status"] = "Expired position has no verified close; manual reconciliation needed"
                return
            if expiry == now.date() and now.time() >= ROLL_TIME:
                item["exit_reason"] = item["exit_reason"] or "EXPIRY_ROLL"
        if not market_open(now):
            return
        if position and item["exit_reason"]:
            reason = item["exit_reason"]
            fill = self.fill(position["contract"], "SELL")
            closed_at = self.clock().isoformat()
            trade = dict(position, exit_fill=fill, exited_at=closed_at, exit_reason=reason,
                         gross_pnl=round((fill["price"] - position["entry_fill"]["price"]) * fill["quantity"], 2))
            self.state["trades"] = (self.state["trades"] + [trade])[-10:]
            pending = {"signal": position["signal"], "kind": "ROLL", "date": now.date().isoformat()}
            item.pop("position_alert", None)
            item.update(position=None, exit_reason=None, pending=pending if reason == "EXPIRY_ROLL" else None,
                        status="Expiry leg closed; waiting to roll" if reason == "EXPIRY_ROLL" else "VP exit filled")
            self.save()
        pending = item["pending"]
        if item["position"] or not pending:
            return
        if pending["kind"] == "ROLL":
            expired = pending["date"] != now.date().isoformat()
        else:
            expired = now - datetime.fromisoformat(pending["signal"][0]) > ENTRY_MAX_AGE
        if expired:
            item.update(pending=None, status="Pending entry expired")
            return
        if not signal or not signal.active or signal.identity() != pending["signal"]:
            item["status"] = "Waiting for VP to verify the pending signal"
            return
        contract = pending.get("contract")
        if contract is None:
            rows = self.instruments(pd.Timestamp(now))
            spot = self.spot(index, pd.Timestamp(self.clock()))
            now = self.clock()
            contract = resolve_option(rows, index, "CE" if signal.side == "BUY" else "PE",
                                      spot, now, 1, itm_offset=5, skip_same_day=True,
                                      monthly_only=index == "BANKNIFTY")
            pending["contract"] = contract
            self.save()
        fill = self.fill(contract, "BUY")
        now = self.clock()
        if pending["kind"] == "ENTRY" and now - signal.at > ENTRY_MAX_AGE:
            item.update(pending=None, status="Pending entry expired")
            return
        item.update(position={"id": uuid4().hex, "signal": signal.identity(), "contract": contract,
                              "entry_fill": fill, "entered_at": now.isoformat()}, pending=None, status="Position open")

    def cycle(self, index, signal=None, error=None):
        original = deepcopy(self.state)
        item = self.state["symbols"][index]
        try:
            if signal:
                now = self.clock()
                self.observe(index, signal, now)
                item["last_verified_at"] = now.isoformat()
            item.update(reader_ok=signal is not None,
                        reader_status=error or ("VP signal verified" if signal else "No VP signal was read"))
        except ValueError as exc:
            signal = None
            item.update(reader_status=str(exc), reader_ok=False)
        try:
            self.execute(index, signal)
        except Exception as exc:
            item["status"] = data_error(exc, "VP paper fill")
        try:
            self.save()
        except (OSError, sqlite3.Error):
            # Reload the durable boundary: an expiry close may already have committed.
            saved = self.journal.load(Config())
            self.state = saved if saved.get("strategy") == "VP_SNIPER" else original
            raise


class Worker:
    def __init__(self):
        self.stop_event = Event()
        self.show_browser = Event()
        self.thread = None

    def start(self):
        if os.getenv("TRENDIKATERR_OPERATOR_START") != "1":
            return
        self.stop_event.clear()
        self.thread = Thread(target=self.run, daemon=True, name="vp-sniper-paper")
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.show_browser.set()
        if self.thread:
            self.thread.join(timeout=5)

    def run(self):
        from playwright.sync_api import Error, sync_playwright

        lock = WorkerLock(ROOT / "worker.lock")
        if not lock.acquire():
            return
        try:
            portfolio = Portfolio(Journal(ROOT / "paper.sqlite"))
            with sync_playwright() as driver:
                reader = None
                first = True
                while not self.stop_event.is_set():
                    show = self.show_browser.is_set()
                    if show:
                        self.show_browser.clear()
                    if reader and not reader.context.pages:
                        reader = None
                    if reader is None and (first or show):
                        try:
                            reader = BrowserReader(driver, ROOT / "chrome")
                        except Error:
                            LOG.warning("VP Financials browser could not open")
                    first = False
                    if reader and show:
                        try:
                            reader.show_overview()
                        except (Error, ValueError):
                            LOG.warning("VP Financials browser could not show the strategy tab")
                    if reader:
                        try:
                            reader.maybe_sign_in()
                        except (Error, OSError):
                            # Never log browser errors from credential operations.
                            LOG.warning("VP Financials automatic sign-in could not complete")
                    for index in SYMBOLS:
                        signal = error = None
                        try:
                            if reader is None:
                                raise ValueError("VP Chrome is closed. Click Open worker sign-in to reopen it")
                            signal = reader.read(index)
                        except ValueError as exc:
                            error = str(exc)
                        except Error:
                            error = "VP Financials signal page could not be read"
                        portfolio.cycle(index, signal, error)
                    self.show_browser.wait(POLL_SECONDS)
                if reader:
                    reader.context.close()
        except (OSError, sqlite3.Error):
            LOG.exception("VP Sniper paper journal unavailable")
        finally:
            lock.release()


def dashboard():
    state = initial_state()
    path = ROOT / "paper.sqlite"
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT payload FROM runtime WHERE id=1").fetchone()
            if row:
                state = json.loads(row[0])
            state["trades"] = [json.loads(row[0]) for row in
                               db.execute("SELECT payload FROM trades ORDER BY exited_at DESC")]
    now = datetime.now(IST)

    def recent(stamp):
        return bool(stamp and timedelta(0) <= now - datetime.fromisoformat(stamp) < READER_MAX_AGE)

    state["reader_current"] = recent(state["updated_at"])
    for item in state["symbols"].values():
        item["signal_current"] = bool(state["reader_current"] and item.get("reader_ok")
                                      and recent(item.get("last_verified_at")))
    return state


worker = Worker()
