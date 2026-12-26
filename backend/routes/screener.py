"""Stock paper endpoints. No broker imports or authenticated calls."""
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from backend.stock_paper_service import service
from screener.swing_store import research_summary

router = APIRouter(prefix="/screener", tags=["stock-paper"])

@router.get("/paper")
def portfolio():
    return service.status()

@router.post("/paper/scan")
def scan():
    raise HTTPException(410, "Paper strategies removed. Saved history remains available.")

@router.get("/paper/config")
def config():
    return {"strategy": None, "fills_enabled": False, "status": "NO_STRATEGY"}

@router.post("/paper/config")
def update_config(values: dict):
    raise HTTPException(410, "Paper strategies removed. Configuration changes are disabled.")

@router.get("/paper/research")
def research():
    return research_summary()

@router.get("/paper/scans")
def scans():
    return service.store.history()

@router.get("/paper/scans/{scan_id}")
def scan_history(scan_id: int):
    try:
        return service.store.history(scan_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

@router.get("/paper/export")
def export():
    payload = service.store.read()
    payload["scan_history"] = [dict(service.store.history(row["id"]), id=row["id"]) for row in service.store.history()]
    return JSONResponse(payload, headers={"Content-Disposition": 'attachment; filename="stock-paper-history.json"'})

@router.get("/scan", status_code=410)
@router.get("/signal-performance", status_code=410)
@router.get("/latest", status_code=410)
@router.post("/import-feed", status_code=410)
def retired():
    return {"detail": "Paper strategies removed. Use /api/screener/paper for read-only archived history."}
