"""Read-only archive for the retired intraday stock paper strategy."""
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent / "data" / "intraday_stocks"


def dashboard(root=ROOT):
    """Read recorded results without creating a database or evaluating setups."""
    root = Path(root)
    history, signals = [], []
    journal = root / "journal.sqlite"
    if journal.exists():
        with sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "snapshots" in tables:
                history = [json.loads(row[0]) for row in db.execute("SELECT payload FROM snapshots ORDER BY day DESC, slot DESC LIMIT 60")]
            if "signals" in tables:
                signals = [json.loads(row[0]) for row in db.execute("SELECT payload FROM signals ORDER BY timestamp DESC LIMIT 100")]
    reconstruction_path = root / "today_reconstruction_v2.json"
    reconstruction = json.loads(reconstruction_path.read_text()) if reconstruction_path.exists() else None
    account_path, worker_path = root / "paper_account.json", root / "worker_status.json"
    account = json.loads(account_path.read_text()) if account_path.exists() else None
    archived_worker = json.loads(worker_path.read_text()) if worker_path.exists() else None
    return dict(mode="archive", orders_enabled=False, fills_enabled=False, entries_enabled=False,
                state="STRATEGY_REMOVED", message="Strategy removed. Saved records are read-only; no paper trades are managed or opened.",
                snapshots=history, signals=signals, reconstruction=reconstruction, account=account,
                worker=dict(state="STRATEGY_REMOVED"), archived_worker=archived_worker)
