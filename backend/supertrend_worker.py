"""Background INDstocks data reader and paper-only Supertrend execution loop.

No broker SDK, authentication session or order-placement route is used.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

from backend.indstocks_data import client, INDstocksError
from backend.indstocks_monitor import completed_bars, refresh_master
from backend.paper_ticks import PaperTicks, PaperQuotes
from backend.stream_candles import StreamCandles
from backend.supertrend_options import PaperFillError, paper_fill, resolve_option
from backend.supertrend_paper import Config, INDEX_CODES, Journal, Portfolio, ROOT
from backend.supertrend_signals import supertrend


def data_error(exc: Exception, prefix: str) -> str:
    """Map sanitized transport errors to useful UI reasons without leaking payloads."""
    if isinstance(exc, INDstocksError):
        message = str(exc).lower()
        if "token rejected" in message or "token" in message and "set " in message:
            return "INDSTOCKS_TOKEN_REQUIRED"
        if "rate limit" in message:
            return "INDSTOCKS_RATE_LIMIT"
        return "INDSTOCKS_DATA_UNAVAILABLE"
    return f"{prefix}_{type(exc).__name__}"


class WorkerLock:
    """OS-held lock releases on process exit; a second server cannot trade twice."""

    def __init__(self, path: Path):
        self.path, self.handle = Path(path), None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        if not self.path.stat().st_size:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self.handle = handle
        return True

    def release(self) -> None:
        if self.handle:
            self.handle.close()
            self.handle = None


def merge_candles(old: list[dict], fresh: list[dict], now: pd.Timestamp,
                  *, revisions: list[dict] | None = None) -> list[dict]:
    """Reconcile valid provider corrections without changing past trade decisions.

    Providers can finalize a high/low after a minute closes. Keep an audit of
    changed prices and advance the history instead of rejecting every new bar.
    Conflicting duplicate rows within one response remain invalid.
    """
    merged = {row["ts"]: dict(row) for row in old}
    incoming = {}
    changes = []
    for row in fresh:
        stamp = float(row["ts"])
        if not math.isfinite(stamp) or stamp != int(stamp) or int(stamp) % 60:
            raise ValueError("INVALID_CANDLE_TIMESTAMP")
        if stamp + 60 > now.timestamp():
            continue
        bar = {key: row[key] for key in ("ts", "o", "h", "l", "c", "v")}
        if "source" in row:
            bar["source"] = row["source"]
        local = pd.Timestamp(stamp, unit="s", tz="UTC").tz_convert("Asia/Kolkata")
        if not "09:15" <= local.strftime("%H:%M") < "15:30":
            continue  # Session-end/provider placeholders cannot affect this strategy.
        prices = [bar[key] for key in ("o", "h", "l", "c")]
        if any(isinstance(p, bool) or not isinstance(p, (int, float)) or not math.isfinite(p) or p <= 0 for p in prices):
            raise ValueError("INVALID_CANDLE_DATA")
        if not bar["l"] <= min(bar["o"], bar["c"]) <= max(bar["o"], bar["c"]) <= bar["h"]:
            raise ValueError("INVALID_CANDLE_DATA")
        if stamp in incoming and incoming[stamp] != bar:
            raise ValueError("DUPLICATE_PROVIDER_CANDLE")
        incoming[stamp] = bar
        if stamp in merged and any(merged[stamp][key] != bar[key] for key in ("o", "h", "l", "c")):
            changes.append(dict(timestamp=local.isoformat(), before=merged[stamp], after=bar))
        merged[stamp] = bar
    if revisions is not None:
        revisions.extend(changes)
    return sorted(merged.values(), key=lambda row: row["ts"])


def validate_continuity(bars: pd.DataFrame) -> None:
    """No manufactured bars and no ATR calculation across missing intraday minutes."""
    for _, day in bars.groupby(bars.index.date):
        if len(day) > 1 and (day.index.to_series().diff().iloc[1:] != pd.Timedelta(minutes=1)).any():
            raise ValueError("INTRADAY_CANDLE_GAP")
        if day.index[0].strftime("%H:%M") != "09:15":
            raise ValueError("MISSING_SESSION_OPEN")
    days = list(bars.groupby(bars.index.date))
    for _, day in days[:-1]:
        if day.index[-1].strftime("%H:%M") != "15:29":
            raise ValueError("INCOMPLETE_PRIOR_SESSION")


class SupertrendWorker:
    """One thread owns history, decisions and fills; two index positions are independent."""

    def __init__(self, root: Path = ROOT, provider=client, config: Config = Config(),
                 clock=None, tick_factory=PaperTicks, quote_factory=PaperQuotes,
                 option_tick_factory=PaperTicks, background_history: bool = True):
        self.root, self.provider, self.config = Path(root), provider, config
        self.clock = clock or (lambda: pd.Timestamp.now(tz="Asia/Kolkata"))
        self.tick_factory = tick_factory
        self.quote_factory = quote_factory
        self.option_tick_factory = option_tick_factory
        self.thread = None
        self.stopped = threading.Event()
        self.wakeup = threading.Event()
        self.last_gap_wakeup = -float("inf")
        self.notification_lock = threading.Lock()
        self.portfolio = None
        self.ticks: dict = {}
        self.option_streams: dict = {}
        self.option_ticks: dict = {}
        self.quote_batch: dict | None = None
        self.background_history = background_history
        self.history_executor = None
        self.history_job = None
        self.requested_options: dict[str, str] = {}
        self.builders = {name: StreamCandles(max_tick_lag_seconds=config.quote_max_age_seconds) for name in config.symbols}
        self.stream_gaps = {name: 0 for name in config.symbols}
        self.rest_initialized: set[str] = set()
        self.history_session = None
        self.candles = {name: [] for name in config.symbols}
        self.last_history_attempt = -float("inf")
        self.last_history_minute = None
        self.master = []
        self.master_day = None
        self.last_master_attempt = -float("inf")

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self.stopped.clear()
        self.thread = threading.Thread(target=self.run, name="supertrend-paper", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stopped.set()
        self.wakeup.set()
        if self.thread:
            # In-flight HTTP requests have bounded timeouts. Keep the OS lock until
            # the owning thread has finished, even during FastAPI shutdown.
            self.thread.join()

    def notify_feed(self, reason: str) -> None:
        """Coalesce actionable events; ordinary ticks never cause full journal cycles."""
        if reason == "STREAM_GAP":
            with self.notification_lock:
                now = time.monotonic()
                if now - self.last_gap_wakeup < 0.5:
                    return  # A burst of invalid frames must not spin the journal loop.
                self.last_gap_wakeup = now
        if reason in {"MINUTE_BOUNDARY", "STREAM_GAP", "CONNECTED"}:
            self.wakeup.set()

    def run(self) -> None:
        lock = WorkerLock(self.root / "worker.lock")
        if not lock.acquire():
            return
        try:
            self.portfolio = Portfolio(Journal(self.root / "paper.sqlite"), self.config)
            for name in self.config.symbols:
                path = self.root / f"{name}_candles.json"
                self.candles[name] = json.loads(path.read_text()) if path.exists() else []
            while not self.stopped.is_set():
                self.wakeup.clear()
                if self.stopped.is_set():
                    break
                self.cycle()
                if self.stopped.is_set():
                    break
                self.wakeup.wait(self.config.poll_seconds)
        except Exception as exc:
            # No raw HTTP response or token-bearing traceback is sent to the UI.
            if self.portfolio:
                try:
                    self.portfolio.heartbeat(self.clock(), f"WORKER_STOPPED_{type(exc).__name__}", False)
                except Exception:
                    pass  # A failed journal must never be followed by more fills.
        finally:
            try:
                if self.history_executor:
                    self.history_executor.shutdown(wait=True, cancel_futures=True)
                for receiver in list(self.ticks.values()) + list(self.option_streams.values()) + list(self.option_ticks.values()):
                    receiver.stop()
                self.ticks.clear()
                self.option_streams.clear()
                self.option_ticks.clear()
                if self.portfolio and self.stopped.is_set():
                    self.portfolio.heartbeat(self.clock(), "STOPPED", False)
            finally:
                lock.release()

    def cycle(self) -> None:
        now = self.clock()
        if self.history_session != now.date():
            if self.history_session is not None:
                self.rest_initialized.clear()
                self.last_history_attempt = -float("inf")
            self.history_session = now.date()
        portfolio = self.portfolio
        portfolio.heartbeat(now, "RUNNING")
        portfolio.enforce_session(now)
        self.poll_history()
        regular = now.weekday() < 5 and "09:15" <= now.strftime("%H:%M") < "15:30"
        if not regular:
            session_end = now.normalize() + pd.Timedelta(hours=15, minutes=30)
            preopen = "08:45" <= now.strftime("%H:%M") < "09:15"
            catch_up = now >= session_end and self.last_history_minute != session_end
            if now.weekday() < 5 and (preopen or catch_up) and time.monotonic() - self.last_history_attempt >= 60:
                # Warm ATR from earlier sessions before the first live candle closes.
                self.request_history(now)
            preconnect = now.weekday() < 5 and "09:14" <= now.strftime("%H:%M") < "09:15"
            for receiver in [*self.option_streams.values(), *self.option_ticks.values()]:
                receiver.stop()
            self.option_streams.clear()
            self.option_ticks.clear()
            if preconnect:
                self.ensure_index_streams()
                self.consume_streams(self.clock())
            else:
                for receiver in self.ticks.values():
                    receiver.stop()
                self.ticks.clear()
                self.builders = {name: StreamCandles(max_tick_lag_seconds=self.config.quote_max_age_seconds)
                                 for name in self.config.symbols}
            def offline(state):
                for item in state["symbols"].values():
                    if not preconnect:
                        item["stream"] = dict(connected=False, fresh=False, last_error="OUTSIDE_MARKET_SESSION")
                    item["quote_clock"] = dict(status="OUTSIDE_MARKET_SESSION", provider_time_verified=False,
                                               exchange_time_verified=False)
            portfolio.apply(offline, now)
            if now.strftime("%H:%M") < "09:15":
                def waiting(state):
                    for item in state["symbols"].values():
                        if item.get("line") is not None and item.get("data_error") in {None, "WAITING_COMPLETED_MINUTE", "STALE_CANDLES"}:
                            item.update(status="READY_FOR_MARKET_OPEN", data_error=None)
                portfolio.apply(waiting, now)
            portfolio.heartbeat(now, "OUTSIDE_MARKET_SESSION")
            return
        self.ensure_index_streams()
        # Establish the same historical ATR baseline, while receiver threads
        # collect ticks independently of the initial REST request's latency.
        initial = [name for name in self.config.symbols if name not in self.rest_initialized]
        if initial and time.monotonic() - self.last_history_attempt >= self.config.history_retry_seconds:
            self.request_history(now, names=initial)
        self.consume_streams(self.clock())
        now = self.clock()
        expected = now.floor("min")
        missing = [name for name in self.config.symbols
                   if self.portfolio.state["symbols"][name].get("last_input_bar") != expected.isoformat()]
        if (missing and now.strftime("%H:%M") >= "09:16"
                and (now - expected).total_seconds() >= self.config.stream_close_grace_seconds
                and time.monotonic() - self.last_history_attempt >= self.config.history_retry_seconds):
            # REST is a recovery path for missing/incomplete streamed minutes,
            # not the normal clock for completed-bar strategy evaluation.
            self.request_history(now, names=missing)
        self.execute_all()
        # Keep only streams needed by current positions or the next pending fill.
        active_codes = {item["position"]["code"] for item in portfolio.state["symbols"].values() if item.get("position")}
        active_codes.update(self.requested_options[name] for name, item in portfolio.state["symbols"].items()
                            if item.get("pending") and name in self.requested_options)
        active_codes.update(item["pending"]["contract"]["code"] for item in portfolio.state["symbols"].values()
                            if (item.get("pending") or {}).get("contract"))
        for streams in (self.option_streams, self.option_ticks):
            for code, receiver in list(streams.items()):
                if code not in active_codes:
                    receiver.stop()
                    del streams[code]
        portfolio.heartbeat(self.clock(), "RUNNING")

    def ensure_index_streams(self) -> None:
        """Connect before 09:15 so the opening minute can have full coverage."""
        for name in self.config.symbols:
            if name not in self.ticks:
                self.ticks[name] = (PaperTicks(INDEX_CODES[name], provider=self.provider,
                                             max_age_seconds=self.config.quote_max_age_seconds,
                                             on_update=self.notify_feed) if self.tick_factory is PaperTicks
                                    else self.tick_factory(INDEX_CODES[name]))

    def consume_streams(self, now: pd.Timestamp) -> None:
        """Commit only complete timestamped stream candles; keep gap repair explicit."""
        for name, receiver in self.ticks.items():
            ticks, _, fresh, health = receiver.drain_snapshot()
            # Receiver threads can append ticks after the cycle's clock was
            # sampled, including while the previous index commits its journal.
            # Compare this atomic batch with a clock taken AFTER its capture.
            now = self.clock()
            generation = health.get("gap_generation", 0)
            gap = health.get("overflow", False) or generation != self.stream_gaps[name]
            self.stream_gaps[name] = generation
            result = self.builders[name].ingest(ticks, now, connected=health["connected"], gap=gap)
            def status(state):
                state["symbols"][name]["stream"] = dict(health, fresh=fresh,
                                                         candle_issues=result["issues"])
            self.portfolio.apply(status, now)
            # Initial handshake before the first tick is not a lost minute.
            # Preserve the pre-open baseline so a complete 09:15 bar can signal.
            interrupted = (gap or health.get("last_error") or result.get("repair_from") is not None
                           or (not health["connected"] and health.get("provider_at") is not None))
            if interrupted and now.strftime("%H:%M") >= "09:15":
                if gap or self.portfolio.state["symbols"][name].get("data_error") != "STREAM_GAP_WAITING_REPAIR":
                    self.portfolio.record_feed_issue(name, health, result["issues"], now)
                self.portfolio.block(name, "STREAM_GAP_WAITING_REPAIR", now, cancel_entry=True, data_issue=True)
                self.portfolio.armed.discard(name)
            fresh_rows = [row for row in result["candles"] if not self.candles[name] or
                          row["ts"] > max(r["ts"] for r in self.candles[name])]
            if fresh_rows and name in self.rest_initialized:
                try:
                    merged = merge_candles(self.candles[name], fresh_rows, now)
                    self.commit_candles(name, merged, now, source="STREAM")
                except (ValueError, KeyError, TypeError):
                    self.portfolio.block(name, "STREAM_CANDLE_GAP_WAITING_REPAIR", now, cancel_entry=True, data_issue=True)
                    self.portfolio.armed.discard(name)

    def commit_candles(self, name: str, merged: list[dict], now: pd.Timestamp,
                       *, source: str, revisions: list[dict] | None = None) -> pd.DataFrame:
        """Persist source candles and audit before applying a live decision."""
        bars, five = completed_bars(merged, now)
        validate_continuity(bars)
        width = self.config.signal_minutes(name)
        signal_bars = bars
        if width > 1:
            grouped = bars.resample(f"{width}min")
            signal_bars = grouped.agg(dict(Open="first", High="max", Low="min", Close="last"))
            signal_bars = signal_bars.loc[grouped.size() == width]
        calculated = supertrend(signal_bars, now, atr_length=self.config.atr_length,
                                multiplier=self.config.multiplier, timeframe_minutes=width)
        if self.config.chop_efficiency_min is not None and name == "NIFTY":
            bias = supertrend(five, now, atr_length=self.config.atr_length,
                              multiplier=self.config.multiplier, timeframe_minutes=5)
            bias.index = pd.DatetimeIndex(bias.closed_at)
            calculated["entry_bias"] = bias.direction.reindex(
                pd.DatetimeIndex(calculated.closed_at), method="ffill").to_numpy()
            calculated["entry_efficiency"] = calculated.groupby(calculated.index.date).Close.transform(
                lambda close: close.diff(15).abs() / close.diff().abs().rolling(15).sum().where(
                    lambda movement: movement > 0))
        if revisions:
            self.portfolio.record_revisions(name, revisions, self.clock())
        path = self.root / f"{name}_candles.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(merged, allow_nan=False), encoding="utf-8")
        temporary.replace(path)
        self.candles[name] = merged
        input_close = bars.index[-1] + pd.Timedelta(minutes=1)
        self.portfolio.observe(name, calculated, self.clock(), history_revised=bool(revisions),
                               input_close=input_close)
        self.portfolio.apply(lambda state: state["symbols"][name].update(signal_source=source), self.clock())
        return calculated

    def history_request(self, now: pd.Timestamp, names: list[str] | None = None) -> dict:
        """Snapshot the history bounds on the owning thread."""
        names = list(self.config.symbols) if names is None else names
        self.last_history_attempt = time.monotonic()
        starts = []
        for name in names:
            rows = self.candles[name]
            start = (pd.Timestamp(rows[-1]["ts"], unit="s", tz="UTC") - pd.Timedelta(minutes=5)
                     if rows else now.normalize() - pd.Timedelta(days=6) + pd.Timedelta(hours=9, minutes=15))
            if name not in self.rest_initialized or now.strftime("%H:%M") < "09:15":
                close = self.prior_close_window(name, now)
                if close is not None:
                    start = min(start, close[0])
            starts.append(start)
        start = min(starts)
        end = min(now, start + pd.Timedelta(days=7))
        return dict(now=now, names=names, codes=[INDEX_CODES[name] for name in names],
                    start_ms=int(start.timestamp()*1000), end_ms=int(end.timestamp()*1000))

    def prior_close_window(self, name: str, now: pd.Timestamp) -> pd.DatetimeIndex | None:
        """Use the last cached trading date, including across weekends and holidays."""
        opening = now.normalize()
        latest = next((row for row in reversed(self.candles[name]) if row["ts"] < opening.timestamp()), None)
        if latest is None:
            return None
        day = pd.Timestamp(latest["ts"], unit="s", tz="UTC").tz_convert(now.tz).normalize()
        return pd.date_range(day + pd.Timedelta(hours=15, minutes=15), periods=15, freq="min")

    def history_failed(self, names: list[str], exc: Exception) -> None:
        for name in names:
            self.portfolio.block(name, data_error(exc, "HISTORY"), self.clock(), cancel_entry=True, data_issue=True)
            self.portfolio.armed.discard(name)

    def request_history(self, now: pd.Timestamp, *, names: list[str] | None = None) -> None:
        """Fetch off the decision thread; only that thread may commit returned candles."""
        if not self.background_history:
            self.refresh_history(now, names=names)
            return
        if self.history_job is not None:
            return
        request = self.history_request(now, names)
        if self.history_executor is None:
            self.history_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="paper-history")
        future = self.history_executor.submit(self.provider.history, request["codes"], request["start_ms"], request["end_ms"])
        self.history_job = (future, request)
        future.add_done_callback(lambda _: self.wakeup.set())

    def poll_history(self) -> None:
        if self.history_job is None or not self.history_job[0].done():
            return
        future, request = self.history_job
        self.history_job = None
        try:
            response = future.result()
        except Exception as exc:
            self.history_failed(request["names"], exc)
            return
        self.apply_history(response, request["now"], request["names"])

    def refresh_history(self, now: pd.Timestamp, *, names: list[str] | None = None) -> None:
        """Synchronous maintenance/test path; live cycles use request_history."""
        request = self.history_request(now, names)
        try:
            response = self.provider.history(request["codes"], request["start_ms"], request["end_ms"])
        except Exception as exc:
            self.history_failed(request["names"], exc)
            return
        self.apply_history(response, now, request["names"])

    def apply_history(self, response: dict, now: pd.Timestamp, names: list[str]) -> None:
        """Reconcile fetched history serially with already committed stream candles."""
        all_current = True
        commit_at = self.clock()
        expected = min(commit_at.floor("min"), commit_at.normalize() + pd.Timedelta(hours=15, minutes=30))
        for name in names:
            try:
                fresh = response["data"].get(INDEX_CODES[name], {}).get("candles", [])
                if not fresh:
                    raise ValueError("MISSING_INDEX_CANDLES")
                if name not in self.rest_initialized:
                    close = self.prior_close_window(name, now)
                    if close is not None:
                        received = {row["ts"] for row in fresh}
                        if any(at.timestamp() not in received for at in close):
                            raise ValueError("WAITING_PRIOR_CLOSE_REFRESH")
                revisions = []
                merged = merge_candles(self.candles[name], fresh, now, revisions=revisions)
                self.commit_candles(name, merged, commit_at, source="REST_REPAIR", revisions=revisions)
                if now.date() == commit_at.date():
                    self.rest_initialized.add(name)
                input_close = self.portfolio.state["symbols"][name].get("last_input_bar")
                current = bool(input_close and pd.Timestamp(input_close) >= expected)
                all_current &= current
                if not current:
                    self.portfolio.block(name, "WAITING_COMPLETED_MINUTE", self.clock(), data_issue=True)
            except (ValueError, KeyError, TypeError) as exc:
                all_current = False
                # Only known validation labels are exposed, never arbitrary provider payloads.
                reason = str(exc) if str(exc) in {"DUPLICATE_PROVIDER_CANDLE", "INTRADAY_CANDLE_GAP", "MISSING_SESSION_OPEN", "INCOMPLETE_PRIOR_SESSION", "MISSING_INDEX_CANDLES", "WAITING_PRIOR_CLOSE_REFRESH"} else "INVALID_CANDLE_DATA"
                self.portfolio.block(name, reason, self.clock(), cancel_entry=True, data_issue=True)
                self.portfolio.armed.discard(name)
        if all_current:
            self.last_history_minute = expected

    def fresh_spot(self, name: str, now: pd.Timestamp) -> float:
        receiver = self.ticks.get(name)
        if receiver is None:
            raise PaperFillError("WAITING_FRESH_UNDERLYING_TICK")
        # Sample under the receiver lock, then validate against a post-snapshot
        # clock; a tick arriving while selecting the contract is not future data.
        latest, fresh = receiver.latest_tick()
        now = self.clock()
        if not fresh or not latest or any(not 0 <= (now - pd.Timestamp(latest[key])).total_seconds() <= self.config.quote_max_age_seconds
                                         for key in ("received_at", "provider_at")):
            raise PaperFillError("WAITING_FRESH_UNDERLYING_TICK")
        return float(latest["price"])

    def fetch_quotes(self, codes: list[str]) -> tuple[dict, float]:
        """Measure wire time separately from local scheduling; retain both in evidence."""
        started = time.monotonic()
        response = self.provider.quotes(codes)
        elapsed = time.monotonic() - started
        timing = response.get("request_timing") or {}
        return response, timing.get("http_seconds", elapsed)

    def option_quote(self, contract: dict, side: str) -> dict:
        now = self.clock()
        if now.weekday() >= 5 or not "09:15" <= now.strftime("%H:%M") < "15:30":
            raise PaperFillError("OUTSIDE_MARKET_SESSION")
        code = contract["code"]
        self.requested_options[contract["index"]] = code
        timing = None
        try:
            policy = self.config.quote_time_policy
            if policy not in {"receipt_estimate", "provider_event_required"}:
                raise PaperFillError("INVALID_QUOTE_TIME_POLICY")
            duration = 0.0
            if policy == "receipt_estimate":
                if self.quote_batch and code in self.quote_batch["codes"]:
                    if self.quote_batch.get("error"):
                        raise self.quote_batch["error"]
                    response, duration = self.quote_batch["result"]
                else:
                    response, duration = self.fetch_quotes([code])
                timing = response.get("request_timing")
            else:
                if code not in self.option_streams:
                    self.option_streams[code] = (PaperQuotes(code, provider=self.provider,
                                                            max_age_seconds=self.config.quote_max_age_seconds)
                                                  if self.quote_factory is PaperQuotes
                                                  else self.quote_factory(code))
                response = self.option_streams[code].snapshot(now)
            now = self.clock()
            if now.weekday() >= 5 or not "09:15" <= now.strftime("%H:%M") < "15:30":
                raise PaperFillError("OUTSIDE_MARKET_SESSION")
            fill = paper_fill(code, response, side, contract["quantity"], now, duration,
                              self.config.quote_max_age_seconds, self.config.quote_max_age_seconds,
                              require_market_timestamp=policy == "provider_event_required")
            clock = dict(status="PROVIDER_TIME_VERIFIED" if fill["provider_time_verified"] else "RECEIPT_ONLY_ESTIMATE",
                         received_at=fill["received_at"], receipt_time_verified=True,
                         request_timing=timing,
                         source="INDSTOCKS_REST_DEPTH" if policy == "receipt_estimate" else "INDSTOCKS_WS_ENVELOPE",
                         **{key: fill[key] for key in (
                "market_data_at", "market_time_kind", "market_time_source", "provider_time_verified", "exchange_time_verified")})
            self.portfolio.apply(lambda state: state["symbols"][contract["index"]].update(quote_clock=clock), now)
            return fill
        except PaperFillError as exc:
            clock = dict(status=exc.reason, provider_time_verified=False, exchange_time_verified=False,
                         request_timing=timing)
            self.portfolio.apply(lambda state: state["symbols"][contract["index"]].update(quote_clock=clock), now)
            raise
        except Exception as exc:
            clock = dict(status=data_error(exc, "OPTION_QUOTE"), provider_time_verified=False,
                         exchange_time_verified=False, receipt_time_verified=False,
                         request_timing=getattr(exc, "request_timing", timing))
            self.portfolio.apply(lambda state: state["symbols"][contract["index"]].update(quote_clock=clock), self.clock())
            raise

    def instruments(self, now: pd.Timestamp) -> list[dict]:
        if self.master_day != now.date():
            if time.monotonic() - self.last_master_attempt < 30:
                raise PaperFillError("WAITING_CURRENT_INSTRUMENT_MASTER")
            self.last_master_attempt = time.monotonic()
            refresh_master(now)
            path = Path(__file__).resolve().parent / "data" / "indstocks_fno.json"
            self.master = json.loads(path.read_text())
            self.master_day = now.date()
        return self.master

    def option_ltp(self, code: str) -> tuple[dict | None, bool]:
        """Subscribe only selected contracts, keeping LTP independent of depth HTTP."""
        if code not in self.option_ticks:
            self.option_ticks[code] = (PaperTicks(code, provider=self.provider, buffer_ticks=False,
                                                max_age_seconds=self.config.quote_max_age_seconds)
                                       if self.option_tick_factory is PaperTicks else self.option_tick_factory(code))
        return self.option_ticks[code].latest_tick()

    def prepare_entry(self, name: str) -> dict:
        """Pin the selected contract for a market entry; LTP is only a display feed."""
        item = self.portfolio.state["symbols"][name]
        if self.history_session is not None and name not in self.rest_initialized:
            raise PaperFillError("WAITING_PRIOR_CLOSE_REFRESH")
        if name not in self.portfolio.armed:
            raise PaperFillError("WAITING_SIGNAL_RECOVERY")
        input_close = item.get("last_input_bar", item.get("last_bar"))
        if item.get("data_error") or not input_close or pd.Timestamp(input_close) < self.clock().floor("min"):
            raise PaperFillError("WAITING_COMPLETED_MINUTE")
        pending = item["pending"]
        spot = self.fresh_spot(name, self.clock())
        contract = pending.get("contract")
        if contract is None:
            rows = self.instruments(self.clock())
            # Master refresh can be slow; do not select using a pre-request spot.
            spot = self.fresh_spot(name, self.clock())
            contract = resolve_option(rows, name, pending["side"], spot, self.clock(), self.config.lots)
            self.portfolio.select_entry_contract(name, contract, self.clock())
        self.requested_options[name] = contract["code"]
        self.option_ltp(contract["code"])
        return contract

    def entry_error(self, name: str, exc: Exception) -> None:
        reason = exc.reason if isinstance(exc, PaperFillError) else data_error(exc, "ENTRY")
        self.portfolio.block(name, reason, self.clock())

    def execute_all(self) -> None:
        """Batch depth only for owed exits and planned entries, never normal LTP marks."""
        self.portfolio.enforce_session(self.clock())
        for name in self.config.symbols:
            if self.portfolio.spot_limit(name) is not None and self.portfolio.state["symbols"][name].get("position"):
                try:
                    spot = self.fresh_spot(name, self.clock())
                except PaperFillError:
                    continue
                self.portfolio.check_spot_stop(name, spot, self.clock())
        exiting = [name for name in self.config.symbols if self.portfolio.state["symbols"][name].get("position")
                   and self.portfolio.state["symbols"][name].get("exit_reason")]
        exit_codes = {self.portfolio.state["symbols"][name]["position"]["code"] for name in exiting}
        self.execute_batch(exit_codes, exiting, exits_only=True)
        codes = set()
        for name in self.config.symbols:
            item = self.portfolio.state["symbols"][name]
            if not item.get("position") and item.get("pending"):
                try:
                    contract = self.prepare_entry(name)
                    codes.add(contract["code"])
                except Exception as exc:
                    self.entry_error(name, exc)
        # Failed exits already tried this cycle; do not duplicate REST requests.
        remaining = [name for name in self.config.symbols
                     if not (self.portfolio.state["symbols"][name].get("position")
                             and self.portfolio.state["symbols"][name].get("exit_reason"))]
        self.execute_batch(codes, remaining)

    def execute_batch(self, codes: set[str], names: list[str], *, exits_only: bool = False) -> None:
        """Share one snapshot among the eligible contracts in this execution phase."""
        try:
            if codes and self.config.quote_time_policy == "receipt_estimate":
                self.quote_batch = dict(codes=codes)
                try:
                    self.quote_batch["result"] = self.fetch_quotes(sorted(codes))
                except Exception as exc:
                    self.quote_batch["error"] = exc
            for name in names:
                if not self.stopped.is_set():
                    self.execute(name, exits_only=exits_only)
        finally:
            self.quote_batch = None  # Never reuse an earlier cycle's depth.

    def execute(self, name: str, *, exits_only: bool = False) -> None:
        portfolio = self.portfolio
        portfolio.enforce_session(self.clock())
        item = portfolio.state["symbols"][name]
        if item.get("position"):
            if not item.get("exit_reason"):
                tick, fresh = self.option_ltp(item["position"]["code"])
                portfolio.mark_indicative(name, tick, fresh, self.clock())
                return
            try:
                quote = self.option_quote(item["position"], "SELL")
                portfolio.enforce_session(self.clock())
                spot = None
                if portfolio.spot_limit(name) is not None:
                    try:
                        spot = self.fresh_spot(name, self.clock())
                    except PaperFillError:
                        pass  # Exit with eligible depth and lock entries if spot P&L cannot be verified.
                portfolio.mark_or_close(name, quote, self.clock(), spot=spot)
            except PaperFillError as exc:
                portfolio.block(name, exc.reason, self.clock())
                return  # Never reverse before the old option has exited.
            except Exception as exc:
                portfolio.block(name, data_error(exc, "OPTION_QUOTE"), self.clock())
                return
        if exits_only:
            return
        item = portfolio.state["symbols"][name]
        if item.get("position") or not item.get("pending"):
            return
        try:
            contract = self.prepare_entry(name)
            pending = portfolio.state["symbols"][name]["pending"]
            quote = self.option_quote(contract, "BUY")
            after = self.clock()
            # A new minute may have completed while REST was in flight. Read its
            # colour before filling; don't race a potentially opposite signal.
            if pd.Timestamp(item.get("last_input_bar", item["last_bar"])) < after.floor("min"):
                raise PaperFillError("WAITING_COMPLETED_MINUTE")
            spot = self.fresh_spot(name, after)
            portfolio.enforce_session(after)
            if portfolio.state["symbols"][name].get("pending"):
                if pd.Timestamp(quote["received_at"]) < pd.Timestamp(pending["planned_at"]):
                    raise PaperFillError("WAITING_POST_PLAN_OPTION_QUOTE")
                portfolio.open(name, contract, quote, after, spot=spot)
        except Exception as exc:
            self.entry_error(name, exc)


worker = SupertrendWorker(config=Config(
    lots=1, opening_entry=True,
    trade_run="both-1m-opening-flips",
))
