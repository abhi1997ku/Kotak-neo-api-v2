"""Paper-workspace-only read endpoints. Tokens are never supplied in URLs."""
from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from backend.indstocks_data import INDstocksError, client, paper_token_date
from backend.market_freshness import assess_freshness
from config import get_env

router = APIRouter(prefix="/paper-data/indstocks", tags=["INDstocks paper data"])


def market_now():
    import pandas as pd
    return pd.Timestamp.now(tz="Asia/Kolkata")


def regular_session(now) -> bool:
    return now.weekday() < 5 and "09:15" <= now.strftime("%H:%M") < "15:30"


def index_tick(event: dict, now=None) -> dict | None:
    """Normalize only known spot-index LTP events; ignore acknowledgements."""
    import math
    import pandas as pd
    raw = event.get("raw", {})
    if not isinstance(raw, dict):
        return None
    token = str(raw.get("instrument", "")).removeprefix("NIDX:")
    if raw.get("mode") != "ltp" or token not in {"40000001", "40000003"}:
        return None
    data = raw.get("data", {})
    if not isinstance(data, dict):
        return None
    value = data.get("ltp")
    try:
        if isinstance(value, bool):
            return None
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    now = market_now() if now is None else now
    stamp = raw.get("timestamp")
    valid_stamp = (not isinstance(stamp, bool) and isinstance(stamp, (int, float))
                   and math.isfinite(stamp) and stamp == int(stamp) and 946684800000 <= stamp < 4102444800000)
    provider_at = pd.Timestamp(stamp, unit="ms", tz="UTC").isoformat() if valid_stamp else None
    return {"state": "tick", "code": "NIDX_"+token, "price": value,
            "received_at": event.get("received_at"), "provider_timestamp": stamp if valid_stamp else None,
            "provider_at": provider_at, "server_at": now.isoformat(), "connected": True,
            "session_date": now.strftime("%Y-%m-%d"),
            "connection_generation": event.get("connection_generation"),
            "freshness": assess_freshness(provider_at, event.get("received_at"), now=now),
            "exchange_timestamp_verified": False}


def feed_health() -> dict:
    """Return only the hub's sanitized diagnostics."""
    return client.stream_health()


def index_message(event: dict) -> dict | None:
    """Transport controls invalidate connectivity without refreshing any price."""
    control = event.get("stream_state")
    if control in {"connected", "disconnected", "heartbeat"}:
        return {"state": control, "server_at": market_now().isoformat(),
                "connection_generation": event.get("connection_generation")}
    return index_tick(event)


async def relay(websocket: WebSocket, source, normalize) -> None:
    """Release the shared subscription promptly even if no price arrives."""
    import asyncio

    async def disconnected():
        import json
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return
            try:
                request = json.loads(message.get("text") or "{}")
                identity = request.get("id")
                if (request.get("type") == "clock" and isinstance(identity, int)
                        and not isinstance(identity, bool) and 0 <= identity < 1e12):
                    await websocket.send_json({"state": "clock", "id": identity,
                                               "server_at": market_now().isoformat()})
            except (TypeError, ValueError, AttributeError):
                pass

    next_event = asyncio.create_task(anext(source))
    disconnect = asyncio.create_task(disconnected())
    try:
        while True:
            if not regular_session(market_now()):
                await websocket.send_json({"state": "outside_session", "server_at": market_now().isoformat()})
                await websocket.close(code=1000)
                return
            done, _ = await asyncio.wait({next_event, disconnect}, timeout=1, return_when=asyncio.FIRST_COMPLETED)
            if disconnect in done:
                return
            if next_event in done:
                event = next_event.result()
                next_event = asyncio.create_task(anext(source))
                message = normalize(event)
                if message is not None:
                    await websocket.send_json({**message, "feed_health": feed_health()})
            else:
                await websocket.send_json({"state": "heartbeat", "server_at": market_now().isoformat(),
                                           "feed_health": feed_health()})
    finally:
        next_event.cancel()
        disconnect.cancel()
        await asyncio.gather(next_event, disconnect, return_exceptions=True)
        await source.aclose()


@router.websocket("/indices-stream")
async def indices_stream(websocket: WebSocket) -> None:
    """Relay index LTP only; no order socket or browser-visible credential."""
    await websocket.accept()
    try:
        if not regular_session(market_now()):
            await websocket.send_json({"state": "outside_session", "server_at": market_now().isoformat()})
            await websocket.close(code=1000)
            return
        await websocket.send_json({"state": "connecting"})
        source = client.stream(["NIDX:40000001", "NIDX:40000003"], mode="ltp")
        await relay(websocket, source, index_message)
    except WebSocketDisconnect:
        pass
    except Exception:
        try:
            await websocket.send_json({"state": "disconnected", "message": "No current ticks; market may be closed or feed unavailable"})
            await websocket.close()
        except RuntimeError:
            pass


