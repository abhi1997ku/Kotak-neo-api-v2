"""Dedicated live VP signal reader; no order placement or paper portfolio."""
import asyncio
from time import monotonic
from datetime import datetime, timedelta
import logging
from pathlib import Path
from threading import Event, Lock, Thread

from backend import kotak_mail
from backend.vp_sniper_reader import BrowserReader, IST, SYMBOLS

LOG = logging.getLogger(__name__)


class LiveFeed:
    def __init__(self):
        self.profile = Path(__file__).resolve().parent / "data" / "vp_sniper_live" / "chrome"
        self.stopped = Event()
        self.wake = Event()
        self.lock = Lock()
        self.thread = None
        self.items = {}

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.started_at = monotonic()
        self.items.clear()
        self.stopped.clear()
        self.wake.clear()
        self.thread = Thread(target=self.run, name="vp-live-reader", daemon=True)
        self.thread.start()

    def stop(self):
        self.stopped.set()
        self.wake.set()
        if self.thread:
            self.thread.join()

    def record(self, index, signal=None, error=None):
        with self.lock:
            item = self.items.setdefault(index, {})
            item["error"] = error
            if signal:
                item["verified_at"] = datetime.now(IST).isoformat()
                item["signal"] = dict(at=signal.at.isoformat(), side=signal.side, active=signal.active,
                                      entry=signal.entry, stop=signal.stop)

        if not self.stopped.is_set():
            self.report_health(index, error)
            if signal:
                kotak_mail.vp_stop_observed(index, signal)

    def report_health(self, index, error):
        kotak_mail.incident(f"{index} VP feed", error, title=f"{index} VP feed unavailable",
                            once_until_recovery=True)

    def check_freshness(self):
        if self.stopped.is_set() or monotonic() - self.started_at < 45:
            return
        for index in SYMBOLS:
            state = self.status(index)
            if not state["verified"]:
                self.report_health(index, state.get("error") or "No verified VP signal card in the last 45 seconds.")

    async def watch_freshness(self):
        while True:
            await asyncio.sleep(5)
            await asyncio.to_thread(self.check_freshness)

    def status(self, index):
        with self.lock:
            item = self.items.get(index, {}).copy()
        stamp = item.get("verified_at")
        fresh = bool(stamp and timedelta(0) <= datetime.now(IST) - datetime.fromisoformat(stamp) < timedelta(seconds=45))
        item["verified"] = fresh and not item.get("error") and not self.stopped.is_set()
        item["status"] = ("VP signal verified" if item["verified"] else item.get("error") or
                          ("VP signal stale" if stamp else "Starting VP reader"))
        return item

    def run(self):
        while not self.stopped.is_set():
            try:
                from playwright.sync_api import Error, sync_playwright
                with sync_playwright() as driver:
                    reader = BrowserReader(driver, self.profile)
                    try:
                        while not self.stopped.is_set():
                            if self.wake.is_set():
                                self.wake.clear()
                                reader.show_overview()
                            reader.maybe_sign_in()
                            for index in SYMBOLS:
                                if self.stopped.is_set():
                                    break
                                try:
                                    self.record(index, reader.read(index))
                                except ValueError as exc:
                                    self.record(index, error=str(exc))
                                except Error:
                                    if not reader.context.pages:
                                        raise
                                    self.record(index, error="Could not verify the VP signal card")
                            self.wake.wait(10)
                    finally:
                        reader.context.close()
            except Exception as exc:
                LOG.warning("Live VP reader unavailable: %s", type(exc).__name__)
                for index in SYMBOLS:
                    self.record(index, error="VP reader unavailable; retrying Chrome connection")
                self.wake.wait(10)
                self.wake.clear()


feed = LiveFeed()
