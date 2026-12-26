"""Read-only underlying tick receiver, independent of REST request latency."""
import asyncio
import math
import threading
import time
from copy import deepcopy
from contextlib import aclosing
from collections import deque

import pandas as pd
from backend.indstocks_data import client
from backend.market_freshness import MAX_QUOTE_AGE_SECONDS, assess_freshness


def event_times(event: dict, max_age_seconds: float = MAX_QUOTE_AGE_SECONDS) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Validate the provider's epoch-ms envelope time, never invent exchange time."""
    value = event.get('raw', {}).get('timestamp')
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 1e12 or value != int(value):
        raise ValueError('MISSING_OR_INVALID_PROVIDER_TIME')
    provider = pd.Timestamp(value, unit='ms', tz='UTC')
    received = pd.Timestamp(event['received_at'])
    if pd.isna(received) or received.tzinfo is None:
        raise ValueError('INVALID_RECEIPT_TIME')
    check = assess_freshness(provider, received, received, max_age_seconds)
    if not check['fresh']:
        raise ValueError(check['reason'])
    return provider, received


class PaperTicks:
    """Buffer ticks for exit crossings; never substitute an old tick for a fresh one."""

    mode = 'ltp'

    def __init__(self, code: str, *, provider=None, clock=None, autostart: bool = True,
                 buffer_ticks: bool = True, max_age_seconds: float = MAX_QUOTE_AGE_SECONDS,
                 on_update=None):
        self.code = code
        self.provider = provider or client
        self.clock = clock or (lambda: pd.Timestamp.now(tz='UTC'))
        assess_freshness(None, None, max_age_seconds=max_age_seconds)
        self.max_age_seconds = max_age_seconds
        self.on_update = on_update
        self.lock = threading.Lock()
        self.pending = deque(maxlen=10000)
        self.buffer_ticks = buffer_ticks
        self.latest = None
        self.connected = False
        self.overflow = False
        self.attempts = 0
        self.last_error = None
        self.gap_generation = 0
        self.connected_at = None
        self.transport_generation = None
        self.stream_diagnostics = {}
        self.last_rejection_reason = None
        self.rejected_events = {}
        self.stopped = threading.Event()
        self.loop = None
        self.task = None
        if autostart:
            threading.Thread(target=lambda: asyncio.run(self.run()), daemon=True).start()

    def _notify(self, reason: str) -> None:
        if self.on_update:
            self.on_update(reason)

    def _control(self, event: dict) -> bool:
        """Keep transport health separate from the last actual price event."""
        state = event.get('stream_state')
        if state not in {'connected', 'disconnected', 'heartbeat'}:
            return False
        notice = None
        with self.lock:
            self.stream_diagnostics = dict(event.get('stream_diagnostics') or {})
            generation = event.get('connection_generation', self.transport_generation)
            changed = self.transport_generation is not None and generation != self.transport_generation
            if state == 'disconnected' or state == 'heartbeat' and event.get('connected') is False:
                if self.connected:
                    self.gap_generation += 1
                    notice = 'STREAM_GAP'
                self.connected = False
                self.last_error = 'SHARED_STREAM_DISCONNECTED'
            else:
                if changed and self.latest is not None and self.connected:
                    self.gap_generation += 1
                    notice = 'STREAM_GAP'
                elif not self.connected:
                    notice = 'CONNECTED'
                self.connected = True
                # A transport heartbeat cannot clear a rejected price event.
                if self.last_error == 'SHARED_STREAM_DISCONNECTED':
                    self.last_error = None
            self.transport_generation = generation
        if notice:
            self._notify(notice)
        return True

    def accept(self, event: dict) -> bool:
        """Accept one timestamped frame; return false for irrelevant messages."""
        if self._control(event):
            return True
        raw = event.get('raw', {})
        if not isinstance(raw, dict):
            return False
        if raw.get('mode') != self.mode or str(raw.get('instrument')) not in (self.code.replace('_', ':'), self.code.split('_')[1]):
            return False
        try:
            provider_at, received = event_times(event, self.max_age_seconds)
            data = raw.get('data', {})
            if not isinstance(data, dict) or isinstance(data.get('ltp'), bool):
                raise ValueError('INVALID_TICK_PRICE')
            price = float(data.get('ltp', 0))
            if not math.isfinite(price) or price <= 0:
                raise ValueError('INVALID_TICK_PRICE')
            tick = {'code': self.code, 'price': price, 'provider_at': provider_at.isoformat(), 'received_at': received.isoformat(),
                    'connection_generation': event.get('connection_generation', self.attempts),
                    'connected_at': event.get('connected_at', received.isoformat()),
                    'provider_time_verified': True, 'exchange_time_verified': False}
            with self.lock:
                previous = self.latest
                was_connected = self.connected
                if self.latest and provider_at <= pd.Timestamp(self.latest['provider_at']):
                    if provider_at == pd.Timestamp(self.latest['provider_at']) and price == self.latest['price']:
                        return False  # Duplicate traffic cannot refresh source freshness.
                    raise ValueError('OUT_OF_ORDER_TICK')
                self.connected = True
                self.last_error = None
                self.latest = tick
                self.transport_generation = tick['connection_generation']
                self.stream_diagnostics = dict(event.get('stream_diagnostics') or self.stream_diagnostics)
                if self.buffer_ticks:
                    self.overflow |= len(self.pending) == self.pending.maxlen
                    self.pending.append(tick)
            if previous is None or not was_connected:
                self._notify('CONNECTED')
            elif provider_at.floor('min') > pd.Timestamp(previous['provider_at']).floor('min'):
                self._notify('MINUTE_BOUNDARY')
            return True
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            allowed = {'MISSING_OR_INVALID_PROVIDER_TIME', 'INVALID_RECEIPT_TIME', 'INVALID_TICK_PRICE',
                       'OUT_OF_ORDER_TICK', 'FUTURE_PROVIDER_TIME', 'FUTURE_RECEIPT_TIME',
                       'STALE_PROVIDER_TIME', 'STALE_RECEIPT_TIME'}
            reason = str(exc) if str(exc) in allowed else 'INVALID_STREAM_EVENT'
            with self.lock:
                self.last_error = 'INVALID_OR_STALE_STREAM_TICK'
                self.gap_generation += 1
                self.last_rejection_reason = reason
                self.rejected_events[reason] = self.rejected_events.get(reason, 0) + 1
            self._notify('STREAM_GAP')
            return False

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.task = asyncio.current_task()
        while not self.stopped.is_set():
            with self.lock:
                self.attempts += 1
                self.connected_at = pd.Timestamp.now(tz='UTC').isoformat()
            try:
                async with aclosing(getattr(self, 'provider', client).stream([self.code.replace('_', ':')], mode=self.mode)) as stream:
                    deadline = time.monotonic() + 10
                    while True:
                        event = await asyncio.wait_for(anext(stream), timeout=max(0.01, deadline-time.monotonic()))
                        if self.accept(event):
                            deadline = time.monotonic() + 10
            except asyncio.CancelledError:
                # Normal shutdown on token rotation/session end is not a feed error.
                with self.lock:
                    self.connected = False
                return
            except Exception as exc:
                with self.lock:
                    self.connected = False
                    self.gap_generation = getattr(self, 'gap_generation', 0) + 1
                    self.last_error = 'NO_USABLE_TICKS_TIMEOUT' if isinstance(exc, TimeoutError) else type(exc).__name__
                    self.stream_diagnostics = dict(getattr(exc, 'stream_diagnostics', {}) or {})
                if getattr(self, 'on_update', None):
                    self._notify('STREAM_GAP')
            await asyncio.sleep(2)

    def stop(self) -> None:
        """Close the subscription on session end or contract rollover."""
        self.stopped.set()
        with self.lock:
            self.connected = False
        if self.loop and self.task and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.task.cancel)

    def health(self) -> dict:
        """Expose sanitized diagnostics, never provider credentials or bodies."""
        with self.lock:
            return self._health()

    def _health(self) -> dict:
        freshness = assess_freshness(self.latest.get('provider_at') if self.latest else None,
                                    self.latest.get('received_at') if self.latest else None,
                                    self.clock(), self.max_age_seconds)
        return {'attempts': self.attempts, 'connected': self.connected,
                'last_error': self.last_error, 'overflow': self.overflow,
                'gap_generation': self.gap_generation,
                'provider_at': self.latest.get('provider_at') if self.latest else None,
                'received_at': self.latest.get('received_at') if self.latest else None,
                'last_rejection_reason': self.last_rejection_reason,
                'rejected_events': dict(self.rejected_events), 'stream_diagnostics': dict(self.stream_diagnostics),
                'freshness': freshness}

    def _fresh(self, now: pd.Timestamp) -> bool:
        return (self.connected and self.latest is not None and not self.overflow
                and self.latest.get('connection_generation') == self.transport_generation
                and not self.last_error and assess_freshness(self.latest['provider_at'], self.latest['received_at'],
                                                           now, self.max_age_seconds)['fresh'])

    def latest_tick(self, now: pd.Timestamp | None = None) -> tuple[dict | None, bool]:
        """Check entry spot without draining the candle builder's tick buffer."""
        with self.lock:
            return deepcopy(self.latest), self._fresh(now if now is not None else self.clock())

    def drain(self) -> tuple[list[dict], dict | None, bool]:
        return self.drain_snapshot()[:3]

    def drain_snapshot(self) -> tuple[list[dict], dict | None, bool, dict]:
        """Capture ticks and continuity flags atomically before clearing overflow."""
        with self.lock:
            ticks = list(self.pending)
            self.pending.clear()
            fresh = self._fresh(self.clock())
            health = self._health()
            self.overflow = False
            return ticks, deepcopy(self.latest), fresh, health


