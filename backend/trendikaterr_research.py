"""Local research records. None of these observations drive trade decisions."""
from contextlib import closing
from datetime import datetime, time
import logging
import sqlite3
from time import monotonic

from backend.market_freshness import MAX_QUOTE_AGE_SECONDS
from backend.supertrend_options import IST, PaperFillError, paper_fill

LOG = logging.getLogger(__name__)
SAMPLE_SECONDS = 5


class ResearchLedger:
    def __init__(self, path, *, create=True):
        self.path = path
        if create:
            with self.connect() as db:
                db.executescript("""
                    PRAGMA journal_mode=WAL;
                    CREATE TABLE IF NOT EXISTS candles (
                        symbol TEXT, candle_at TEXT, first_verified_at TEXT,
                        open REAL, high REAL, low REAL, close REAL, signal TEXT,
                        PRIMARY KEY(symbol, candle_at)
                    );
                    CREATE TABLE IF NOT EXISTS option_marks (
                        position_id TEXT, observed_at TEXT, symbol TEXT, contract TEXT,
                        quantity INTEGER, entry_price REAL, exit_bid REAL,
                        depth_time_verified INTEGER, gap_reason TEXT,
                        PRIMARY KEY(position_id, observed_at)
                    );
                    CREATE INDEX IF NOT EXISTS option_marks_extreme
                        ON option_marks(position_id, exit_bid, observed_at);
                """)

    def connect(self):
        return closing(sqlite3.connect(self.path, timeout=0.25))

    def candles(self, frame):
        with self.connect() as db, db:
            db.executemany("INSERT OR IGNORE INTO candles VALUES (?,?,?,?,?,?,?,?)",
                           [(frame.index, at.isoformat(), frame.observed_at.isoformat(), *bar)
                            for at, bar in frame.candles])

    def sample(self, provider, journal, config, stop):
        while not stop.wait(SAMPLE_SECONDS):
            try:
                now = datetime.now(IST)
                if now.weekday() >= 5 or not time(9, 15) <= now.time() < time(15, 30):
                    continue
                symbols = journal.load(config)["symbols"]
                positions = [(index, item["position"]) for index, item in symbols.items()
                             if item["position"]]
                if positions:
                    self.sample_positions(provider, positions)
            except (sqlite3.Error, OSError, ValueError, RuntimeError):
                LOG.exception("TRENDIKATERR research sampling failed")

    def sample_positions(self, provider, positions):
        codes = list(dict.fromkeys(pos["contract"]["code"] for _, pos in positions))
        started = monotonic()
        try:
            quote = provider.quotes(codes)
            duration = (quote.get("request_timing") or {}).get("http_seconds", monotonic() - started)
            failure = None
        except (ValueError, RuntimeError, OSError) as exc:
            failure = type(exc).__name__
        now = datetime.now(IST)
        rows = []
        for index, pos in positions:
            contract = pos["contract"]
            price, verified, reason = None, None, failure
            at = now.isoformat()
            if failure is None:
                try:
                    mark = paper_fill(contract["code"], quote, "SELL", contract["quantity"],
                                      now, duration, MAX_QUOTE_AGE_SECONDS, MAX_QUOTE_AGE_SECONDS,
                                      require_market_timestamp=False)
                    price, verified = mark["price"], mark["market_time_verified"]
                    at = datetime.fromisoformat(mark["received_at"]).astimezone(IST).isoformat()
                except PaperFillError as exc:
                    reason = exc.reason
            rows.append((pos["id"], at, index, contract["symbol"], contract["quantity"],
                         pos["entry_fill"]["price"], price, verified, reason))
        with self.connect() as db, db:
            db.executemany("INSERT OR IGNORE INTO option_marks VALUES (?,?,?,?,?,?,?,?,?)", rows)

    def add_excursions(self, positions):
        with self.connect() as db:
            for position in positions:
                start, end = position["entered_at"], position.get("exited_at", "9999")
                key = (position["id"], start, end)
                where = "position_id=? AND observed_at>=? AND observed_at<=?"
                count, valid = db.execute(
                    f"SELECT COUNT(*), COUNT(exit_bid) FROM option_marks WHERE {where}", key
                ).fetchone()
                if not count:
                    continue
                entry = position["entry_fill"]["price"]
                quantity = position["entry_fill"]["quantity"]
                candidates = [(entry, start)]
                if "exit_fill" in position:
                    candidates.append((position["exit_fill"]["price"], end))
                for order in ("DESC", "ASC"):
                    row = db.execute(f"""SELECT exit_bid, observed_at FROM option_marks
                        WHERE {where} AND exit_bid IS NOT NULL
                        ORDER BY exit_bid {order}, observed_at LIMIT 1""", key).fetchone()
                    if row:
                        candidates.append(row)
                peak = max(candidates, key=lambda x: x[0])
                trough = min(candidates, key=lambda x: x[0])
                position["excursion"] = dict(
                    marks=valid, gaps=count-valid,
                    peak_points=round(peak[0]-entry, 4), peak_pnl=round((peak[0]-entry)*quantity, 2),
                    peak_at=peak[1], trough_points=round(trough[0]-entry, 4),
                    trough_pnl=round((trough[0]-entry)*quantity, 2), trough_at=trough[1],
                    giveback_points=round(peak[0]-position["exit_fill"]["price"], 4)
                    if "exit_fill" in position else None,
                )
