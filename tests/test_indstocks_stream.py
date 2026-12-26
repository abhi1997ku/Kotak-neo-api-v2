"""Shared feed ownership across threads and loops, using only fake sockets."""
import asyncio
from contextlib import aclosing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import threading
from types import SimpleNamespace

import pytest

from backend.indstocks_data import INDstocksData, INDstocksError


class Closed(Exception):
    def __init__(self):
        self.rcvd = SimpleNamespace(code=1006)
        super().__init__("Authorization: never-print-token account-private")


class Socket:
    def __init__(self, factory):
        self.factory = factory
        self.sent = []
        self.closed = False

    async def __aenter__(self):
        self.loop = asyncio.get_running_loop()
        self.incoming = asyncio.Queue()
        self.factory.active += 1
        self.factory.peak = max(self.factory.peak, self.factory.active)
        self.factory.sockets.append(self)
        return self

    async def __aexit__(self, *_):
        self.closed = True
        self.factory.active -= 1

    async def send(self, value):
        self.sent.append(json.loads(value))

    async def recv(self):
        result = await self.incoming.get()
        if isinstance(result, Exception):
            raise result
        return json.dumps(result)

    def emit(self, value):
        self.loop.call_soon_threadsafe(self.incoming.put_nowait, value)


class Factory:
    def __init__(self):
        self.sockets = []
        self.active = self.peak = 0
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return Socket(self)


@pytest.fixture
def setup():
    clients = []

    def create(**options):
        factory = Factory()
        client = INDstocksData(stream_connect_factory=factory, stream_options={
            "reconnect_initial": .02, "reconnect_max": .08, "heartbeat_seconds": .05, **options})
        client.token = lambda: "fake-local-token"
        clients.append(client)
        return client, factory

    yield create
    for client in clients:
        client.close_streams()


async def until(predicate, timeout=2):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.005)


def frame(instrument="1", price=100., mode="ltp"):
    return dict(mode=mode, instrument=instrument, timestamp=int(datetime.now(timezone.utc).timestamp()*1000),
                data={"ltp": price} if mode == "ltp" else {"close": price})


async def price(source):
    async with asyncio.timeout(2):
        while True:
            event = await anext(source)
            if "raw" in event:
                return event


def test_no_socket_without_subscription_and_invalid_requests_do_not_connect(setup):
    client, factory = setup()
    assert client.stream_health()["upstream_connections"] == 0 and factory.sockets == []

    async def scenario():
        for instruments, mode in [([], "ltp"), (["NFO_1"], "ltp"), (["NFO:1"], "orders")]:
            with pytest.raises(ValueError):
                await anext(client.stream(instruments, mode))
    asyncio.run(scenario())
    assert not factory.calls


def test_one_socket_dynamic_modes_reference_counts_and_independent_copies(setup):
    client, factory = setup()

    async def scenario():
        async with aclosing(client.stream(["NIDX:1"], "ltp")) as first, \
                   aclosing(client.stream(["NIDX:1", "NFO:2"], "ltp")) as second, \
                   aclosing(client.stream(["NFO:3"], "quote")) as third:
            a, b, c = [asyncio.create_task(price(source)) for source in (first, second, third)]
            await until(lambda: client.stream_health()["subscription_count"] == 3 and factory.sockets)
            socket = factory.sockets[0]
            await until(lambda: sum(len(x["instruments"]) for x in socket.sent if x["action"] == "subscribe") == 3)
            socket.emit(frame("1"))
            one, two = await asyncio.gather(a, b)
            assert one["raw"] == two["raw"]
            one["raw"]["data"]["ltp"] = 7
            assert two["raw"]["data"]["ltp"] == 100
            assert one["connection_generation"] == two["connection_generation"] == 1
            socket.emit(frame("3", mode="quote"))
            assert (await c)["raw"]["mode"] == "quote"
            await first.aclose()
            assert client.stream_health()["subscription_count"] == 3
            assert not [x for x in socket.sent if x["action"] == "unsubscribe" and "NIDX:1" in x["instruments"]]
            await second.aclose()
            await until(lambda: any(x["action"] == "unsubscribe" and "NIDX:1" in x["instruments"] for x in socket.sent))
            assert not socket.closed
        await until(lambda: factory.active == 0)
        assert len(factory.sockets) == factory.peak == 1
        assert client.stream_health()["consumer_count"] == 0
    asyncio.run(scenario())