class PaperQuotes(PaperTicks):
    """Timestamped quote frames; never attach LTP timestamps to REST depth."""

    mode = 'quote'

    def accept(self, event: dict) -> bool:
        if self._control(event):
            return True
        raw = event.get('raw', {})
        if not isinstance(raw, dict):
            return False
        if raw.get('mode') != self.mode or str(raw.get('instrument')) not in (self.code.replace('_', ':'), self.code.split('_')[1]):
            return False
        try:
            provider_at, received = event_times(event, self.max_age_seconds)
            if not isinstance(raw.get('data'), dict):
                raise ValueError('INVALID_OPTION_FRAME')
            has_depth = isinstance(raw['data'].get('market_depth'), dict)
            with self.lock:
                if self.latest and provider_at <= pd.Timestamp(self.latest['provider_at']):
                    if provider_at == pd.Timestamp(self.latest['provider_at']) and raw == self.latest['response']['stream_event']:
                        return False
                    raise ValueError('OUT_OF_ORDER_OPTION_QUOTE')
                self.latest = dict(provider_at=provider_at.isoformat(), received_at=received.isoformat(),
                                   connection_generation=event.get('connection_generation', self.attempts),
                                   response={'data': {self.code: deepcopy(raw['data'])},
                                             'received_at': received.isoformat(), 'stream_event': deepcopy(raw)})
                self.transport_generation = self.latest['connection_generation']
                self.stream_diagnostics = dict(event.get('stream_diagnostics') or self.stream_diagnostics)
                self.connected = True
                self.last_error = None if has_depth else 'OPTION_STREAM_DEPTH_UNAVAILABLE'
            # A valid OHLC-only frame proves transport is alive, although it
            # cannot satisfy a depth fill. Keep that specific reason visible
            # rather than reconnecting and misreporting a silent feed.
            return True
        except (KeyError, ValueError, TypeError, OverflowError):
            with self.lock:
                self.last_error = ('OPTION_STREAM_DEPTH_UNAVAILABLE' if isinstance(raw.get('data'), dict)
                                   and 'market_depth' not in raw['data'] else 'UNVERIFIED_OPTION_QUOTE_TIME')
            return False

    def snapshot(self, now: pd.Timestamp) -> dict:
        """Return the same-frame quote evidence; caller performs full fill checks."""
        from backend.supertrend_options import PaperFillError
        with self.lock:
            if self.last_error:
                raise PaperFillError(self.last_error)
            if not self._fresh(now):
                raise PaperFillError('WAITING_TIMESTAMPED_OPTION_QUOTE')
            return deepcopy(self.latest['response'])
