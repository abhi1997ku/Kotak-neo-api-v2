"""TRENDIKATERR paper engine. Only a validated local chart adapter may supply frames."""
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from threading import Event, Thread
import json
import math
import os
import sqlite3
import time as timer
from uuid import uuid4
import logging

import pandas as pd

from backend.indstocks_data import client
from backend.indstocks_monitor import refresh_master
from backend.market_freshness import MAX_QUOTE_AGE_SECONDS
from backend.supertrend_options import IST, PaperFillError, paper_fill, resolve_option
from backend.supertrend_paper import Config, INDEX_CODES, Journal
from backend.supertrend_worker import WorkerLock, data_error
from backend.trendikaterr_research import ResearchLedger

ROOT = Path(__file__).resolve().parent / "data" / "trendikaterr_paper"
BLOCKED = (
    "No verified local chart reader connected. Historical TRENDIKATERR plots were mapped "
    "in the shared tab, but automatic closed-candle reading has not been verified."
)
START, CUTOFF = time(9, 16), time(15, 15)
MINUTE = timedelta(minutes=1)
PUBLISH_GRACE = timedelta(seconds=8)
PUBLISHING = "Waiting for the latest closed candle to publish"
READER_RETRY_WINDOW = timedelta(seconds=15)


class ChartReadDelay(ValueError):
    """A recoverable delay, not an untrusted pane or confirmed disconnect."""


@dataclass(frozen=True)
class Settings:
    nifty_lots: int = 3
    banknifty_lots: int = 3
    itm_offset: int | None = 2
    carry_opening_signal: bool = False
    restart_entry_enabled: bool = False

    def lots(self, index):
        return self.nifty_lots if index == "NIFTY" else self.banknifty_lots


@dataclass(frozen=True)
class Label:
    candle_at: datetime  # Candle OPEN, with an explicit timezone.
    side: str
    spot: float  # Verified candle close.


@dataclass(frozen=True)
class Frame:
    """Per-pane snapshot from a trusted adapter, not an HTTP input.

    Generation must change after any interruption. Labels are plotted marks
    only; the adapter must prove pane identity, IST mapping and completeness
    through closed_through (a candle CLOSE timestamp) before emitting a frame.
    """
    index: str
    generation: str
    observed_at: datetime
    closed_through: datetime
    labels: tuple[Label, ...]
    opening_spot: float | None = None
    latest_spot: float | None = None
    candles: tuple = ()


def ist(value):
    if value.utcoffset() is None:
        raise ValueError("Chart timestamp has no timezone")
    return value.astimezone(IST)


def instruments_for(journal):
    path = journal.path.with_name("indstocks_fno.json")
    last_attempt = -float("inf")
    master_day = None
    rows = None

    def load(now):
        nonlocal last_attempt, master_day, rows
        if master_day != now.date():
            if timer.monotonic() - last_attempt < 30:
                raise PaperFillError("WAITING_CURRENT_INSTRUMENT_MASTER")
            last_attempt = timer.monotonic()
            refresh_master(now, path=path)
            rows = json.loads(path.read_text())
            master_day = now.date()
        return rows

    return load