def test_late_consumer_does_not_inherit_earlier_subscription_coverage(setup):
    client, factory = setup()

    async def scenario():
        async with aclosing(client.stream(["NIDX:1"], "ltp")) as first:
            task = asyncio.create_task(price(first))
            await until(lambda: factory.sockets and factory.sockets[0].sent)
            factory.sockets[0].emit(frame())
            old = await task
            await asyncio.sleep(.01)
            async with aclosing(client.stream(["NIDX:1"], "ltp")) as late:
                task = asyncio.create_task(price(late))
                await until(lambda: client.stream_health()["consumer_count"] == 2)
                assert not task.done()
                factory.sockets[0].emit(frame(price=101))
                new = await task
                assert datetime.fromisoformat(new["connected_at"]) > datetime.fromisoformat(old["connected_at"])
                assert new["connection_generation"] == old["connection_generation"]
                assert len(factory.sockets) == 1
    asyncio.run(scenario())


def test_disconnect_reconnects_once_resubscribes_and_redacts_error(setup):
    client, factory = setup()

    async def scenario():
        async with aclosing(client.stream(["NIDX:1", "NFO:2"], "ltp")) as source:
            task = asyncio.create_task(price(source))
            await until(lambda: factory.sockets and factory.sockets[0].sent)
            factory.sockets[0].emit(frame())
            initial = await task
            factory.sockets[0].emit(Closed())
            while True:
                control = await asyncio.wait_for(anext(source), 2)
                if control.get("stream_state") == "disconnected":
                    break
            assert control["stream_diagnostics"]["last_close_code"] == 1006
            assert control["stream_diagnostics"]["last_error"] == "UPSTREAM_CLOSED"
            await until(lambda: len(factory.sockets) == 2 and factory.sockets[-1].sent)
            task = asyncio.create_task(price(source))
            factory.sockets[1].emit(frame(price=102))
            restored = await task
            assert restored["connection_generation"] == initial["connection_generation"] + 1
            assert factory.sockets[1].sent[0]["instruments"] == ["NFO:2", "NIDX:1"]
            assert factory.peak == 1
            evidence = json.dumps(client.stream_health()) + json.dumps(control)
            assert "never-print-token" not in evidence and "account-private" not in evidence
    asyncio.run(scenario())


def test_heartbeat_has_no_price_and_does_not_refresh_last_tick_receipt(setup):
    client, factory = setup()

    async def scenario():
        async with aclosing(client.stream(["NIDX:1"], "ltp")) as source:
            task = asyncio.create_task(price(source))
            await until(lambda: factory.sockets and factory.sockets[0].sent)
            factory.sockets[0].emit(frame())
            tick = await task
            while True:
                event = await asyncio.wait_for(anext(source), 1)
                if event.get("stream_state") == "heartbeat":
                    break
            assert "raw" not in event
            assert event["stream_diagnostics"]["received_at"] == tick["received_at"]
            assert event["connection_generation"] == tick["connection_generation"]
    asyncio.run(scenario())


def test_slow_consumer_overflow_is_explicit_and_does_not_disconnect_other_reader(setup):
    client, factory = setup(queue_size=3)

    async def scenario():
        async with aclosing(client.stream(["NIDX:1"], "ltp")) as slow, \
                   aclosing(client.stream(["NIDX:1"], "ltp")) as healthy:
            first, other = asyncio.create_task(price(slow)), asyncio.create_task(price(healthy))
            await until(lambda: client.stream_health()["consumer_count"] == 2 and factory.sockets[0].sent)
            socket = factory.sockets[0]
            socket.emit(frame())
            await asyncio.gather(first, other)
            for index in range(6):
                task = asyncio.create_task(price(healthy))
                socket.emit(frame(price=101+index))
                assert (await task)["raw"]["data"]["ltp"] == 101+index
            with pytest.raises(INDstocksError, match="CONSUMER_OVERFLOW"):
                await anext(slow)
            assert client.stream_health()["consumer_overflows"] == 1
            assert len(factory.sockets) == 1 and not socket.closed
    asyncio.run(scenario())


def test_bare_token_ambiguity_never_routes_price_to_wrong_segment(setup):
    client, factory = setup()

    async def scenario():
        async with aclosing(client.stream(["NIDX:1", "NFO:1"], "ltp")) as source:
            task = asyncio.create_task(anext(source))
            await until(lambda: factory.sockets and factory.sockets[0].sent)
            await task  # connected control
            factory.sockets[0].emit(frame("1"))
            while True:
                event = await asyncio.wait_for(anext(source), 2)
                assert "raw" not in event
                if event.get("stream_state") == "disconnected":
                    assert event["stream_diagnostics"]["last_error"] == "AMBIGUOUS_INSTRUMENT"
                    break
            assert client.stream_health()["ambiguous_frames"] == 1
    asyncio.run(scenario())


