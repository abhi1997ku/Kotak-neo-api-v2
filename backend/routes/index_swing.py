"""Read-only index swing archive; paper strategy removed."""
import json
from pathlib import Path
from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from screener.trade_journal import export_records

router = APIRouter(prefix="/index-swing", tags=["index-swing-archive"])
_research_report = Path(__file__).resolve().parents[2] / "screener" / "index_research_cache" / "latest_search.json"


@router.get("/history/export")
def history_export(closed_only: bool = False):
    records = export_records(closed_only=closed_only)
    body = "".join(json.dumps(row, allow_nan=False)+"\n" for row in records)
    return Response(body, media_type="application/x-ndjson",
                    headers={"Content-Disposition": 'attachment; filename="swing-trades.jsonl"'})


@router.get("/experiments")
def experiments():
    """Read completed offline experiments; this endpoint never trains or trades."""
    if not _research_report.exists():
        return {"status": "NOT_RUN", "results": []}
    try:
        payload = json.loads(_research_report.read_text(encoding="utf-8"))
        return {"status": "COMPLETE", "results": payload["results"]}
    except (OSError, ValueError, KeyError):
        raise HTTPException(status_code=503, detail="Saved research report could not be read")


@router.get("/scan")
def scan(trail_minutes: int = 1):
    raise HTTPException(410, "Paper strategy removed. Saved history remains available.")