class Trendikaterr:
    def __init__(self, journal, settings=Settings(), clock=lambda: datetime.now(IST),
                 provider=client, instruments=None):
        self.journal = journal
        self.settings = settings
        self.clock = clock
        self.provider = provider
        self.instruments = instruments_for(journal) if instruments is None else instruments
        self.state = journal.load(Config())
        self.state.update(strategy="TRENDIKATERR", config=asdict(settings), fills_enabled=False)
        self.generations = {}
        self.baselines = {}
        self.quote_checks = {}
        self.ready = set()
        started = ist(self.clock())
        self.restart_entry_at = {
            index: started + MINUTE
            for index, item in self.state["symbols"].items()
            if settings.carry_opening_signal and settings.restart_entry_enabled
            and started.weekday() < 5 and START <= started.time() < CUTOFF
            and item.get("startup_session") == started.date().isoformat()
            and not item["position"] and not item["exit_reason"]
        }
        self.seen = {event["id"]: event["side"] for event in self.state["events"]}
        for item in self.state["symbols"].values():
            item.setdefault("last_signal", None)
            item.pop("reader_retry", None)
            item.update(reader_status=BLOCKED, status=BLOCKED, pending=None)
            if settings.carry_opening_signal and item["position"]:
                item["exit_reason"] = item["exit_reason"] or "READER_INTERRUPTED"

    def block(self, index, reason, *, reader_failure=False):
        item = self.state["symbols"][index]
        self.generations.pop(index, None)
        self.ready.discard(index)
        item.update(status=reason, pending=None)
        if reader_failure:
            item["reader_status"] = reason
        if self.settings.carry_opening_signal and item["position"]:
            item.setdefault("interruption_reason", reason)
            if item["exit_reason"] not in {"SQUARE_OFF", "READER_INTERRUPTED", "QUOTE_INTERRUPTED"}:
                item["exit_reason"] = "READER_INTERRUPTED" if reader_failure else "QUOTE_INTERRUPTED"
                if reader_failure and item.get("reader_retry"):
                    item["interruption_attempts"] = item["reader_retry"]["attempts"]
        if reader_failure:
            item.pop("reader_retry", None)

    def wait_for_reader(self, index, now, reason):
        item = self.state["symbols"][index]
        self.ready.discard(index)
        item["pending"] = None
        if not self.settings.carry_opening_signal:
            self.block(index, reason, reader_failure=True)
            return
        retry = item.setdefault("reader_retry", {"started_at": now.isoformat(), "attempts": 0})
        retry["attempts"] += 1
        elapsed = now - datetime.fromisoformat(retry["started_at"])
        if elapsed >= READER_RETRY_WINDOW:
            self.block(index, f"{reason} after {retry['attempts']} failed reads", reader_failure=True)
        else:
            item.update(reader_status=f"Retrying chart (failed read {retry['attempts']}): {reason}",
                        status="Waiting for verified chart data; new entries blocked")

    def save(self):
        self.journal.save(self.state)

    def observe(self, index, frame, now, reader_error=None):
        item = self.state["symbols"][index]
        minute = now.replace(second=0, microsecond=0)
        if frame is None:
            if reader_error == PUBLISHING and now - minute < PUBLISH_GRACE:
                self.ready.discard(index)
                item.update(reader_status=PUBLISHING, status=PUBLISHING, pending=None)
                return
            if isinstance(reader_error, ChartReadDelay):
                self.wait_for_reader(index, now, str(reader_error))
                return
            self.block(index, reader_error or BLOCKED, reader_failure=True)
            return
        try:
            observed = ist(frame.observed_at)
            through = ist(frame.closed_through)
            latest = min(minute,
                         now.replace(hour=15, minute=30, second=0, microsecond=0))
            if frame.index != index or not frame.generation:
                raise ValueError("Chart pane identity not verified")
            if observed > now or through > observed:
                raise ValueError("Chart reported a future timestamp")
            if now - observed > timedelta(seconds=5):
                raise ChartReadDelay(f"Chart snapshot was {now.timestamp() - observed.timestamp():.1f}s old at validation")
            if through == latest - MINUTE and now - latest < PUBLISH_GRACE:
                self.ready.discard(index)
                item.update(reader_status=PUBLISHING, status=PUBLISHING, pending=None)
                return
            if through != latest:
                raise ChartReadDelay(f"Chart is verified through {through:%H:%M}, expected {latest:%H:%M} IST")
            labels = {}
            for label in frame.labels:
                candle = ist(label.candle_at)
                close = candle + MINUTE
                if (candle.second or candle.microsecond or label.side not in {"BUY", "SELL"}
                        or not math.isfinite(label.spot) or label.spot <= 0):
                    raise ValueError("Invalid plotted signal")
                if close > through:
                    continue  # The open candle is not actionable.
                if (close.date() != now.date() and not self.settings.carry_opening_signal
                        or not START <= close.time() <= time(15, 30)):
                    continue
                if candle in labels and labels[candle] != label:
                    raise ValueError("Conflicting labels on the same candle")
                recorded = self.seen.get(f"{index}:{candle.isoformat()}")
                if recorded and recorded != label.side:
                    raise ValueError("Previously confirmed label changed sides")
                labels[candle] = label
        except ChartReadDelay as exc:
            self.wait_for_reader(index, now, str(exc))
            return
        except (ValueError, TypeError, AttributeError) as exc:
            self.block(index, str(exc), reader_failure=True)
            return

        generation = (now.date(), frame.generation)
        baseline = self.generations.get(index) != generation
        self.generations[index] = generation
        self.ready.add(index)
        retry = item.pop("reader_retry", None)
        if retry:
            item["reader_recovery"] = dict(at=now.isoformat(), attempts=retry["attempts"])
        item["reader_status"] = f"Verified closed candles through {through:%H:%M} IST"
        item["status"] = "Baselining existing labels; waiting for a new signal" if baseline else "Waiting for a new signal"
        if baseline:
            item["pending"] = None
            self.baselines[index] = through
        forced_exit = item["exit_reason"] in {"READER_INTERRUPTED", "QUOTE_INTERRUPTED", "SQUARE_OFF"}
        last = item["last_signal"]
        for candle, label in sorted(labels.items()):
            stamp = candle.isoformat()
            key = f"{index}:{stamp}"
            if key in self.seen:
                continue
            close = candle + MINUTE
            signal = dict(index=index, side=label.side, candle_at=stamp,
                          closed_at=close.isoformat(), spot=label.spot)
            newest = not last or candle > datetime.fromisoformat(last["candle_at"])
            repeated = last and last["side"] == label.side
            if newest:
                item["last_signal"] = last = signal
            self.seen[key] = label.side
            self.state["events"].append(dict(id=key, at=now.isoformat(), **signal))
            position = item["position"]
            same_side = position and position["signal"]["side"] == label.side
            if (position and not same_side and not forced_exit
                    and candle > datetime.fromisoformat(position["signal"]["candle_at"])):
                item["exit_reason"] = "OPPOSITE_SIGNAL"
                item["pending"] = None
            if not newest:
                continue
            eligible = (close > self.baselines[index] and close == through
                        and START <= close.time() < CUTOFF)
            if self.settings.carry_opening_signal and repeated and not item["exit_reason"]:
                eligible = False
            item["pending"] = signal if eligible and not same_side and not forced_exit else None
            if same_side:
                item["status"] = "Repeated same-side signal ignored"

        day = now.date().isoformat()
        restart_at = self.restart_entry_at.get(index)
        if restart_at is not None:
            if now.date() != restart_at.date() or now.time() >= CUTOFF:
                self.restart_entry_at.pop(index)
                item["pending"] = None
                return
            if now < restart_at:
                item.update(pending=None, status=f"Restart warm-up until {restart_at:%H:%M:%S} IST")
                return
            spot = frame.latest_spot if frame.latest_spot is not None else frame.opening_spot
            if not labels or spot is None or not math.isfinite(spot) or spot <= 0:
                item.update(pending=None, status="Restart: waiting for verified signal history and current spot")
                return
            self.restart_entry_at.pop(index)
            label = labels[max(labels)]
            item["pending"] = dict(index=index, side=label.side,
                                   candle_at=ist(label.candle_at).isoformat(),
                                   closed_at=through.isoformat(), spot=spot, opening_entry=True)
            item["status"] = f"Restart entry: {label.side}"
            return
        if (self.settings.carry_opening_signal and baseline
                and START <= through.time() < CUTOFF and now.weekday() < 5
                and item.get("startup_session") != day):
            item["startup_session"] = day
            traded_today = any(trade["signal"]["index"] == index
                               and trade["entered_at"][:10] == day for trade in self.state["trades"])
            spot = frame.opening_spot if through.time() == START else frame.latest_spot
            if (not item["position"] and not forced_exit and not traded_today and last
                    and labels and spot is not None and math.isfinite(spot) and spot > 0):
                item["pending"] = dict(last, closed_at=through.isoformat(), spot=spot, opening_entry=True)
                entry = "Opening" if through.time() == START else "Late-start"
                item["status"] = f"{entry} entry: {last['side']}"

    def fill(self, contract, side):
        now = ist(self.clock())
        if now.weekday() >= 5 or not time(9, 15) <= now.time() < time(15, 30):
            raise PaperFillError("OUTSIDE_MARKET_SESSION")
        before = timer.monotonic()
        quote = self.provider.quotes([contract["code"]])
        duration = (quote.get("request_timing") or {}).get("http_seconds", timer.monotonic() - before)
        now = ist(self.clock())
        if now.weekday() >= 5 or not time(9, 15) <= now.time() < time(15, 30):
            raise PaperFillError("OUTSIDE_MARKET_SESSION")
        if side == "BUY" and now.time() >= CUTOFF:
            raise PaperFillError("ENTRY_CUTOFF")
        return paper_fill(contract["code"], quote, side, contract["quantity"], now, duration,
                          MAX_QUOTE_AGE_SECONDS, MAX_QUOTE_AGE_SECONDS, require_market_timestamp=False)

    def execute(self, index):
        item = self.state["symbols"][index]
        now = ist(self.clock())
        if item["position"] and (now.time() >= CUTOFF or
                datetime.fromisoformat(item["position"]["entered_at"]).date() < now.date()):
            item["exit_reason"] = "SQUARE_OFF"
        if not START <= now.time() < CUTOFF or now.weekday() >= 5:
            item.update(pending=None, status="Outside entry window (09:16–15:15 IST)")
        if item["position"] and item["exit_reason"]:
            position = item["position"]
            fill = self.fill(position["contract"], "SELL")
            self.state["trades"].append(dict(
                **position, exit_fill=fill, exited_at=ist(self.clock()).isoformat(),
                exit_reason=item["exit_reason"],
                interruption_reason=item.pop("interruption_reason", None),
                interruption_attempts=item.pop("interruption_attempts", None),
                gross_pnl=(fill["price"] - position["entry_fill"]["price"]) * fill["quantity"]))
            item.update(position=None, exit_reason=None, status="Position closed")
            self.save()  # Commit the close before attempting a reversal.
        if self.settings.carry_opening_signal and item["position"] and START <= now.time() < CUTOFF:
            minute = now.replace(second=0, microsecond=0)
            if self.quote_checks.get(index) != minute:
                self.quote_checks[index] = minute
                self.fill(item["position"]["contract"], "SELL")  # Check whether a full exit is executable.
        pending = item["pending"]
        if pending and not item["position"]:
            closed = datetime.fromisoformat(pending["closed_at"])
            now = ist(self.clock())
            if now - closed >= MINUTE or now.time() >= CUTOFF:
                item.update(pending=None, status="Entry signal expired")
                return
            contract = resolve_option(self.instruments(pd.Timestamp(now)), index,
                                      "CE" if pending["side"] == "BUY" else "PE",
                                      pending["spot"], now, self.settings.lots(index),
                                      itm_offset=self.settings.itm_offset)
            if ist(self.clock()) - closed >= MINUTE:
                item.update(pending=None, status="Entry signal expired")
                return
            fill = self.fill(contract, "BUY")
            now = ist(self.clock())
            if now - closed >= MINUTE or now.time() >= CUTOFF:
                item.update(pending=None, status="Entry signal expired")
                return
            item.update(position=dict(id=uuid4().hex, signal=pending, contract=contract,
                                      entered_at=now.isoformat(), entry_fill=fill),
                        pending=None, status="Position open")

    def cycle(self, frames, errors=None, *, already_observed=()):
        for index in INDEX_CODES:
            if index not in already_observed:
                self.observe(index, frames.get(index), ist(self.clock()), (errors or {}).get(index))
        self.state["fills_enabled"] = bool(self.ready)
        self.state["updated_at"] = ist(self.clock()).isoformat()
        self.save()
        for index in INDEX_CODES:
            try:
                self.execute(index)
            except PaperFillError as exc:
                if self.settings.carry_opening_signal:
                    self.block(index, exc.reason)
                else:
                    self.state["symbols"][index]["status"] = exc.reason
            except (ValueError, RuntimeError, OSError) as exc:
                reason = data_error(exc, "TRENDIKATERR_DATA")
                if self.settings.carry_opening_signal:
                    self.block(index, reason)
                else:
                    self.state["symbols"][index]["status"] = reason
            self.save()


