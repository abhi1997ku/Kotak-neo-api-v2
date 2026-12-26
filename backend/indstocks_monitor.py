"""Shared candle normalization and read-only futures metadata helpers."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pandas as pd

from backend.indstocks_data import client




ROOT = Path(__file__).resolve().parent / "data"


def completed_bars(candles: list[dict], now: pd.Timestamp) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Exclude partial minutes and require five actual minutes per context bar."""
    bars = pd.DataFrame(candles)
    if bars.empty:
        raise ValueError("No historical candles available")
    # The provider sometimes repeats an entire page. Identical OHLCV rows
    # are harmless; conflicting prices at one timestamp must remain blocked.
    bars = bars.drop_duplicates(subset=['ts', 'o', 'h', 'l', 'c', 'v'])
    bars.index = pd.to_datetime(bars.pop("ts"), unit="s", utc=True).dt.tz_convert("Asia/Kolkata")
    bars = bars.rename(columns=dict(o="Open", h="High", l="Low", c="Close", v="Volume"))
    bars = bars.sort_index()
    if not bars.index.is_unique:
        raise ValueError("Duplicate candle timestamps")
    bars = bars[bars.index + pd.Timedelta(minutes=1) <= now].between_time("09:15", "15:29")
    five = bars.resample("5min").agg(dict(Open="first", High="max", Low="min", Close="last", Volume="sum"))
    count = bars.Close.resample("5min").count()
    five = five[(count == 5) & (five.index + pd.Timedelta(minutes=5) <= now)]
    return bars, five


def resolve_future(now: pd.Timestamp) -> dict:
    """Use downloaded master, refusing expired contracts or stale metadata."""
    path = ROOT / "indstocks_fno.json"
    modified = pd.Timestamp(path.stat().st_mtime, unit="s", tz="UTC").tz_convert("Asia/Kolkata")
    if modified.date() != now.date():
        raise ValueError("Refresh INDstocks instruments master for this trading day")
    rows = json.loads(path.read_text())
    candidates = [r for r in rows if r.get("INSTRUMENT_NAME") == "FUTIDX"
                  and r.get("EXCH") == "NSE" and r.get("TRADING_SYMBOL", "").startswith("BANKNIFTY")
                  and pd.to_datetime(r["EXPIRY_DATE"]).date() >= now.date()]
    if not candidates:
        raise ValueError("No unexpired BANKNIFTY future")
    return min(candidates, key=lambda r: pd.to_datetime(r["EXPIRY_DATE"]))


def refresh_master(now: pd.Timestamp, *, path: Path = ROOT / "indstocks_fno.json") -> None:
    """Refresh the read-only F&O CSV once per local day, with atomic persistence."""
    import csv
    import io
    import requests
    from backend.indstocks_data import INDstocksError
    if path.exists() and pd.Timestamp(path.stat().st_mtime, unit="s", tz="UTC").tz_convert("Asia/Kolkata").date() == now.date():
        return
    try:
        response = requests.get("https://api.indstocks.com/market/instruments", params={"source": "fno"},
                                headers={"Authorization": client.token()}, timeout=(5, 20), allow_redirects=False)
        if response.status_code != 200:
            raise INDstocksError(f"Instrument master HTTP {response.status_code}")
        rows = list(csv.DictReader(io.StringIO(response.text.lstrip('\ufeff'))))
        if not rows or not {"SECURITY_ID", "TRADING_SYMBOL", "EXPIRY_DATE", "INSTRUMENT_NAME", "EXCH"} <= rows[0].keys():
            raise INDstocksError("Invalid instrument master CSV")
    except requests.RequestException:
        raise INDstocksError("Instrument master network failure") from None
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(rows))
    temporary.replace(path)

