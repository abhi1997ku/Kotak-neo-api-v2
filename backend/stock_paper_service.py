"""Read-only stock paper archive and standalone research data helpers."""
import math
from datetime import datetime, timedelta

import pandas as pd

from screener.data_fetcher import yf
from zoneinfo import ZoneInfo
IST = ZoneInfo("Asia/Kolkata")
from screener.swing_store import SwingStore



def completed_bars(frame, now):
    if frame is None or frame.empty:
        return []
    rows = {}
    for stamp, row in frame.iterrows():
        stamp = pd.Timestamp(stamp)
        if stamp.tzinfo is not None:
            stamp = stamp.tz_convert(IST)
        day = stamp.date()
        if day > now.date() or (day == now.date() and (now.hour, now.minute) < (16, 10)):
            continue
        values = {str(key).lower(): value for key, value in row.items()}
        try:
            bar = {k: float(values[k]) for k in ("open", "high", "low", "close", "volume")}
            bar["split"] = float(values.get("stock splits", 0) or 0)
            bar["dividend"] = float(values.get("dividends", 0) or 0)
            if not all(math.isfinite(v) for v in bar.values()):
                continue
            if min(bar[k] for k in ("open", "high", "low", "close")) <= 0 or bar["volume"] < 0:
                continue
            if not bar["low"] <= min(bar["open"], bar["close"]) <= max(bar["open"], bar["close"]) <= bar["high"]:
                continue
            bar["date"] = day.isoformat()
            rows[bar["date"]] = bar
        except (KeyError, ValueError, TypeError):
            continue
    return [rows[day] for day in sorted(rows)]


def download(symbols, now, history_days=730):
    if yf is None:
        raise ValueError("Install yfinance to load real daily prices. No demo prices are used.")
    frames = {}
    for offset in range(0, len(symbols), 50):
        batch = {s: s if s.startswith("^") else f"{s}.NS" for s in symbols[offset:offset + 50]}
        raw = yf.download(list(batch.values()), start=(now - timedelta(days=history_days)).date().isoformat(),
                          end=(now + timedelta(days=1)).date().isoformat(), interval="1d",
                          group_by="ticker", auto_adjust=False, actions=True,
                          progress=False, threads=8, timeout=25)
        for symbol, ticker in batch.items():
            try:
                if isinstance(raw.columns, pd.MultiIndex):
                    frame = raw[ticker] if ticker in raw.columns.get_level_values(0) else raw.xs(ticker, axis=1, level=1)
                else:
                    frame = raw
                frames[symbol] = completed_bars(frame, now)
            except (KeyError, AttributeError):
                frames[symbol] = []
    return frames


class StockPaperService:
    """Archived account access; no scanner, thread or scheduler exists."""

    def __init__(self):
        self.store = SwingStore()

    def status(self):
        return dict(self.store.summary(self.store.read()), running=False,
                    strategy=None, error=None, last_attempt=None)


service = StockPaperService()
