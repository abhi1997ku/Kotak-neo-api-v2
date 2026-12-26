"""Durable, broker-free portfolio for confirmed Supertrend colour changes."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from contextlib import closing
import json
import hashlib
from math import isfinite
from pathlib import Path
import sqlite3
from typing import Callable
from uuid import uuid4

import pandas as pd
from backend.market_freshness import MAX_QUOTE_AGE_SECONDS

ROOT = Path(__file__).resolve().parent / "data" / "supertrend_paper"
VERSION = "SUPERTREND_COLOUR_V1"
INDEX_CODES = {"NIFTY": "NIDX_40000001", "BANKNIFTY": "NIDX_40000003"}


@dataclass(frozen=True)
class Config:
    symbols: tuple[str, ...] = ("NIFTY", "BANKNIFTY")
    timeframe_minutes: int = 1
    atr_length: int = 10
    multiplier: float = 3.2
    lots: int = 3
    strike: str = "ATM"
    entry_start: str = "09:16"
    entry_end: str = "15:15"
    square_off: str = "15:15"
    exit_mode: str = "colour_flip"
    quote_max_age_seconds: float = MAX_QUOTE_AGE_SECONDS
    max_signal_age_seconds: float = 75
    history_retry_seconds: float = 5
    poll_seconds: float = 2
    signal_source: str = "stream_primary_rest_repair"
    # Current INDstocks REST depth has no market timestamp. Paper estimates
    # retain that limitation; strict provider_event_required remains available.
    quote_time_policy: str = "receipt_estimate"
    stream_close_grace_seconds: float = 3
    entry_order_type: str = "MARKET"
    exit_order_type: str = "MARKET"
    entry_symbols: tuple[str, ...] = ("NIFTY", "BANKNIFTY")
    chop_efficiency_min: float | None = None
    nifty_daily_spot_loss: float | None = None
    banknifty_timeframe_minutes: int = 1
    banknifty_daily_spot_loss: float | None = None
    banknifty_opening_entry: bool = False
    opening_entry: bool = False
    trade_run: str | None = None

    def signal_minutes(self, index: str) -> int:
        return self.banknifty_timeframe_minutes if index == "BANKNIFTY" else self.timeframe_minutes


def initial_state(config: Config) -> dict:
    return dict(strategy=VERSION, config=asdict(config), running=False, status="NOT_STARTED",
                orders_enabled=False, updated_at=None, events=[], trades=[],
                symbols={name: dict(status="WARMING_UP", last_bar=None, position=None,
                                    pending=None, exit_reason=None) for name in config.symbols})


def event(state: dict, now: pd.Timestamp, index: str, reason: str, detail: str = "") -> None:
    state["events"].append(dict(id=uuid4().hex, at=now.isoformat(), index=index,
                                reason=reason, detail=detail))
    state["events"] = state["events"][-200:]


def cancel_pending(state: dict, index: str, now: pd.Timestamp, reason: str) -> None:
    """Record why an unfilled paper entry stopped being eligible."""
    item = state["symbols"][index]
    if item.get("pending"):
        event(state, now, index, "PAPER_ENTRY_CANCELLED", json.dumps(dict(reason=reason, pending=item["pending"])))
        item["pending"] = None


def record_excursion(position: dict, price: float, at: str) -> None:
    """Track observed premium extremes relative to the entry fill."""
    if not isfinite(price) or price <= 0:
        return
    excursion = position.setdefault("excursion", {
        "peak_points": 0.0, "peak_pnl": 0.0, "peak_at": position["entered_at"],
        "trough_points": 0.0, "trough_pnl": 0.0, "trough_at": position["entered_at"],
    })
    points = round(price - position["premium"], 4)
    for key, extreme in (("peak", max), ("trough", min)):
        points_key = f"{key}_points"
        if extreme(points, excursion[points_key]) != excursion[points_key]:
            excursion.update({
                points_key: points,
                f"{key}_pnl": round(points * position["quantity"], 2),
                f"{key}_at": at,
            })


class Journal:
    """Commit the checkpoint, events and immutable completed trades atomically."""

    def __init__(self, path: Path = ROOT / "paper.sqlite"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS runtime (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS trades (id TEXT PRIMARY KEY, exited_at TEXT, pnl REAL, payload TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, at TEXT, payload TEXT NOT NULL)")

    def load(self, config: Config) -> dict:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT payload FROM runtime WHERE id=1").fetchone()
        return json.loads(row[0]) if row else initial_state(config)

    def save(self, state: dict) -> None:
        encoded = json.dumps(state, allow_nan=False)
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            for trade in state["trades"]:
                db.execute("INSERT OR IGNORE INTO trades VALUES (?,?,?,?)", (
                    trade["id"], trade["exited_at"], trade["gross_pnl"], json.dumps(trade, allow_nan=False)))
            for item in state["events"]:
                db.execute("INSERT OR IGNORE INTO events VALUES (?,?,?)", (
                    item["id"], item["at"], json.dumps(item, allow_nan=False)))
            db.execute("INSERT OR REPLACE INTO runtime VALUES (1,?)", (encoded,))


def dashboard(path: Path = ROOT / "paper.sqlite", config: Config = Config(), *, archive: bool = False) -> dict:
    """Read saved state without starting a worker, contacting a provider or trading."""
    state = initial_state(config)
    summary = dict(closed=0, wins=0, losses=0, gross_pnl=0)
    if Path(path).exists():
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            row = db.execute("SELECT payload FROM runtime WHERE id=1").fetchone()
            if row:
                state = json.loads(row[0])
            run = state.get("config", {}).get("trade_run")
            where, params = "", ()
            if run:
                where = (" WHERE COALESCE(json_extract(payload, '$.trade_run'), '') <> ?" if archive
                         else " WHERE json_extract(payload, '$.trade_run') = ?")
                params = (run,)
            state["trades"] = [json.loads(r[0]) for r in db.execute(
                "SELECT payload FROM trades" + where + " ORDER BY exited_at DESC", params)]
            count, wins, losses, pnl = db.execute(
                "SELECT COUNT(*),SUM(pnl>0),SUM(pnl<0),SUM(pnl) FROM trades" + where, params).fetchone()
            summary = dict(closed=count, wins=wins or 0, losses=losses or 0, gross_pnl=round(pnl or 0, 2))
    state["summary"] = summary
    state["server_at"] = pd.Timestamp.now(tz="UTC").isoformat()
    state["orders_enabled"] = False
    if state["running"] and (not state.get("updated_at") or
            (pd.Timestamp.now(tz="UTC") - pd.Timestamp(state["updated_at"])).total_seconds() > 90):
        state.update(running=False, status="WORKER_HEARTBEAT_STALE")
    for trade in state["trades"] + [s["position"] for s in state["symbols"].values() if s.get("position")]:
        trade.pop("entry_quote", None)
        trade.pop("exit_quote", None)
    return state


class Portfolio:
    """One independent long-option position per index; never short options."""

    def __init__(self, journal: Journal, config: Config = Config()):
        self.journal, self.config = journal, config
        self.state = journal.load(config)
        previous_order_type = self.state.get("config", {}).get("entry_order_type")
        # Runtime checkpoints can predate new data-verification configuration.
        self.state["config"] = asdict(config)
        self.armed: set[str] = set()
        if previous_order_type and previous_order_type != config.entry_order_type:
            now = pd.Timestamp.now(tz="Asia/Kolkata")
            def changed_order_type(state):
                for name in state["symbols"]:
                    cancel_pending(state, name, now, "ENTRY_ORDER_TYPE_CHANGED")
            self.apply(changed_order_type, now)

    def apply(self, change: Callable[[dict], None], now: pd.Timestamp) -> None:
        candidate = deepcopy(self.state)
        change(candidate)
        candidate.update(updated_at=now.isoformat(), orders_enabled=False)
        self.journal.save(candidate)
        self.state = candidate

    def heartbeat(self, now: pd.Timestamp, status: str, running: bool = True) -> None:
        self.apply(lambda state: state.update(status=status, running=running), now)

    def block(self, index: str, reason: str, now: pd.Timestamp, *, cancel_entry: bool = False,
              data_issue: bool = False) -> None:
        def change(state):
            item = state["symbols"][index]
            key = "data_error" if data_issue else "error"
            if item.get(key) != reason:
                event(state, now, index, reason)
            item[key] = reason
            item["status"] = item.get("data_error") or reason
            if data_issue and item.get("position") and reason != "WAITING_COMPLETED_MINUTE":
                item["position"].setdefault("management_gap_since", now.isoformat())
            if cancel_entry:
                cancel_pending(state, index, now, reason)
            elif item.get("pending"):
                item["pending"]["reason"] = reason
        self.apply(change, now)

    def record_revisions(self, index: str, revisions: list[dict], now: pd.Timestamp) -> None:
        """Retain corrections separately from already-recorded decisions and fills."""
        def change(state):
            existing = {item["id"] for item in state["events"]}
            for revision in revisions:
                encoded = json.dumps(dict(index=index, **revision), sort_keys=True, allow_nan=False)
                identity = hashlib.sha256(encoded.encode()).hexdigest()
                if identity not in existing:
                    state["events"].append(dict(id=identity, at=now.isoformat(), index=index,
                                                reason="CANDLE_REVISION_RECONCILED", revision=revision,
                                                detail=revision["timestamp"]))
            state["events"] = state["events"][-200:]
        self.apply(change, now)

    def record_feed_issue(self, index: str, health: dict, issues: list[str], now: pd.Timestamp) -> None:
        """Persist sanitized timing/transport evidence alongside a continuity break."""
        detail = json.dumps(dict(health=health, candle_issues=issues), allow_nan=False)
        self.apply(lambda state: event(state, now, index, "FEED_HEALTH_INCIDENT", detail), now)

    def entry_block(self, index, item, now):
        if index not in self.config.entry_symbols:
            return "PAPER_ENTRIES_PAUSED"
        risk = item.get("spot_risk", {})
        if risk.get("date") == now.date().isoformat() and risk.get("locked"):
            return "DAILY_SPOT_LOSS_LOCKED"
        return None

    def spot_limit(self, index):
        return (self.config.nifty_daily_spot_loss if index == "NIFTY"
                else self.config.banknifty_daily_spot_loss)

    def check_spot_stop(self, index, spot, now):
        limit = self.spot_limit(index)
        item = self.state["symbols"][index]
        position = item.get("position")
        if limit is None or not position or item.get("exit_reason") == "DAILY_SPOT_LOSS_STOP":
            return
        risk = item.get("spot_risk", {})
        realized = risk.get("realized", 0) if risk.get("date") == now.date().isoformat() else 0
        entry = position.get("entry_spot")
        if entry is None or realized + (spot - entry) * (1 if position["side"] == "CE" else -1) > -limit:
            return

        def change(state):
            item = state["symbols"][index]
            item.update(spot_risk=dict(date=now.date().isoformat(), realized=realized, locked=True),
                        exit_reason="DAILY_SPOT_LOSS_STOP", status="DAILY_SPOT_LOSS_STOP")
            cancel_pending(state, index, now, "DAILY_SPOT_LOSS_STOP")
            event(state, now, index, "DAILY_SPOT_LOSS_STOP")
        self.apply(change, now)

    def observe(self, index: str, bars: pd.DataFrame, now: pd.Timestamp,
                *, history_revised: bool = False, input_close: pd.Timestamp | None = None) -> None:
        """Consume complete bars once; missed flips may exit but never backfill entries."""
        cfg = self.config
        if bars.empty or pd.isna(bars.iloc[-1]["direction"]):
            self.block(index, "WARMING_UP", now, data_issue=True)
            return
        previous = self.state["symbols"][index].get("last_bar")
        unseen = bars[bars.closed_at > pd.Timestamp(previous)] if previous else bars.iloc[-1:]
        baseline_changed = False
        if previous:
            consumed = bars[bars.closed_at == pd.Timestamp(previous)]
            # Compare the actual persisted baseline even after a crash between
            # cache replacement and observation, when the revision list is empty.
            baseline_changed = not consumed.empty and consumed.iloc[-1].color != self.state["symbols"][index].get("colour")
        recovering = index not in self.armed or len(unseen) > 1 or baseline_changed
        latest = bars.iloc[-1]
        latest_at = pd.Timestamp(latest.closed_at)
        age = (now - latest_at).total_seconds()
        stale = not 0 <= age <= cfg.max_signal_age_seconds
        if cfg.signal_minutes(index) > 1 and unseen.empty:
            stale = latest_at != now.floor(f"{cfg.signal_minutes(index)}min")
        regular = now.weekday() < 5 and "09:16" <= now.strftime("%H:%M") < "15:30"
        side = "CE" if latest.direction == -1 else "PE"

        def change(state):
            item = state["symbols"][index]
            item.update(line=float(latest.line), colour=latest.color, last_bar=latest_at.isoformat(),
                        last_input_bar=(latest_at if input_close is None else input_close).isoformat(),
                        status="WAITING_COLOUR_CHANGE", data_error=None)
            detected = bars[bars.signal.notna()]
            if not detected.empty:
                last_change = detected.iloc[-1]
                item["latest_line_change"] = dict(side="CE" if last_change.direction == -1 else "PE",
                                                   timestamp=pd.Timestamp(last_change.closed_at).isoformat())
            position = item.get("position")
            if not position and not item.get("pending"):
                item["error"] = None
            flips = unseen[unseen.signal.notna()]
            first_close = now.normalize() + pd.Timedelta(hours=9, minutes=15 + cfg.signal_minutes(index))
            fresh_open = (cfg.opening_entry and regular and not stale and position is None
                          and latest_at == first_close and now.floor("min") == first_close
                          and not unseen.empty and not baseline_changed)
            if (recovering and not fresh_open) or stale:
                cancel_pending(state, index, now, "DATA_RECOVERY" if recovering else "STALE_CANDLES")
                if not position:
                    item["error"] = None
                if position and (len(unseen) > 1 or baseline_changed):
                    item["position"].setdefault("management_gap_since", previous or now.isoformat())
                if position and item.get("exit_reason") != "DAILY_SPOT_LOSS_STOP" and (position["side"] != side or any(
                        ("CE" if row.direction == -1 else "PE") != position["side"]
                        for row in flips.itertuples())):
                    item["exit_reason"] = "RECOVERED_OPPOSITE_COLOUR"
                item["status"] = "STALE_CANDLES" if stale and regular else "WAITING_NEW_COLOUR_CHANGE"
                item["data_error"] = "STALE_CANDLES" if stale and regular else None
                if baseline_changed:
                    event(state, now, index, "REVISED_COLOUR_NO_RETROACTIVE_ENTRY")
                if index not in self.armed:
                    event(state, now, index, "BASELINED_NO_HISTORICAL_ENTRY")
                elif len(unseen) > 1:
                    event(state, now, index, "MISSED_BARS_NO_RETROACTIVE_ENTRY")
                return
            if unseen.empty:
                return
            opening_entry = (fresh_open and latest.signal is None) or (
                             index == "BANKNIFTY" and cfg.banknifty_opening_entry and position is None
                             and latest.signal is None and regular and latest_at == first_close)
            if latest.signal is None and not opening_entry:
                return
            stamp = latest_at.isoformat()
            item["last_signal"] = dict(side=side, timestamp=stamp)
            if opening_entry:
                item["last_signal"]["kind"] = "OPENING_TREND"
                event(state, now, index, "OPENING_TREND_SIGNAL", f"{side} {stamp}")
            else:
                event(state, now, index, "GREEN_FLIP" if side == "CE" else "RED_FLIP", stamp)
            if item.get("pending") and item["pending"]["side"] != side:
                cancel_pending(state, index, now, "OPPOSITE_COLOUR")
            if position and position["side"] != side and item.get("exit_reason") != "DAILY_SPOT_LOSS_STOP":
                item["exit_reason"] = "OPPOSITE_COLOUR"
            current_time = now.strftime("%H:%M")
            reason = self.entry_block(index, item, now)
            if not reason and index == "NIFTY" and cfg.chop_efficiency_min is not None:
                if latest.get("entry_bias") != latest.direction:
                    reason = "WAITING_5_MINUTE_AGREEMENT"
                elif not latest.get("entry_efficiency", float("nan")) >= cfg.chop_efficiency_min:
                    reason = "WAITING_CHOP_FILTER"
            if reason:
                cancel_pending(state, index, now, reason)
                item["status"] = reason
                return
            if cfg.entry_start <= current_time < cfg.entry_end and latest_at.date() == now.date():
                if not position or position["side"] != side or item.get("exit_reason"):
                    item["pending"] = dict(side=side, timestamp=stamp, reason="WAITING_OPTION_QUOTE")
                    if opening_entry:
                        item["pending"]["signal_kind"] = "OPENING_TREND"
            else:
                cancel_pending(state, index, now, "OUTSIDE_ENTRY_SESSION")
                event(state, now, index, "OUTSIDE_ENTRY_SESSION", stamp)
        self.apply(change, now)
        self.armed.add(index)

    def enforce_session(self, now: pd.Timestamp) -> None:
        def change(state):
            for name, item in state["symbols"].items():
                pending = item.get("pending")
                reason = self.entry_block(name, item, now)
                if reason:
                    cancel_pending(state, name, now, reason)
                    if not item.get("position"):
                        item["status"] = reason
                elif (pending and self.config.chop_efficiency_min is not None
                      and now >= pd.Timestamp(pending["timestamp"]) + pd.Timedelta(minutes=1)):
                    cancel_pending(state, name, now, "FILTERED_SIGNAL_EXPIRED")
                if (not self.config.entry_start <= now.strftime("%H:%M") < self.config.entry_end
                        or pending and pd.Timestamp(pending["timestamp"]).date() != now.date()):
                    cancel_pending(state, name, now, "OUTSIDE_ENTRY_SESSION")
                if item.get("position") and (pd.Timestamp(item["position"]["entered_at"]).tz_convert("Asia/Kolkata").date() < now.date()
                        or now.strftime("%H:%M") >= self.config.square_off):
                    item.update(exit_reason="SESSION_SQUARE_OFF", pending=None)
                    item["status"] = "WAITING_SQUARE_OFF_QUOTE"
        self.apply(change, now)

    def select_entry_contract(self, index: str, contract: dict, now: pd.Timestamp) -> None:
        """Pin the ATM contract for this signal; retrying never chases a new strike."""
        def change(state):
            pending = state["symbols"][index].get("pending")
            if not pending or pending["side"] != contract["option_type"] or contract["index"] != index:
                raise ValueError("Contract has no matching pending signal")
            if pending.get("contract"):
                if pending["contract"] != contract:
                    raise ValueError("Pending contract is immutable")
                return
            pending.update(contract=deepcopy(contract), planned_at=now.isoformat(),
                           order_type="MARKET", reason="WAITING_OPTION_QUOTE")
            state["symbols"][index].update(status="WAITING_OPTION_QUOTE", error=None)
            event(state, now, index, "PAPER_MARKET_ENTRY_PLANNED", json.dumps(pending))
        self.apply(change, now)

    def mark_indicative(self, index: str, tick: dict | None, fresh: bool, now: pd.Timestamp) -> None:
        """LTP is a display mark only; never closes a trade or asserts bid liquidity."""
        def change(state):
            item = state["symbols"][index]
            position = item.get("position")
            if not position:
                return
            valid = bool(fresh and tick and tick.get("code") == position["code"]
                         and tick.get("provider_time_verified")
                         and all(0 <= (now - pd.Timestamp(tick[key])).total_seconds() <= self.config.quote_max_age_seconds
                                 for key in ("received_at", "provider_at")))
            position["indicative_fresh"] = valid
            if valid:
                position.update(indicative_ltp=float(tick["price"]), indicative_at=tick["received_at"],
                                indicative_provider_at=tick["provider_at"],
                                indicative_gross_pnl=round((tick["price"]-position["premium"])*position["quantity"], 2))
                if pd.Timestamp(tick["provider_at"]) >= pd.Timestamp(position["entered_at"]):
                    record_excursion(position, tick["price"], tick["provider_at"])
            if not item.get("exit_reason"):
                item["status"] = item.get("data_error") or ("POSITION_OPEN" if valid else "WAITING_FRESH_OPTION_LTP")
        self.apply(change, now)

    def open(self, index: str, contract: dict, fill: dict, now: pd.Timestamp, *, spot=None) -> None:
        def change(state):
            item = state["symbols"][index]
            pending = item.get("pending")
            if self.entry_block(index, item, now) or (self.spot_limit(index) is not None and spot is None):
                raise ValueError("Entry requires eligibility and a verified spot reference")
            if item.get("position") or not pending or item.get("exit_reason"):
                raise ValueError("Entry has no current pending colour signal")
            if not self.config.entry_start <= now.strftime("%H:%M") < self.config.entry_end:
                raise ValueError("Outside entry session")
            if pending["side"] != contract["option_type"] or fill["code"] != contract["code"] or fill["side"] != "BUY":
                raise ValueError("Fill does not match pending option")
            if fill["quantity"] != contract["quantity"]:
                raise ValueError("Partial fills are unsupported")
            if (pending.get("contract") != contract or pending.get("order_type") != "MARKET"
                    or pending.get("limit_price") is not None or fill.get("order_type") != "MARKET"
                    or fill.get("limit_price") is not None
                    or pd.Timestamp(fill["received_at"]) < pd.Timestamp(pending["planned_at"])):
                raise ValueError("Entry requires a fresh full market fill for its saved contract")
            if item.get("data_error") or pd.Timestamp(item.get("last_input_bar", item["last_bar"])) < now.floor("min"):
                raise ValueError("Entry requires current signal candles")
            item["position"] = dict(contract, id=f"{index}:{pending['timestamp']}", side=pending["side"],
                                    trade_run=self.config.trade_run,
                                    premium=fill["price"], entered_at=now.isoformat(), signal_at=pending["timestamp"],
                                    entry_quote=fill, result="OPEN_ESTIMATE", entry_market_data_at=fill.get("market_data_at"),
                                    entry_execution_source=fill.get("execution_source"),
                                    entry_order_type="MARKET", entry_plan=deepcopy(pending),
                                    entry_time_basis=("PROVIDER_EVENT" if fill.get("provider_time_verified") else
                                                      "RECEIPT_ONLY" if fill.get("execution_source") == "RECEIVED_OPTION_DEPTH_ESTIMATE" else "UNVERIFIED"))
            record_excursion(item["position"], fill["price"], now.isoformat())
            item.update(pending=None, status="POSITION_OPEN", error=None)
            if self.spot_limit(index) is not None:
                item["position"]["entry_spot"] = spot
            event(state, now, index, "PAPER_BUY", contract["symbol"])
        self.apply(change, now)

    def mark_or_close(self, index: str, fill: dict, now: pd.Timestamp, *, spot=None) -> None:
        def change(state):
            item = state["symbols"][index]
            position = item.get("position")
            if not position or fill["side"] != "SELL" or fill["code"] != position["code"] or fill["quantity"] != position["quantity"]:
                raise ValueError("Exit quote does not match position")
            pnl = (fill["price"] - position["premium"]) * position["quantity"]
            position.update(mark=fill["price"], mark_at=fill["received_at"], gross_pnl=round(pnl, 2),
                            mark_market_data_at=fill.get("market_data_at"),
                            mark_provider_time_verified=fill.get("provider_time_verified", False),
                            mark_exchange_time_verified=fill.get("exchange_time_verified", False),
                            mark_execution_source=fill.get("execution_source"),
                            mark_time_basis=("PROVIDER_EVENT" if fill.get("provider_time_verified") else
                                             "RECEIPT_ONLY" if fill.get("execution_source") == "RECEIVED_OPTION_DEPTH_ESTIMATE" else "UNVERIFIED"))
            if item.get("exit_reason"):
                limit = self.spot_limit(index)
                if limit is not None:
                    date = now.date().isoformat()
                    risk = item.get("spot_risk", {})
                    realized = risk.get("realized", 0) if risk.get("date") == date else 0
                    locked = risk.get("date") == date and risk.get("locked")
                    entry = position.get("entry_spot")
                    if entry is not None and spot is not None:
                        points = (spot - entry) * (1 if position["side"] == "CE" else -1)
                        realized += points
                        position.update(exit_spot=spot, spot_points=points)
                    else:
                        locked = True
                    item["spot_risk"] = dict(date=date, realized=realized, locked=locked or realized <= -limit)
                    if item["spot_risk"]["locked"]:
                        cancel_pending(state, index, now, "DAILY_SPOT_LOSS_LOCKED")
                position.update(exited_at=now.isoformat(), exit_premium=fill["price"], exit_quote=fill,
                                exit_reason=item["exit_reason"], result="CLOSED_ESTIMATE")
                record_excursion(position, fill["price"], now.isoformat())
                if "excursion" in position:
                    position["excursion"]["giveback_points"] = round(
                        position["excursion"]["peak_points"] - (fill["price"] - position["premium"]), 4)
                state["trades"] = (state["trades"] + [position])[-10:]
                item.update(position=None, exit_reason=None, error=None, status=item.get("data_error") or "POSITION_CLOSED")
                event(state, now, index, "PAPER_SELL", position["exit_reason"])
            else:
                item.update(status=item.get("data_error") or "POSITION_OPEN", error=None)
        self.apply(change, now)
