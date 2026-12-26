from fastapi import APIRouter
from backend.intraday_stock_store import dashboard

router = APIRouter(prefix="/paper/intraday-stocks", tags=["Archived intraday stock paper history"])


@router.get("")
def read():
    return dashboard()


@router.post("/scan", status_code=410)
def scan():
    return {"state": "STRATEGY_REMOVED", "detail": "Intraday paper strategy removed; archived history remains available."}
