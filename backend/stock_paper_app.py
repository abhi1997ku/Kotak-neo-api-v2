"""Optional standalone archive server, without strategy workers or broker services.

Run: python -m uvicorn backend.stock_paper_app:app --host 127.0.0.1 --port 8002
"""
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from backend.routes.screener import router
app = FastAPI(title="Stock Paper Archive")
app.add_middleware(CORSMiddleware, allow_origins=[
    "http://localhost:5173", "http://127.0.0.1:5173",
    "http://localhost:5174", "http://127.0.0.1:5174",
], allow_methods=["GET"], allow_headers=["Content-Type"])
app.include_router(router, prefix="/api")


@app.get("/health")
def health():
    return {"status": "ok", "mode": "archive", "strategy": None, "orders_enabled": False, "broker_connected": False}
