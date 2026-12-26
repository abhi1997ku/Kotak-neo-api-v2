"""Read-only archive for the removed forward paper strategy."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

LIVE_DB = Path(__file__).resolve().parents[2] / "screener" / "training_data" / "live_swing.sqlite3"
router = APIRouter(prefix="/index-swing/live", tags=["index-swing-archive"])


def archived_trades():
    if not LIVE_DB.exists():
        return []
    with closing(sqlite3.connect(LIVE_DB.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trades'").fetchone():
            return []
        return [json.loads(row[0]) for row in db.execute("SELECT payload FROM trades ORDER BY rowid")]


@router.post("/start")
async def start():
    raise HTTPException(410, "Paper strategy removed. Saved history remains available.")


@router.post("/stop")
@router.get("/status")
async def status():
    return {"state": "NO_STRATEGY", "strategy": None, "running": False,
            "fills_enabled": False, "orders_enabled": False, "mode": "archive",
            "trades": archived_trades()}


@router.get("/export")
def export():
    return Response("".join(json.dumps(row, allow_nan=False)+"\n" for row in archived_trades()),
                    media_type="application/x-ndjson",
                    headers={"Content-Disposition": 'attachment; filename="kotak-forward-paper.jsonl"'})