class TrendikaterrWorker:
    def __init__(self, read_frames=None):
        self.read_frames = read_frames
        self.stop_event = Event()
        self.thread = None

    def start(self):
        self.stop_event.clear()
        self.thread = Thread(target=self.run, name="trendikaterr-paper", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)

    def run(self):
        ROOT.mkdir(parents=True, exist_ok=True)
        lock = WorkerLock(ROOT / "worker.lock")
        if not lock.acquire():
            return
        reader = None
        research_stop = Event()
        sampler = None
        try:
            engine = Trendikaterr(Journal(ROOT / "paper.sqlite"), Settings(
                nifty_lots=int(os.getenv("TRENDIKATERR_NIFTY_LOTS", "1")),
                banknifty_lots=int(os.getenv("TRENDIKATERR_BANKNIFTY_LOTS", "1")),
                itm_offset=int(os.getenv("TRENDIKATERR_ITM_OFFSET", "0")) or None,
                carry_opening_signal=True,
                restart_entry_enabled=os.getenv("TRENDIKATERR_OPERATOR_START") == "1"))
            if self.read_frames is None:
                from backend.trendikaterr_chart import ChromeTableReader
                reader = ChromeTableReader(ROOT / "chrome")
            read_frames = self.read_frames if reader is None else reader.read
            research = None
            if reader:
                try:
                    research = ResearchLedger(ROOT / "research.sqlite")
                    sampler = Thread(target=research.sample,
                                     args=(engine.provider, engine.journal, Config(), research_stop),
                                     name="trendikaterr-research", daemon=True)
                    sampler.start()
                except (sqlite3.Error, OSError):
                    logging.getLogger(__name__).exception("TRENDIKATERR research ledger unavailable")
            while not self.stop_event.is_set():
                observed = set()

                def on_pane(index, frame, error):
                    engine.observe(index, frame, ist(engine.clock()), error)
                    observed.add(index)
                    if research and frame and frame.candles and index in engine.ready:
                        try:
                            research.candles(frame)
                        except (sqlite3.Error, OSError):
                            logging.getLogger(__name__).exception("TRENDIKATERR research candle write failed")

                try:
                    frames = reader.read(on_pane=on_pane,
                                         on_history=research.candles if research else None) if reader else read_frames()
                except Exception:
                    logging.getLogger(__name__).exception("TRENDIKATERR reader disconnected")
                    frames = {}
                engine.cycle(frames, reader.errors if reader else None, already_observed=observed)
                self.stop_event.wait(2)
        finally:
            research_stop.set()
            if sampler:
                sampler.join(timeout=4)
            if reader:
                reader.close()
            lock.release()


def dashboard():
    state = Journal(ROOT / "paper.sqlite").load(Config())
    if state.get("strategy") != "TRENDIKATERR":
        state = Trendikaterr(Journal(ROOT / "paper.sqlite"),
                            Settings(1, 1, None, True)).state
    if state["fills_enabled"] and datetime.now(IST) - datetime.fromisoformat(state["updated_at"]) > timedelta(seconds=10):
        state["fills_enabled"] = False
        for item in state["symbols"].values():
            item["reader_status"] = "Chart reader heartbeat expired"
    research_path = ROOT / "research.sqlite"
    if research_path.exists():
        positions = [item["position"] for item in state["symbols"].values() if item["position"]]
        try:
            ResearchLedger(research_path, create=False).add_excursions(positions + state["trades"])
        except sqlite3.Error:
            logging.getLogger(__name__).exception("TRENDIKATERR research summary unavailable")
    return {key: state[key] for key in ("strategy", "config", "symbols", "trades", "fills_enabled")}


worker = TrendikaterrWorker()
