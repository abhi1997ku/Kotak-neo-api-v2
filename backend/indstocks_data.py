"""Read-only INDstocks transport for paper research; no trading endpoints."""
from __future__ import annotations

import json
import re
import threading
import time
import shutil
from tempfile import NamedTemporaryFile
from datetime import datetime, timezone
from contextlib import aclosing
from typing import AsyncIterator

import requests

from config import get_env
from pathlib import Path
from dotenv import dotenv_values, set_key
import os

_TOKEN_FILE = Path(__file__).resolve().parents[1] / ".env"
_TOKEN_MTIME = _TOKEN_FILE.stat().st_mtime_ns if _TOKEN_FILE.exists() else None
_TOKEN_WRITE_LOCK = threading.Lock()


def paper_token_date() -> str | None:
    return dotenv_values(_TOKEN_FILE).get("INDSTOCKS_PAPER_TOKEN_DATE") if _TOKEN_FILE.exists() else None


class INDstocksError(RuntimeError):
    """Sanitized provider error, safe to return without credentials."""

    def __init__(self, message: str, *, request_timing: dict | None = None,
                 stream_diagnostics: dict | None = None):
        super().__init__(message)
        self.request_timing = dict(request_timing or {})
        self.stream_diagnostics = dict(stream_diagnostics or {})


def decode_stream_event(raw: str | bytes) -> dict:
    """Decode either documented JSON objects or observed double-encoded frames."""
    event = json.loads(raw)
    if isinstance(event, str):
        event = json.loads(event)
    if not isinstance(event, dict):
        raise INDstocksError("Invalid INDstocks stream event")
    return event


def best_bid_ask(code: str, quote: dict) -> dict:
    """Read observed nested depth without substituting LTP for execution prices."""
    import math
    depth = quote.get("market_depth", {})
    depth = depth.get(code, depth)
    levels = depth.get("depth", [])
    try:
        bid = float(str(levels[0]["buy"]["price"]).replace(",", ""))
        ask = float(str(levels[0]["sell"]["price"]).replace(",", ""))
        if not all(math.isfinite(x) and x > 0 for x in (bid, ask)) or bid > ask:
            raise ValueError("Invalid spread")
    except (IndexError, KeyError, TypeError, ValueError):
        return {"bid": None, "ask": None, "depth_valid": False, "timestamp_verified": False}
    return {"bid": bid, "ask": ask, "depth_valid": True, "timestamp_verified": False}


