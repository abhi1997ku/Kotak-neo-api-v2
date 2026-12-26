"""One read-only price socket, shared across worker threads and browser relays.

The hub owns its asyncio loop. Each consumer has a bounded thread-safe mailbox;
browser event loops never own the upstream connection or block a worker feed.
"""
from __future__ import annotations

import asyncio
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import threading
import time
from typing import Callable
from uuid import uuid4

import websockets


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat()


class StreamFailure(RuntimeError):
    """Only an allowlisted category and numeric diagnostics leave the hub."""

    def __init__(self, category: str, diagnostics: dict | None = None):
        super().__init__(category)
        self.category = category
        self.stream_diagnostics = dict(diagnostics or {})


@dataclass
class _Mailbox:
    keys: set[tuple[str, str]]
    loop: asyncio.AbstractEventLoop
    capacity: int
    registered_at: str = field(default_factory=_utc)
    identity: str = field(default_factory=lambda: uuid4().hex)
    pending: deque = field(default_factory=deque)
    lock: threading.Lock = field(default_factory=threading.Lock)
    signal: asyncio.Event = field(default_factory=asyncio.Event)
    notified: bool = False
    active: bool = True
    failed: bool = False

    def push(self, item: dict | StreamFailure) -> bool:
        """Bound the mailbox, including when its owning event loop is stalled."""
        with self.lock:
            if not self.active or self.failed:
                return True
            overflow = len(self.pending) >= self.capacity
            if overflow:
                self.pending.clear()
                evidence = item.get("stream_diagnostics", {}) if isinstance(item, dict) else item.stream_diagnostics
                item = StreamFailure("CONSUMER_OVERFLOW", evidence)
                self.failed = True
            self.pending.append(item)
            if not self.notified:
                self.notified = True
                try:
                    self.loop.call_soon_threadsafe(self.signal.set)
                except RuntimeError:
                    self.active = False
            return not overflow

    async def receive(self) -> dict:
        while True:
            with self.lock:
                if self.pending:
                    item = self.pending.popleft()
                    if isinstance(item, StreamFailure):
                        raise item
                    return item
                self.notified = False
                self.signal.clear()
            await self.signal.wait()