@router.get("/option-paper")
def option_paper(limit: int = 20, offset: int = 0) -> dict:
    """Read durable local positions/history without contacting a broker."""
    import sqlite3
    from pathlib import Path
    from backend.option_paper_store import dashboard
    if not 1 <= limit <= 100 or offset < 0:
        raise HTTPException(422, "Invalid history page")
    try:
        result = dashboard(Path(__file__).resolve().parents[1]/"data"/"ob_option_paper.sqlite", limit, offset)
        result.update(status="NO_STRATEGY", strategy=None, error=None, execution_decisions={}, orders_enabled=False, fills_enabled=False)
        return result
    except (sqlite3.Error, OSError, ValueError):
        raise HTTPException(503, "Paper journal temporarily unavailable") from None


@router.get("/indices")
def indices() -> dict:
    """Verified INDstocks spot-index codes; no futures substituted for spot."""
    now = market_now()
    regular = regular_session(now)
    if not regular:
        import json
        import pandas as pd
        from backend.supertrend_paper import ROOT, INDEX_CODES
        data, latest = {}, None
        for name, code in INDEX_CODES.items():
            try:
                rows = json.loads((ROOT / f"{name}_candles.json").read_text())
                if rows:
                    last = rows[-1]
                    data[code] = {"live_price": last["c"]}
                    at = pd.Timestamp(last["ts"] + 60, unit="s", tz="UTC").isoformat()
                    latest = max(latest or at, at)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return {"data": data, "received_at": latest, "outside_regular_session": True,
                "source": "SAVED_CANDLES", "server_at": now.isoformat(), "session_date": now.strftime("%Y-%m-%d")}
    result = invoke(client.quotes, ["NIDX_40000001", "NIDX_40000003"])
    return {**result, "outside_regular_session": not regular, "server_at": now.isoformat(),
            "session_date": now.strftime("%Y-%m-%d")}


@router.websocket("/stream")
async def stream(websocket: WebSocket) -> None:
    """Relay BANKNIFTY market data only; credentials stay on the server."""
    from backend.indstocks_monitor import resolve_future
    await websocket.accept()
    try:
        now = market_now()
        if not regular_session(now):
            await websocket.send_json({"state": "Outside regular session"})
            await websocket.close(code=1000)
            return
        future = resolve_future(now)
        await websocket.send_json({"state": "connecting", "contract": future["TRADING_SYMBOL"]})
        source = client.stream(["NFO:" + future["SECURITY_ID"]])
        await relay(websocket, source, lambda event: {"state": "receiving", **event})
    except WebSocketDisconnect:
        pass
    except Exception:
        try:
            await websocket.send_json({"state": "disconnected", "message": "No current stream data; reconnecting required"})
            await websocket.close()
        except RuntimeError:
            pass


@router.get("/monitor")
def monitor() -> dict:
    """No strategy is installed; retain a neutral status for paper clients."""
    return {"status": {"state": "NO_STRATEGY"}, "stale": False,
            "signals": [], "accepted": 0, "rejected": 0,
            "fills_enabled": False, "orders_enabled": False}


class HistoryRequest(BaseModel):
    identifiers: list[str] = Field(min_length=1, max_length=50)
    start_ms: int
    end_ms: int
    interval: str = "1minute"
    expired: bool = False


def invoke(function, *args, **kwargs):
    """Translate sanitized provider failures into explicit API errors."""
    try:
        return function(*args, **kwargs)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except INDstocksError as exc:
        raise HTTPException(502, str(exc)) from None


@router.get("/status")
def status() -> dict:
    return {"provider": "indstocks", "configured": bool(get_env("INDSTOCKS_ACCESS_TOKEN")),
            "mode": "data-only", "orders_enabled": False, "feed_health": feed_health()}


@router.post("/check")
def check() -> dict:
    return invoke(client.check_connection)


@router.get("/token")
def token_status() -> dict:
    now = market_now()
    today = now.date().isoformat()
    confirmed = paper_token_date() == today
    if confirmed:
        try:
            client.token()
        except INDstocksError:
            confirmed = False
    return {"prompt": now.weekday() < 5 and now.hour < 12 and not confirmed,
            "confirmed_today": confirmed}


@router.post("/token")
def update_token(request: Request, payload: dict) -> dict:
    if (request.headers.get("origin") not in {"http://localhost:5174", "http://127.0.0.1:5174"}
            or request.headers.get("content-type", "").split(";")[0] != "application/json"):
        raise HTTPException(403, "Open the local paper dashboard to update the token.")
    token = payload.get("token")
    if not isinstance(token, str) or not 1 <= len(token.strip()) <= 8192 or any(
        not 32 <= ord(char) <= 126 or char == "$" for char in token.strip()
    ):
        raise HTTPException(400, "Enter a valid INDstocks access token.")
    try:
        client.save_paper_token(token.strip(), market_now().date().isoformat())
    except INDstocksError:
        raise HTTPException(422, "INDstocks could not verify the token. Check it and retry.") from None
    except OSError:
        raise HTTPException(500, "Could not save the token locally.") from None
    return {"confirmed_today": True, "prompt": False}


@router.get("/quotes")
def quotes(codes: str) -> dict:
    return invoke(client.quotes, codes.split(","))


@router.post("/history")
def history(body: HistoryRequest) -> dict:
    return invoke(client.history, **body.model_dump())

