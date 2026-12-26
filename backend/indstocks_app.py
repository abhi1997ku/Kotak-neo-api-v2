"""INDstocks paper dashboard server: no Kotak imports or order routes."""
import asyncio
import sqlite3
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from backend.routes.indstocks import router
from backend.routes.intraday_stocks import router as intraday_stock_router
from backend.routes.screener import router as stock_archive_router
from backend.routes.supertrend import router as supertrend_router
from backend.supertrend_worker import worker
from backend.indstocks_data import client
from backend import trendikaterr_paper, vp_sniper_paper


@asynccontextmanager
async def lifespan(app):
    worker.start()
    trendikaterr_paper.worker.start()
    # VP Sniper now runs in the live terminal. Keep the paper ledger read-only.
    try:
        yield
    finally:
        try:
            await asyncio.gather(asyncio.to_thread(worker.stop),
                                 asyncio.to_thread(trendikaterr_paper.worker.stop))
        finally:
            await asyncio.to_thread(client.close_streams)


app = FastAPI(title="INDstocks Paper Research", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5174", "http://127.0.0.1:5174"], allow_methods=["GET", "POST"], allow_headers=["Content-Type", "X-Strategy-Workspace"])
app.include_router(router, prefix="/api")
app.include_router(intraday_stock_router, prefix="/api")
app.include_router(stock_archive_router, prefix="/api")
app.include_router(supertrend_router, prefix="/api")


@app.get("/api/paper/trendikaterr")
def trendikaterr_status():
    try:
        return trendikaterr_paper.dashboard()
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "TRENDIKATERR paper journal unavailable") from None


@app.get("/api/paper/vp-sniper")
def vp_sniper_status():
    try:
        state = vp_sniper_paper.dashboard()
        thread = vp_sniper_paper.worker.thread
        return {**state, "worker_running": bool(thread and thread.is_alive())}
    except (OSError, sqlite3.Error, ValueError):
        raise HTTPException(503, "VP Sniper paper journal unavailable") from None


@app.post("/api/paper/vp-sniper/show-browser", status_code=202)
def vp_sniper_show_browser(x_strategy_workspace: str = Header()):
    background = vp_sniper_paper.worker
    if x_strategy_workspace != "vp-sniper":
        raise HTTPException(403, "Invalid strategy workspace")
    if background.thread is None or not background.thread.is_alive():
        raise HTTPException(503, "VP Sniper worker not running")
    background.show_browser.set()
    return {"status": "queued"}


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "provider": "indstocks", "strategy": "SUPERTREND_COLOUR_V1",
            "paper_only": True, "orders_enabled": False}