class SharedPriceStream:
    """Multiplex subscriptions on exactly one upstream socket per connector."""

    def __init__(self, token: Callable[[], str], decoder: Callable,
                 *, connect_factory=None, queue_size: int = 10000,
                 heartbeat_seconds: float = 5., reconnect_initial: float = 1.,
                 reconnect_max: float = 15.):
        if queue_size < 1 or not 0 < heartbeat_seconds <= 5 or not 0 < reconnect_initial <= reconnect_max:
            raise ValueError("Invalid shared-stream limits")
        self._token, self._decoder = token, decoder
        self._connect = connect_factory or websockets.connect
        self._queue_size = queue_size
        self._heartbeat_seconds = heartbeat_seconds
        self._reconnect_initial, self._reconnect_max = reconnect_initial, reconnect_max
        self._subscribers: dict[str, _Mailbox] = {}
        self._active: set[tuple[str, str]] = set()
        self._subscribed_at: dict[tuple[str, str], str] = {}
        self._closing = False
        self._ready = threading.Event()
        self._health_lock = threading.Lock()
        self._health = dict(connected=False, upstream_connections=0, subscription_count=0,
                            consumer_count=0, connection_generation=0, reconnect_count=0,
                            last_error=None, last_close_code=None, last_disconnect_at=None,
                            last_disconnect_category=None, connected_at=None, received_at=None,
                            provider_to_receipt_ms=None, consumer_overflows=0, ambiguous_frames=0)
        self._thread = threading.Thread(target=self._thread_main, name="indstocks-shared-feed", daemon=True)
        self._thread.start()
        if not self._ready.wait(5):
            raise RuntimeError("Shared feed event loop did not start")

    def health(self) -> dict:
        with self._health_lock:
            return deepcopy(self._health)

    def _update(self, **values) -> None:
        with self._health_lock:
            self._health.update(values)

    def _thread_main(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._changed = asyncio.Event()
        self._heartbeat_task = self._loop.create_task(self._heartbeats())
        self._runner = self._loop.create_task(self._run())
        self._ready.set()
        try:
            self._loop.run_until_complete(self._runner)
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.close()
            self._update(connected=False, upstream_connections=0, subscription_count=0, consumer_count=0)

    def _desired(self) -> set[tuple[str, str]]:
        return {key for box in self._subscribers.values() if box.active and not box.failed for key in box.keys}

    def _counts(self) -> None:
        self._update(subscription_count=len(self._desired()),
                     consumer_count=sum(box.active and not box.failed for box in self._subscribers.values()))

    async def _register(self, box: _Mailbox) -> None:
        if self._closing:
            raise StreamFailure("STREAM_SHUTDOWN")
        if len(self._desired() | box.keys) > 3000:
            raise StreamFailure("SUBSCRIPTION_LIMIT")
        self._subscribers[box.identity] = box
        self._counts()
        self._changed.set()

    async def _unregister(self, box: _Mailbox) -> None:
        with box.lock:
            box.active = False
            box.pending.clear()
        self._subscribers.pop(box.identity, None)
        self._counts()
        self._changed.set()

    async def subscribe(self, instruments: list[str], mode: str):
        """Yield independent copies; consumer cancellation releases only its refs."""
        box = _Mailbox({(mode, instrument) for instrument in instruments}, asyncio.get_running_loop(), self._queue_size)
        try:
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self._register(box), self._loop))
            while True:
                yield await box.receive()
        finally:
            if not self._closing and not self._loop.is_closed():
                try:
                    await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self._unregister(box), self._loop))
                except (RuntimeError, asyncio.CancelledError):
                    with box.lock:
                        box.active = False

    def _control(self, state: str) -> None:
        evidence = self.health()
        event = dict(stream_state=state, received_at=_utc(), connected=evidence["connected"],
                     connection_generation=evidence["connection_generation"], stream_diagnostics=evidence)
        self._broadcast(event)

    async def _heartbeats(self) -> None:
        """Notify local readers during handshakes/backoff without refreshing prices."""
        while not self._closing:
            await asyncio.sleep(self._heartbeat_seconds)
            if self._desired():
                self._control("heartbeat")

    def _broadcast(self, event: dict, key: tuple[str, str] | None = None) -> None:
        overflow = False
        for box in list(self._subscribers.values()):
            if key is not None and key not in box.keys:
                continue
            item = deepcopy(event)
            if key is not None:
                # A late reader cannot claim it observed the earlier part of a minute.
                item["connected_at"] = max(self._subscribed_at[key], box.registered_at)
            if not box.push(item):
                overflow = True
                with self._health_lock:
                    self._health["consumer_overflows"] += 1
        if overflow:
            self._counts()
            self._changed.set()

    async def _sync_subscriptions(self, socket) -> None:
        desired = self._desired()
        for action, keys in (("unsubscribe", self._active - desired), ("subscribe", desired - self._active)):
            for mode in sorted({key[0] for key in keys}):
                selected = sorted(key[1] for key in keys if key[0] == mode)
                await socket.send(json.dumps(dict(action=action, mode=mode, instruments=selected)))
                at = _utc()
                for instrument in selected:
                    key = (mode, instrument)
                    if action == "subscribe":
                        self._active.add(key)
                        self._subscribed_at[key] = at
                    else:
                        self._active.discard(key)
                        self._subscribed_at.pop(key, None)

    def _route(self, message) -> None:
        received = _utc()
        raw = self._decoder(message)
        mode, instrument = raw.get("mode"), str(raw.get("instrument", ""))
        if mode not in {"ltp", "quote"} or not instrument:
            return  # Acknowledgements/heartbeats contain no market-price evidence.
        keys = [key for key in self._active if key[0] == mode and
                (key[1] == instrument or ":" not in instrument and key[1].split(":", 1)[1] == instrument)]
        if len(keys) > 1:
            with self._health_lock:
                self._health["ambiguous_frames"] += 1
            raise StreamFailure("AMBIGUOUS_INSTRUMENT")
        if not keys:
            return  # Late data for an unsubscribed instrument is not another asset.
        lag = None
        stamp = raw.get("timestamp")
        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp):
            candidate = datetime.fromisoformat(received).timestamp() * 1000 - stamp
            if math.isfinite(candidate):
                lag = round(candidate, 3)
        self._update(received_at=received, provider_to_receipt_ms=lag)
        evidence = self.health()
        self._broadcast(dict(raw=raw, received_at=received, timestamp_verified=False,
                             connection_generation=evidence["connection_generation"],
                             stream_diagnostics=evidence), keys[0])

    @staticmethod
    def _failure(exc: Exception) -> tuple[str, int | None]:
        if isinstance(exc, StreamFailure):
            return exc.category, None
        status = getattr(exc, "status_code", None)
        if status in {401, 403}:
            return "AUTHENTICATION_REJECTED", None
        if status == 429:
            return "CONNECTION_RATE_LIMIT", None
        code = getattr(getattr(exc, "rcvd", None), "code", None)
        if code is None:
            code = getattr(exc, "code", None)
        if isinstance(code, int) and not isinstance(code, bool):
            return "UPSTREAM_CLOSED", code
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            return "TRANSPORT_TIMEOUT", None
        if isinstance(exc, (json.JSONDecodeError, ValueError)):
            return "MALFORMED_STREAM_FRAME", None
        return "TRANSPORT_ERROR", None

    async def _connected(self, socket, token: str) -> None:
        await self._sync_subscriptions(socket)
        self._control("connected")
        received = asyncio.create_task(socket.recv())
        last_heartbeat = time.monotonic()
        try:
            while self._desired() and not self._closing:
                self._changed.clear()
                await self._sync_subscriptions(socket)
                changed = asyncio.create_task(self._changed.wait())
                try:
                    done, _ = await asyncio.wait({received, changed}, timeout=min(.5, self._heartbeat_seconds),
                                                 return_when=asyncio.FIRST_COMPLETED)
                finally:
                    changed.cancel()
                    await asyncio.gather(changed, return_exceptions=True)
                if received in done:
                    self._route(received.result())
                    received = asyncio.create_task(socket.recv())
                if time.monotonic() - last_heartbeat >= self._heartbeat_seconds:
                    last_heartbeat = time.monotonic()
                    if self._token() != token:
                        raise StreamFailure("TOKEN_ROTATED")
        finally:
            received.cancel()
            await asyncio.gather(received, return_exceptions=True)

    async def _run(self) -> None:
        backoff = self._reconnect_initial
        while not self._closing:
            if not self._desired():
                self._changed.clear()
                await self._changed.wait()
                continue
            connected_since = None
            try:
                token = self._token()
                async with self._connect("wss://ws-prices.indstocks.com/api/v1/ws/prices",
                                         extra_headers={"Authorization": token}, open_timeout=10,
                                         ping_interval=20, ping_timeout=20, close_timeout=2, max_queue=32) as socket:
                    previous = self.health()["connection_generation"]
                    self._update(connected=True, upstream_connections=1, connection_generation=previous + 1,
                                 reconnect_count=max(0, previous), connected_at=_utc(), last_error=None)
                    connected_since = time.monotonic()
                    await self._connected(socket, token)
                    if time.monotonic() - connected_since >= 10:
                        backoff = self._reconnect_initial
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if connected_since is not None and time.monotonic() - connected_since >= 10:
                    backoff = self._reconnect_initial
                category, close_code = self._failure(exc)
                self._update(connected=False, upstream_connections=0, last_error=category,
                             last_disconnect_at=_utc(), last_disconnect_category=category, last_close_code=close_code)
                self._control("disconnected")
                deadline = time.monotonic() + (0 if category == "TOKEN_ROTATED" else backoff)
                while not self._closing and self._desired() and time.monotonic() < deadline:
                    self._changed.clear()
                    try:
                        await asyncio.wait_for(self._changed.wait(), timeout=deadline - time.monotonic())
                    except asyncio.TimeoutError:
                        break
                backoff = min(self._reconnect_max, backoff * 2)
            finally:
                self._active.clear()
                self._subscribed_at.clear()
                self._update(connected=False, upstream_connections=0)

    def close(self) -> None:
        """Stop the one upstream socket and unblock all consumers on app shutdown."""
        if self._loop.is_closed():
            return
        def shutdown():
            self._closing = True
            for box in self._subscribers.values():
                box.push(StreamFailure("STREAM_SHUTDOWN", self.health()))
            self._changed.set()
            self._runner.cancel()
        self._loop.call_soon_threadsafe(shutdown)
        self._thread.join(timeout=15)
        if self._thread.is_alive():
            raise RuntimeError("Shared feed shutdown did not complete")