def test_qualified_instrument_resolves_colliding_numeric_tokens(setup):
    client, factory = setup()

    async def scenario():
        async with aclosing(client.stream(["NIDX:1", "NFO:1"], "ltp")) as source:
            task = asyncio.create_task(price(source))
            await until(lambda: factory.sockets and factory.sockets[0].sent)
            factory.sockets[0].emit(frame("NFO:1"))
            assert (await task)["raw"]["instrument"] == "NFO:1"
            assert client.stream_health()["ambiguous_frames"] == 0
    asyncio.run(scenario())


def test_consumers_on_different_event_loops_share_one_upstream(setup):
    client, factory = setup()
    ready = threading.Barrier(3)

    def consumer():
        async def scenario():
            async with aclosing(client.stream(["NIDX:1"], "ltp")) as source:
                task = asyncio.create_task(price(source))
                await until(lambda: client.stream_health()["consumer_count"] == 2 and factory.sockets[0].sent)
                await asyncio.to_thread(ready.wait, 2)
                return await task
        return asyncio.run(scenario())

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.submit(consumer), pool.submit(consumer)
        ready.wait(2)
        factory.sockets[0].emit(frame())
        assert first.result(timeout=3)["raw"] == second.result(timeout=3)["raw"]
    assert factory.peak == len(factory.sockets) == 1


def test_shutdown_unblocks_reader_and_closes_socket(setup):
    client, factory = setup()

    async def scenario():
        async with aclosing(client.stream(["NIDX:1"], "ltp")) as source:
            task = asyncio.create_task(price(source))
            await until(lambda: factory.sockets and factory.sockets[0].sent)
            await asyncio.to_thread(client.close_streams)
            with pytest.raises(INDstocksError, match="STREAM_SHUTDOWN"):
                await task
            assert factory.active == 0
            assert client.stream_health()["upstream_connections"] == 0
    asyncio.run(scenario())


def test_token_rotation_reconnects_and_resubscribes_without_leaking_tokens(setup):
    client, factory = setup()
    tokens = ["first-private-token"]
    client.token = lambda: tokens[0]

    async def scenario():
        async with aclosing(client.stream(["NIDX:1"], "ltp")) as source:
            task = asyncio.create_task(price(source))
            await until(lambda: factory.sockets and factory.sockets[0].sent)
            factory.sockets[0].emit(frame())
            await task
            tokens[0] = "second-private-token"
            while True:
                event = await asyncio.wait_for(anext(source), 2)
                if event.get("stream_state") == "disconnected":
                    break
            assert event["stream_diagnostics"]["last_error"] == "TOKEN_ROTATED"
            await until(lambda: len(factory.sockets) == 2 and factory.sockets[-1].sent)
            assert factory.calls[-1][1]["extra_headers"]["Authorization"] == tokens[0]
            assert all(value not in json.dumps(event) + json.dumps(client.stream_health()) for value in tokens)
    asyncio.run(scenario())


def test_reconnect_backoff_sends_disconnected_heartbeats_without_price(setup):
    client, factory = setup(reconnect_initial=.3, reconnect_max=.3, heartbeat_seconds=.02)

    async def scenario():
        async with aclosing(client.stream(["NIDX:1"], "ltp")) as source:
            initial = asyncio.create_task(price(source))
            await until(lambda: factory.sockets and factory.sockets[0].sent)
            factory.sockets[0].emit(frame())
            tick = await initial
            factory.sockets[0].emit(Closed())
            while (await anext(source)).get("stream_state") != "disconnected":
                pass
            event = await asyncio.wait_for(anext(source), .15)
            assert event["stream_state"] == "heartbeat" and event["connected"] is False
            assert event["stream_diagnostics"]["received_at"] == tick["received_at"]
            assert "raw" not in event and len(factory.sockets) == 1
    asyncio.run(scenario())


def test_pending_handshake_still_reports_transport_unavailable_without_new_sockets(setup):
    client, _ = setup(heartbeat_seconds=.02)
    calls = []

    class Connecting:
        async def __aenter__(self):
            calls.append(1)
            await asyncio.Event().wait()

        async def __aexit__(self, *_):
            pass

    client._stream_connect_factory = lambda *args, **kwargs: Connecting()

    async def scenario():
        async with aclosing(client.stream(["NIDX:1"], "ltp")) as source:
            for _ in range(3):
                event = await asyncio.wait_for(anext(source), .2)
                assert event["stream_state"] == "heartbeat" and not event["connected"]
                assert "raw" not in event
            assert len(calls) == 1
    asyncio.run(scenario())
