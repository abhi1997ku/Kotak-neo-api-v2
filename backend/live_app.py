"""Dedicated live terminal process. No paper/research imports or background jobs."""
import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.middleware.cors import CORSMiddleware
from backend.routes.auth import router as auth_router
from backend.routes.market import router as market_router
from backend.routes.orders import router as orders_router
from backend.routes.batch_orders import router as batch_orders_router
from backend.routes.positions import router as positions_router
from backend.routes.watchlist import router as watchlist_router
from backend.session_manager import get_session_manager
from backend.routes.managed_trades import router as managed_trades_router
from backend.managed_live_service import get_live_service
from backend import kotak_mail, vp_sniper_live
from backend.batch_orders import reconcile_batch_exits


@asynccontextmanager
async def lifespan(app):
    kotak_mail.PATH.parent.mkdir(exist_ok=True)
    kotak_mail.enabled = True
    vp_sniper_live.feed.start()
    monitors = [asyncio.create_task(kotak_mail.worker(delivery)) for delivery in (False, True)]
    monitors.append(asyncio.create_task(vp_sniper_live.feed.watch_freshness()))
    task = asyncio.create_task(get_session_manager().keepalive_loop())
    preview_task = asyncio.create_task(get_live_service().run())
    batch_reconciliation_task = asyncio.create_task(reconcile_batch_exits())
    vp_task = asyncio.create_task(vp_sniper_live.run())
    try:
        yield
    finally:
        kotak_mail.enabled = False
        for monitor in monitors:
            monitor.cancel()
        vp_task.cancel()
        task.cancel()
        preview_task.cancel()
        batch_reconciliation_task.cancel()
        await asyncio.gather(asyncio.to_thread(vp_sniper_live.feed.stop), *monitors, vp_task, task, preview_task, batch_reconciliation_task, return_exceptions=True)


app = FastAPI(title="Kotak Neo Live Trading", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[f"http://{host}:{port}" for host in ("localhost", "127.0.0.1") for port in (5173, 5174)],
    allow_credentials=True, allow_methods=["*"], allow_headers=["*"],
)
for router in (vp_sniper_live.router, auth_router, market_router, orders_router, batch_orders_router, positions_router, watchlist_router, managed_trades_router):
    app.include_router(router, prefix="/api")


@app.get("/health")
def health():
    return {"status": "ok", "workspace": "live"}


def trade_request(request):
    return request.method != "GET" and request.url.path.startswith(("/api/orders", "/api/managed", "/api/vp-sniper"))


@app.exception_handler(StarletteHTTPException)
async def http_failure(request: Request, exc: StarletteHTTPException):
    if trade_request(request):
        kotak_mail.notify("Trading request failed", f"{request.url.path}: HTTP {exc.status_code}. {str(exc.detail)[:450]}")
    elif request.url.path.startswith("/api/auth/") and request.method == "POST":
        kotak_mail.notify("Kotak authentication failed", f"Login/session request failed: HTTP {exc.status_code}.")
    elif request.url.path.startswith("/api/") and exc.status_code >= 500:
        kotak_mail.incident(request.url.path, f"Service error: HTTP {exc.status_code}")
    return await http_exception_handler(request, exc)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    if trade_request(request):
        kotak_mail.notify("Trading request invalid", f"{request.url.path}: validation failed; request not submitted.")
    return await request_validation_exception_handler(request, exc)


@app.middleware("http")
async def server_errors(request: Request, call_next):
    try:
        response = await call_next(request)
    except Exception as exc:
        kotak_mail.incident(request.url.path, f"Unexpected server error: {type(exc).__name__}")
        raise
    if response.status_code < 400 and request.url.path.startswith("/api/"):
        kotak_mail.incident(request.url.path, None)
    return response
