"""Read-only BANKNIFTY paper archive; strategy execution removed."""
from datetime import datetime
from zoneinfo import ZoneInfo
from fastapi import APIRouter, HTTPException, Response
from backend.paper_agent import agent
from backend.paper_journal import PaperJournal

router = APIRouter(prefix="/paper-trading", tags=["paper-archive"])


@router.post("/start")
async def start():
    raise HTTPException(410, "Paper strategy removed. Historical results remain available.")


@router.post("/stop")
@router.get("/status")
def status():
    return agent.status()


@router.get("/report")
def report():
    return PaperJournal(readonly=True).report()


@router.get("/day-audit")
def day_audit():
    return PaperJournal(readonly=True).day_audit(datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat())


@router.get("/report.csv")
def report_csv():
    return Response(PaperJournal(readonly=True).csv(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=banknifty-paper-trades.csv"})
