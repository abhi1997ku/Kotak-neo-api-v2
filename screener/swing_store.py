"""Read-only access to saved stock swing paper history; no strategy execution."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent / "training_data"
IST = ZoneInfo("Asia/Kolkata")


class SwingStore:
    """Expose the existing journal without migrations, scans or account writes."""

    def __init__(self, path=None):
        current, legacy = ROOT / "stock_swing_v3.sqlite3", ROOT / "stock_paper_v1.sqlite3"
        self.path = Path(path) if path is not None else current if current.exists() else legacy

    def _query(self, table, query, parameters=()):
        if not self.path.exists():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                return []
            return db.execute(query, parameters).fetchall()

    def read(self):
        rows = self._query("account", "SELECT payload FROM account WHERE id=1")
        if rows:
            return json.loads(rows[0][0])
        return dict(cash=100_000.0, orders=[], trades=[], events=[], equity_history=[],
                    last_session=None, last_scan=None, latest_scan=None, enabled=False, warnings=[])

    def history(self, scan_id=None):
        if scan_id is not None:
            rows = self._query("scans", "SELECT payload FROM scans WHERE id=?", (scan_id,))
            if not rows:
                raise ValueError("Scan not found")
            return json.loads(rows[0][0])
        rows = self._query("scans", "SELECT id,created_at FROM scans ORDER BY id DESC")
        return [dict(id=row[0], created_at=row[1]) for row in rows]

    @staticmethod
    def summary(account, now=None):
        """Display last recorded marks; open records are archived, not managed."""
        now = now or datetime.now(IST)
        opened = [trade for trade in account["trades"] if trade["status"] == "OPEN"]
        value = account["cash"] + sum(trade["quantity"] * trade["mark"] for trade in opened)
        month = now.strftime("%Y-%m")
        prior = [point for point in account["equity_history"] if point["date"][:7] < month]
        baseline = prior[-1]["equity"] if prior else 100_000.0
        return dict(account, enabled=False, mode="archive", state="STRATEGY_REMOVED",
                    entries_enabled=False, fills_enabled=False, orders_enabled=False,
                    initial_capital=100_000.0, equity=value,
                    realized_pnl=sum(trade.get("net_pnl") or 0 for trade in account["trades"] if trade["status"] != "OPEN"),
                    unrealized_pnl=sum(trade["quantity"] * trade["mark"] + trade.get("dividends", 0) - trade["cost"] for trade in opened),
                    month=month, month_start_equity=baseline, month_pnl=value-baseline,
                    month_return_pct=(value/baseline-1)*100 if baseline else 0,
                    monthly_target=None, policy=dict(id="STRATEGY_REMOVED", name="Archived paper history",
                    entries_enabled=False, message="Strategy removed. Prices and open-position records are historical; no positions are managed."))


def research_summary():
    """Return previously saved research without evaluating any strategy."""
    path = Path(__file__).resolve().parent / "index_research_cache" / "swing_expectancy" / "results.json"
    if not path.exists():
        return {"status": "NOT_RUN", "strategies": {}}
    report = json.loads(path.read_text(encoding="utf-8"))
    return dict(status="COMPLETED", protocol=report["protocol"], universe_source=report["universe_source"],
                strategies={key: {field: value[field] for field in ("config", "out_of_sample", "recommendation", "walk_forward", "cost_stress")} for key, value in report["strategies"].items()})