class INDstocksData:
    """Only allow documented read-only paths on the fixed provider host."""

    def __init__(self, *, session_factory=None, min_request_spacing: float = 0.25,
                 stream_connect_factory=None, stream_options: dict | None = None) -> None:
        if not 0 <= min_request_spacing < 60:
            raise ValueError("Invalid request spacing")
        self._condition = threading.Condition()
        self._last_request = -float("inf")
        self._waiting: list[tuple[int, int]] = []
        self._sequence = 0
        self._spacing = min_request_spacing
        self._session_factory = session_factory or requests.Session
        self._local = threading.local()
        self._stream_lock = threading.Lock()
        self._stream_hub = None
        self._stream_connect_factory = stream_connect_factory
        self._stream_options = dict(stream_options or {})

    def _session(self):
        """Reuse HTTP connections without sharing a mutable Session across threads."""
        if not hasattr(self._local, "session"):
            self._local.session = self._session_factory()
        return self._local.session

    def _admit(self, priority: int) -> dict[str, float]:
        """Space request starts globally; queued quotes precede queued history.

        The condition is released while waiting and before any HTTP request.
        An in-flight history request cannot hold up a new quote for its entire
        network duration. Each priority is FIFO, and both use the same limiter.
        """
        started = time.monotonic()
        timing = dict(queue_seconds=0.0, rate_limit_seconds=0.0)
        with self._condition:
            timing["queue_seconds"] += time.monotonic() - started
            ticket = (priority, self._sequence)
            self._sequence += 1
            self._waiting.append(ticket)
            self._condition.notify_all()
            try:
                while True:
                    waiting_since = time.monotonic()
                    if ticket != min(self._waiting):
                        self._condition.wait()
                        timing["queue_seconds"] += time.monotonic() - waiting_since
                        continue
                    delay = self._spacing - (waiting_since - self._last_request)
                    if delay > 0:
                        self._condition.wait(delay)
                        timing["rate_limit_seconds"] += time.monotonic() - waiting_since
                        continue
                    self._last_request = time.monotonic()
                    return timing
            finally:
                self._waiting.remove(ticket)
                self._condition.notify_all()

    @staticmethod
    def token() -> str:
        global _TOKEN_MTIME
        modified = _TOKEN_FILE.stat().st_mtime_ns if _TOKEN_FILE.exists() else None
        if modified != _TOKEN_MTIME:
            updated = dotenv_values(_TOKEN_FILE).get("INDSTOCKS_ACCESS_TOKEN") if modified is not None else None
            if updated:
                os.environ["INDSTOCKS_ACCESS_TOKEN"] = updated
            else:
                os.environ.pop("INDSTOCKS_ACCESS_TOKEN", None)
            _TOKEN_MTIME = modified
        token = get_env("INDSTOCKS_ACCESS_TOKEN")
        if not token:
            raise INDstocksError("Set INDSTOCKS_ACCESS_TOKEN in the local .env and restart the paper backend.")
        return token

    def _get(self, path: str, params: dict | None = None, *, candidate_token: str | None = None) -> dict:
        allowed = {"/user/profile", "/market/quotes/full"}
        if path not in allowed and not re.fullmatch(r"/market/historical/(expired/)?(1minute|5minute)", path):
            raise ValueError("Endpoint is not allowed by the data-only connector")
        started = time.monotonic()
        timing = dict(queue_seconds=0.0, rate_limit_seconds=0.0, http_seconds=0.0,
                      decode_seconds=0.0, total_seconds=0.0)
        error = None
        response = None
        try:
            token = self.token() if candidate_token is None else candidate_token
            is_quote = path == "/market/quotes/full"
            session = self._session()
            timing.update(self._admit(0 if is_quote else 1))
            sent = time.monotonic()
            try:
                response = session.get(
                    "https://api.indstocks.com" + path,
                    headers={"Authorization": token}, params=params,
                    timeout=(3, 3) if is_quote else (5, 15), allow_redirects=False,
                )
            except requests.RequestException:
                raise INDstocksError("INDstocks network request failed or timed out") from None
            finally:
                timing["http_seconds"] = time.monotonic() - sent
            if response.status_code in (401, 403):
                raise INDstocksError("INDstocks token rejected or expired; generate a fresh token")
            if response.status_code == 429:
                raise INDstocksError("INDstocks rate limit reached; retry later")
            if not 200 <= response.status_code < 300:
                raise INDstocksError(f"INDstocks returned HTTP {response.status_code}")
            decode_started = time.monotonic()
            try:
                payload = response.json()
            except ValueError:
                raise INDstocksError("INDstocks returned invalid JSON") from None
            finally:
                timing["decode_seconds"] = time.monotonic() - decode_started
            if not isinstance(payload, dict) or not (
                payload.get("status") == "success" or payload.get("success") is True
            ) or payload.get("success") is False:
                raise INDstocksError("INDstocks reported an unsuccessful response")
            if not isinstance(payload.get("data"), dict):
                raise INDstocksError("INDstocks response is missing data")
            return payload["data"]
        except INDstocksError as exc:
            error = exc
            raise
        finally:
            if response is not None:
                response.close()
            timing["total_seconds"] = time.monotonic() - started
            self._local.request_timing = timing
            if error is not None:
                error.request_timing = dict(timing)

    def check_connection(self) -> dict:
        """Verify authentication without returning personal profile information."""
        profile = self._get("/user/profile")
        return {"provider": "indstocks", "authenticated": True, "mode": "data-only",
                "orders_enabled": False, "nse_fno_onboarded": profile.get("is_nse_fno_onboarded"),
                "market_data_verified": False}

    def save_paper_token(self, token: str, session_date: str) -> None:
        """Verify the candidate without replacing the active token on failure."""
        self._get("/user/profile", candidate_token=token)
        with _TOKEN_WRITE_LOCK:
            with NamedTemporaryFile(dir=_TOKEN_FILE.parent, delete=False) as handle:
                temporary = Path(handle.name)
            try:
                if _TOKEN_FILE.exists():
                    shutil.copyfile(_TOKEN_FILE, temporary)
                set_key(str(temporary), "INDSTOCKS_ACCESS_TOKEN", token)
                set_key(str(temporary), "INDSTOCKS_PAPER_TOKEN_DATE", session_date)
                temporary.replace(_TOKEN_FILE)
                self.token()
            finally:
                temporary.unlink(missing_ok=True)

    def quotes(self, codes: list[str]) -> dict:
        """Return raw quotes with receipt time, never assert exchange freshness."""
        if not 1 <= len(codes) <= 1000 or any(not re.fullmatch(r"[A-Z]+_\d+", c) for c in codes):
            raise ValueError("Provide 1-1000 SEGMENT_TOKEN codes from the instruments master")
        data = self._get("/market/quotes/full", {"scrip-codes": ",".join(codes)})
        return {"data": data, "received_at": datetime.now(timezone.utc).isoformat(),
                "timestamp_verified": False, "missing_codes": sorted(set(codes) - data.keys()),
                "request_timing": dict(self._local.request_timing)}

    def history(self, identifiers: list[str], start_ms: int, end_ms: int,
                interval: str = "1minute", expired: bool = False) -> dict:
        """Fetch one bounded OHLCV page; timestamps remain candle-open seconds."""
        limit = 50 if expired else 5
        pattern = r"[A-Z0-9]+" if expired else r"[A-Z]+_\d+"
        if not 1 <= len(identifiers) <= limit or any(not re.fullmatch(pattern, x) for x in identifiers):
            raise ValueError(f"Provide 1-{limit} valid instrument identifiers")
        if interval not in ("1minute", "5minute") or not 0 <= start_ms < end_ms or end_ms - start_ms > 7 * 86400000:
            raise ValueError("Use 1minute/5minute and a positive date range of at most 7 days (epoch milliseconds)")
        key = "trading-symbols" if expired else "scrip-codes"
        path = "/market/historical/" + ("expired/" if expired else "") + interval
        data = self._get(path, {key: ",".join(identifiers), "start_time": start_ms, "end_time": end_ms})
        return {"data": data, "missing_codes": sorted(set(identifiers) - data.keys()),
                "timestamp_unit": "seconds", "timestamp_label": "candle_open"}

    async def stream(self, instruments: list[str], mode: str = "quote") -> AsyncIterator[dict]:
        """Fan out one shared upstream socket across all local consumers."""
        if not 1 <= len(instruments) <= 3000 or any(not re.fullmatch(r"[A-Z]+:\d+", x) for x in instruments):
            raise ValueError("Provide 1-3000 SEGMENT:TOKEN instruments")
        if mode not in ("quote", "ltp"):
            raise ValueError("Unsupported market-data mode")
        from backend.indstocks_stream import SharedPriceStream, StreamFailure
        with self._stream_lock:
            if self._stream_hub is None:
                self._stream_hub = SharedPriceStream(self.token, decode_stream_event,
                    connect_factory=self._stream_connect_factory, **self._stream_options)
            hub = self._stream_hub
        try:
            async with aclosing(hub.subscribe(instruments, mode)) as source:
                async for event in source:
                    yield event
        except StreamFailure as exc:
            raise INDstocksError(f"INDstocks stream unavailable: {exc.category}",
                                 stream_diagnostics=exc.stream_diagnostics) from None

    def stream_health(self) -> dict:
        """Transport counts and sanitized diagnostics; never credentials."""
        with self._stream_lock:
            return self._stream_hub.health() if self._stream_hub else dict(
                connected=False, upstream_connections=0, subscription_count=0, consumer_count=0,
                connection_generation=0, reconnect_count=0, last_error=None)

    def close_streams(self) -> None:
        """Lifespan shutdown; consumers share one connection without owning it."""
        with self._stream_lock:
            if self._stream_hub:
                self._stream_hub.close()
                self._stream_hub = None


client = INDstocksData()
