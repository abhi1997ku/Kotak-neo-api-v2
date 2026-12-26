import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from backend import batch_orders as batches


def leg(symbol="NIFTY99DEC25000CE", token="100", units=130, **changes):
    return {"exchange_segment": "nse_fo", "product": "NRML", "order_type": "MKT",
            "transaction_type": "SELL" if units > 0 else "BUY", "quantity": abs(units),
            "trading_symbol": symbol, "scrip_token": token, "expected_quantity": units, **changes}


def request(legs=None, mode="exit", request_id=None):
    rows = legs or [leg()]
    if mode == "basket":
        rows = [{key: value for key, value in row.items() if key != "expected_quantity"} for row in rows]
    return batches.BatchRequest(request_id=request_id or uuid4(), mode=mode, legs=rows)


def position(item, units=None):
    units = item["expected_quantity"] if units is None else units
    return {"trdSym": item["trading_symbol"], "tok": item["scrip_token"], "exSeg": item["exchange_segment"], "prod": item["product"],
            "cfBuyQty": "0", "flBuyQty": str(max(0, units)), "cfSellQty": "0", "flSellQty": str(max(0, -units))}


def order(item, **changes):
    return {"nOrdNo": "order-1", "trdSym": item["trading_symbol"], "tok": item["scrip_token"], "exSeg": item["exchange_segment"],
            "prod": item["product"], "trnsTp": "S" if item["transaction_type"] == "SELL" else "B", "qty": item["quantity"],
            "fldQty": 0, "ordSt": "open", **changes}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    client = SimpleNamespace(config={"ucc": "test-account"}, ensure_logged_in=Mock(),
                             client=SimpleNamespace(positions=Mock(return_value={"data": [position(leg())]}), order_report=Mock(return_value={"data": []})),
                             place_order=Mock(return_value={"order_id": "order-1"}), _scrip_master_warnings={})
    client._load_scrip_master = Mock(return_value=[{"pSymbol": "100", "pTrdSymbol": "NIFTY99DEC25000CE", "pExpiryDate": "31DEC2099", "lLotSize": "65"}])
    manager = batches.BatchManager(tmp_path / "batches.sqlite3", current_client=lambda: client)
    @contextmanager
    def guard(*args, **kwargs):
        yield
    monkeypatch.setattr(batches, "manual_order_guard", guard)
    monkeypatch.setattr(batches, "_manager", manager)
    return manager, client


def test_long_and_short_exit_correct_side_and_units(setup):
    manager, client = setup
    legs = [leg(), leg("NIFTY99DEC24900PE", "101", -130)]
    client.client.positions.return_value = {"data": [position(row) for row in legs]}
    result = manager.submit(request(legs), client)
    assert result["state"] == "ACKNOWLEDGED"
    assert [(call.kwargs["transaction_type"], call.kwargs["quantity"]) for call in client.place_order.call_args_list] == [("SELL", 130), ("BUY", 130)]
    assert all(row["status"] == "ACKNOWLEDGED" for row in result["legs"])
    assert all("_reserved" not in row and "_tag" not in row for row in result["legs"])


def test_duplicate_request_never_sends_twice_and_changed_body_rejected(setup):
    manager, client = setup
    payload = request()
    first = manager.submit(payload, client)
    assert manager.submit(payload, client) == first
    client.place_order.assert_called_once()
    with pytest.raises(ValueError, match="different batch"):
        manager.submit(request([leg(order_type="L", price=150)], request_id=payload.request_id), client)


def test_stale_position_blocks_whole_batch(setup):
    manager, client = setup
    client.client.positions.return_value = {"data": [position(leg(), 65)]}
    result = manager.submit(request(), client)
    assert result["state"] == "BLOCKED"
    assert "reviewed 130" in result["message"]
    client.place_order.assert_not_called()


@pytest.mark.parametrize("status", ["open", "trigger pending", "partially filled", "UNKNOWN", ""])
def test_pending_or_unknown_order_blocks_exit(setup, status):
    manager, client = setup
    client.client.order_report.return_value = {"data": [order(leg(), ordSt=status)]}
    assert manager.submit(request(), client)["state"] == "BLOCKED"
    client.place_order.assert_not_called()


def test_products_and_segments_do_not_merge(setup):
    manager, client = setup
    client.client.positions.return_value = {"data": [position(leg()), position(leg(product="MIS"), -65), position(leg(exchange_segment="bse_fo"), -65)]}
    assert manager.submit(request(), client)["state"] == "ACKNOWLEDGED"
    assert client.place_order.call_args.kwargs["quantity"] == 130


def test_fractional_lot_position_uses_units_without_rounding(setup):
    manager, client = setup
    item = leg(units=-17)
    client.client.positions.return_value = {"data": [position(item)]}
    assert manager.submit(request([item]), client)["state"] == "ACKNOWLEDGED"
    assert client.place_order.call_args.kwargs["quantity"] == 17


def test_all_legs_guarded_before_first_send(setup, monkeypatch):
    manager, client = setup
    rows = [leg(), leg("NIFTY99DEC24900PE", "101", -130)]
    client.client.positions.return_value = {"data": [position(row) for row in rows]}
    @contextmanager
    def guard(client, *, symbol):
        if symbol == rows[1]["trading_symbol"]:
            raise ValueError("Instrument is managed")
        yield
    monkeypatch.setattr(batches, "manual_order_guard", guard)
    result = manager.submit(request(rows), client)
    assert [row["status"] for row in result["legs"]] == ["NOT_SENT", "BLOCKED"]
    client.place_order.assert_not_called()


def test_position_rechecked_immediately_before_send(setup):
    manager, client = setup
    client.client.positions.side_effect = [{"data": [position(leg())]}, {"data": []}]
    assert manager.submit(request(), client)["state"] == "BLOCKED"
    client.place_order.assert_not_called()


def test_unknown_ack_stops_remaining_legs_and_reserves_exit(setup):
    manager, client = setup
    rows = [leg(), leg("NIFTY99DEC24900PE", "101", -130)]
    client.client.positions.return_value = {"data": [position(row) for row in rows]}
    client.place_order.side_effect = TimeoutError("Network timeout")
    payload = request(rows)
    result = manager.submit(payload, client)
    assert [row["status"] for row in result["legs"]] == ["UNKNOWN", "NOT_SENT"]
    assert result["state"] == "UNKNOWN"
    assert manager.submit(payload, client) == result
    assert manager.submit(request(), client)["state"] == "BLOCKED"
    client.place_order.assert_called_once()


def test_ack_reservation_blocks_lagging_broker_and_reconciles_cancel(setup):
    manager, client = setup
    assert manager.submit(request(), client)["state"] == "ACKNOWLEDGED"
    assert manager.submit(request(), client)["state"] == "BLOCKED"
    client.client.order_report.return_value = {"data": [order(leg(), ordSt="cancelled", fldQty=0)]}
    assert manager.submit(request(), client)["state"] == "ACKNOWLEDGED"
    assert client.place_order.call_count == 2


def test_filled_reservation_requires_matching_position_report(setup):
    manager, client = setup
    manager.submit(request(), client)
    client.client.order_report.return_value = {"data": [order(leg(), ordSt="complete", fldQty=130)]}
    assert manager.submit(request(), client)["state"] == "BLOCKED"  # position report still stale
    with pytest.raises(ValueError, match="prior batch exit"):
        with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
            pytest.fail("Must not allow another manual order")
    client.client.positions.return_value = {"data": []}
    with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
        pass


def test_lost_ack_reconciles_by_persisted_tag_without_resubmit(setup):
    manager, client = setup
    client.place_order.side_effect = TimeoutError("Lost response")
    payload = request()
    manager.submit(payload, client)
    tag = client.place_order.call_args.kwargs["client_order_id"]
    client.client.order_report.return_value = {"data": [order(leg(), ordSt="rejected", fldQty=0, tag=tag)]}
    with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
        pass
    client.place_order.assert_called_once()


def test_restart_never_replays_inflight_or_pending_legs(setup):
    manager, client = setup
    payload = request()
    result = manager.submit(payload, client)
    account = batches.ManagedBroker(client).account
    with manager.db() as db:
        body = json.loads(db.execute("SELECT body FROM batches").fetchone()[0])
        body["state"] = "SUBMITTING"
        body["legs"][0]["status"] = "UNKNOWN"
        db.execute("UPDATE batches SET body=?", (json.dumps(body),))
    restarted = batches.BatchManager(manager.path, current_client=lambda: client)
    restored = restarted.submit(payload, client)
    assert restored["state"] == "UNKNOWN"
    assert restarted.get(account, payload.request_id)["legs"][0]["status"] == "UNKNOWN"
    client.place_order.assert_called_once()


def test_basket_contract_master_and_lots(setup):
    manager, client = setup
    assert manager.submit(request(mode="basket"), client)["state"] == "ACKNOWLEDGED"
    assert manager.submit(request([leg(units=64)], mode="basket"), client)["state"] == "BLOCKED"
    assert manager.submit(request([leg(token="999")], mode="basket"), client)["state"] == "BLOCKED"
    client.place_order.assert_called_once()


def test_stale_master_blocks_basket(setup):
    manager, client = setup
    client._scrip_master_warnings = {"nse_fo": "cached stale master"}
    assert manager.submit(request(mode="basket"), client)["state"] == "BLOCKED"
    client.place_order.assert_not_called()


@pytest.mark.parametrize("changes", [{"quantity": 0}, {"quantity": 1.5}, {"quantity": True}, {"price": float("nan")}, {"order_type": "L", "price": None}, {"transaction_type": "BUY"}])
def test_invalid_exit_input(changes):
    with pytest.raises(ValueError):
        request([leg(**changes)])


def test_duplicate_identity_and_unknown_fields_rejected():
    with pytest.raises(ValueError):
        request([leg(), leg()])
    with pytest.raises(ValueError):
        request([leg(amo="YES")])


def test_account_scoping(setup):
    manager, client = setup
    payload = request()
    manager.submit(payload, client)
    assert manager.get("other-account", payload.request_id) is None


def test_route_uses_worker_and_missing_session(setup, monkeypatch):
    from backend.routes import batch_orders as routes
    manager, client = setup
    monkeypatch.setattr(routes, "get_batch_manager", lambda: manager)
    monkeypatch.setattr(routes, "get_session_manager", lambda: SimpleNamespace(get_client=lambda: client))
    result = asyncio.run(routes.submit_batch(request()))
    assert result["state"] == "ACKNOWLEDGED"
    assert routes.get_batch(UUID := result["request_id"])["request_id"] == UUID


def test_basket_cannot_bypass_uncertain_exit(setup):
    manager, client = setup
    client.place_order.side_effect = TimeoutError("Lost response")
    assert manager.submit(request(), client)["state"] == "UNKNOWN"
    assert manager.submit(request(mode="basket"), client)["state"] == "BLOCKED"
    client.place_order.assert_called_once()


def test_single_order_and_managed_entry_cannot_bypass_batch_exit(setup, monkeypatch):
    from backend.routes import orders as routes
    from backend.managed_live_service import LiveService
    from fastapi import HTTPException
    manager, client = setup
    manager.submit(request(), client)
    client.place_order.reset_mock()
    monkeypatch.setattr(routes, "get_session_manager", lambda: SimpleNamespace(get_client=lambda: client))
    with pytest.raises(HTTPException, match="prior batch exit"):
        asyncio.run(routes.place_order(routes.OrderRequest(**{k: v for k, v in leg().items() if k != "expected_quantity"})))
    service = LiveService.__new__(LiveService)
    service.manager = Mock()
    for attach in [False, True]:
        with pytest.raises(ValueError, match="prior batch exit"):
            service.create_with_batch_guard(SimpleNamespace(symbol=leg()["trading_symbol"]), SimpleNamespace(client=client), attach=attach)
    service.manager.create.assert_not_called()
    client.place_order.assert_not_called()


def test_guard_loads_reservations_before_first_batch_after_restart(setup, monkeypatch):
    manager, client = setup
    manager.submit(request(), client)
    monkeypatch.setattr(batches, "BATCH_DB_PATH", __import__('pathlib').Path(manager.path))
    monkeypatch.setattr(batches, "_manager", None)
    monkeypatch.setattr(batches, "get_session_manager", lambda: SimpleNamespace(get_client=lambda: client))
    with pytest.raises(ValueError, match="prior batch exit"):
        with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
            pytest.fail("Reservation was ignored after restart")


def test_status_lookup_finds_lost_ack_without_resending(setup):
    manager, client = setup
    client.place_order.side_effect = TimeoutError("Lost response")
    payload = request()
    manager.submit(payload, client)
    tag = client.place_order.call_args.kwargs["client_order_id"]
    client.client.order_report.return_value = {"data": [order(leg(), tag=tag)]}
    result = manager.get(batches.ManagedBroker(client).account, payload.request_id, client)
    assert result["legs"][0]["status"] == "ACKNOWLEDGED"
    client.place_order.assert_called_once()


@pytest.mark.parametrize("patch", [{"cfBuyQty": None}, {"netQty": "65"}, {"tok": "999"}, {"prod": ""}])
def test_incomplete_or_conflicting_position_blocks_exit(setup, patch):
    manager, client = setup
    client.client.positions.return_value = {"data": [{**position(leg()), **patch}]}
    assert manager.submit(request(), client)["state"] == "BLOCKED"
    client.place_order.assert_not_called()


def test_invalid_limit_tick_and_duplicate_symbol_tokens_rejected_before_submission():
    with pytest.raises(ValueError, match="multiples of 0.05"):
        request([leg(order_type="L", price=100.01)])
    with pytest.raises(ValueError, match="only once"):
        request([leg(), leg(token="999")])


def test_later_leg_uncertainty_keeps_first_acknowledgement(setup):
    manager, client = setup
    rows = [leg(), leg("NIFTY99DEC24900PE", "101", -130), leg("NIFTY99DEC24800PE", "102", 65)]
    client.client.positions.return_value = {"data": [position(row) for row in rows]}
    client.place_order.side_effect = [{"order_id": "one"}, TimeoutError("Lost response")]
    result = manager.submit(request(rows), client)
    assert [row["status"] for row in result["legs"]] == ["ACKNOWLEDGED", "UNKNOWN", "NOT_SENT"]
    assert client.place_order.call_count == 2


def test_real_wrapper_preserves_persisted_batch_identifier_and_keeps_manual_ids_unique():
    from backend.kotak_client import KotakClient
    client = KotakClient.__new__(KotakClient)
    client.ensure_logged_in = Mock()
    client.client = SimpleNamespace(place_order=Mock(return_value={"stat": "Ok", "nOrdNo": "123"}))
    args = {key: value for key, value in leg().items() if key != "expected_quantity"}
    stable = "batch0123456789abcde"
    client.place_order(**args, tag="batch", client_order_id=stable)
    assert client.client.place_order.call_args.kwargs["tag"] == stable
    client.place_order(**args, tag="terminal")
    first = client.client.place_order.call_args.kwargs["tag"]
    client.place_order(**args, tag="terminal")
    assert client.client.place_order.call_args.kwargs["tag"] != first


def test_http_batch_routes_and_validation(setup, monkeypatch):
    from fastapi import FastAPI
    from backend.routes import batch_orders as routes
    manager, client = setup
    monkeypatch.setattr(routes, "get_batch_manager", lambda: manager)
    monkeypatch.setattr(routes, "get_session_manager", lambda: SimpleNamespace(get_client=lambda: client))
    app = FastAPI()
    app.include_router(routes.router, prefix="/api")
    async def http(method, path, payload=None):
        messages = []
        async def receive():
            return {"type": "http.request", "body": json.dumps(payload).encode() if payload else b"", "more_body": False}
        async def send(message):
            messages.append(message)
        await app({"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                   "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
                   "query_string": b"", "headers": [(b"content-type", b"application/json")],
                   "server": ("test", 80), "client": ("test", 1), "root_path": ""}, receive, send)
        return next(item["status"] for item in messages if item["type"] == "http.response.start"), json.loads(b"".join(item.get("body", b"") for item in messages))
    payload = request().model_dump(mode="json")
    assert asyncio.run(http("POST", "/api/orders/batch", payload))[1]["state"] == "ACKNOWLEDGED"
    assert asyncio.run(http("POST", "/api/orders/batch", payload))[0] == 200
    assert asyncio.run(http("GET", f"/api/orders/batch/{payload['request_id']}"))[1]["legs"][0]["order_id"] == "order-1"
    client.place_order.assert_called_once()
    payload["legs"][0]["quantity"] = 0
    assert asyncio.run(http("POST", "/api/orders/batch", payload))[0] == 422
    monkeypatch.setattr(routes, "get_session_manager", lambda: SimpleNamespace(get_client=lambda: None))
    assert asyncio.run(http("GET", f"/api/orders/batch/{payload['request_id']}"))[0] == 401


def mixed_basket(setup, fill_status="complete", filled=130):
    manager, client = setup
    buy = leg(units=-130)
    sell = leg("NIFTY99DEC24900PE", "101", units=130)
    placed = []
    client._load_scrip_master.return_value = [
        {"pSymbol": row["scrip_token"], "pTrdSymbol": row["trading_symbol"], "pExpiryDate": "31DEC2099", "lLotSize": "65"}
        for row in [buy, sell]]
    def place(**kwargs):
        placed.append(kwargs)
        return {"order_id": "buy-id" if kwargs["transaction_type"] == "BUY" else "sell-id"}
    client.place_order.side_effect = place
    client.client.order_report.side_effect = lambda: {"data": [order(buy, nOrdNo="buy-id", ordSt=fill_status, fldQty=filled)] if placed else []}
    client.client.positions.side_effect = lambda: {"data": [position(buy, filled)] if placed else []}
    return request([sell, buy], mode="basket"), placed, buy, sell


def test_mixed_basket_sorts_buy_before_sell_and_requires_full_fills(setup):
    manager, client = setup
    payload, placed, _, _ = mixed_basket(setup)
    result = manager.submit(payload, client)
    assert [row["transaction_type"] for row in placed] == ["BUY", "SELL"]
    assert [row["status"] for row in result["legs"]] == ["FILLED", "ACKNOWLEDGED"]
    assert result["legs"][0]["filled_quantity"] == 130
    assert manager.submit(payload, client) == result
    assert len(placed) == 2


@pytest.mark.parametrize("status,filled", [("open", 0), ("partially filled", 65), ("cancelled", 65), ("rejected", 0), ("complete", 65)])
def test_unfilled_partial_rejected_buy_never_unlocks_sell(setup, monkeypatch, status, filled):
    manager, client = setup
    payload, placed, _, _ = mixed_basket(setup, status, filled)
    monkeypatch.setattr(batches, "BUY_FILL_WAIT_SECONDS", 0)
    result = manager.submit(payload, client)
    assert [row["transaction_type"] for row in placed] == ["BUY"]
    assert result["legs"][1]["status"] == "BLOCKED"
    assert result["state"] == "PARTIAL"
    assert manager.submit(payload, client) == result
    assert len(placed) == 1


def test_buy_fill_wait_allows_status_and_unrelated_orders_but_blocks_conflicts(setup, monkeypatch):
    import threading
    manager, client = setup
    payload, placed, buy, _ = mixed_basket(setup, "partially filled", 65)
    checks = []
    def poll_pause(_seconds):
        def other_thread():
            account = batches.ManagedBroker(client).account
            snapshot = manager.get(account, payload.request_id, client)
            assert snapshot["state"] == "WAITING_BUY_FILLS"
            assert len(placed) == 1
            with batches.batch_order_guard(client, symbol="UNRELATED"):
                checks.append("unrelated-allowed")
            with pytest.raises(ValueError, match="waiting for BUY fills"):
                with batches.batch_order_guard(client, symbol=buy["trading_symbol"]):
                    pytest.fail("Must block conflicting orders")
            client.client.order_report.side_effect = lambda: {"data": [order(buy, nOrdNo="buy-id", ordSt="complete", fldQty=130)]}
            client.client.positions.side_effect = lambda: {"data": [position(buy, 130)]}
        worker = threading.Thread(target=other_thread)
        worker.start()
        worker.join(timeout=2)
        assert not worker.is_alive(), "BUY wait must release shared order lock"
    monkeypatch.setattr(batches.time, "sleep", poll_pause)
    result = manager.submit(payload, client)
    assert checks == ["unrelated-allowed"]
    assert result["state"] == "ACKNOWLEDGED"
    assert len(placed) == 2


@pytest.mark.parametrize("kind", ["position_missing", "wrong_order_identity", "order_report_failure"])
def test_buy_requires_matching_report_and_position_before_sell(setup, monkeypatch, kind):
    manager, client = setup
    payload, placed, buy, _ = mixed_basket(setup)
    monkeypatch.setattr(batches, "BUY_FILL_WAIT_SECONDS", 0)
    if kind == "position_missing":
        client.client.positions.side_effect = lambda: {"data": []}
    elif kind == "wrong_order_identity":
        client.client.order_report.side_effect = lambda: {"data": [order(buy, nOrdNo="buy-id", tok="999", ordSt="complete", fldQty=130)] if placed else []}
    else:
        client.client.order_report.side_effect = lambda: {"Error": "unavailable"} if placed else {"data": []}
    result = manager.submit(payload, client)
    assert result["state"] == "PARTIAL"
    assert len(placed) == 1


def test_restart_waiting_for_buys_does_not_resume_sells(setup, monkeypatch):
    manager, client = setup
    payload, placed, _, _ = mixed_basket(setup, "open", 0)
    monkeypatch.setattr(batches, "BUY_FILL_WAIT_SECONDS", 0)
    manager.submit(payload, client)
    with manager.db() as db:
        batch = json.loads(db.execute("SELECT body FROM batches").fetchone()[0])
        batch["state"] = "WAITING_BUY_FILLS"
        batch["legs"][1]["status"] = "PENDING"
        db.execute("UPDATE batches SET body=?", (json.dumps(batch),))
    restored = batches.BatchManager(manager.path, current_client=lambda: client)
    assert restored.submit(payload, client)["legs"][1]["status"] == "NOT_SENT"
    assert len(placed) == 1


def test_buy_covering_existing_short_does_not_count_as_long_hedge(setup):
    manager, client = setup
    payload, placed, buy, _ = mixed_basket(setup)
    client.client.positions.side_effect = lambda: {"data": [position(buy, -130)]}
    result = manager.submit(payload, client)
    assert result["state"] == "BLOCKED"
    assert "short position" in result["message"]
    assert placed == []


def test_pending_external_order_on_buy_hedge_blocks_sell(setup):
    manager, client = setup
    payload, placed, buy, _ = mixed_basket(setup)
    client.client.order_report.side_effect = lambda: {"data": [
        order(buy, nOrdNo="buy-id", ordSt="complete", fldQty=130),
        order(buy, nOrdNo="external-exit", ordSt="open", trnsTp="S", fldQty=0),
    ] if placed else []}
    result = manager.submit(payload, client)
    assert result["state"] == "PARTIAL"
    assert len(placed) == 1


def test_all_buy_legs_must_fill_before_any_sell(setup, monkeypatch):
    manager, client = setup
    first_buy = leg(units=-130)
    second_buy = leg("NIFTY99DEC24000PE", "102", units=-130)
    sell = leg("NIFTY99DEC24900PE", "101", units=130)
    client._load_scrip_master.return_value = [
        {"pSymbol": row["scrip_token"], "pTrdSymbol": row["trading_symbol"], "pExpiryDate": "31DEC2099", "lLotSize": "65"}
        for row in [first_buy, second_buy, sell]]
    placed = []
    def place(**kwargs):
        placed.append(kwargs)
        return {"order_id": kwargs["scrip_token"]}
    client.place_order.side_effect = place
    client.client.positions.return_value = {"data": []}
    client.client.order_report.side_effect = lambda: {"data": [
        order(first_buy, nOrdNo="100", ordSt="complete", fldQty=130),
        order(second_buy, nOrdNo="102", ordSt="partially filled", fldQty=65),
    ] if placed else []}
    monkeypatch.setattr(batches, "BUY_FILL_WAIT_SECONDS", 0)
    result = manager.submit(request([sell, first_buy, second_buy], mode="basket"), client)
    assert [row["transaction_type"] for row in placed] == ["BUY", "BUY"]
    assert [row["scrip_token"] for row in result["legs"]] == ["100", "102", "101"]
    assert result["legs"][2]["status"] == "BLOCKED"


def test_reconciled_sell_with_filled_buys_is_acknowledged_batch(setup):
    manager, client = setup
    payload, placed, buy, sell = mixed_basket(setup)
    real_place = client.place_order.side_effect
    def place(**kwargs):
        result = real_place(**kwargs)
        if kwargs["transaction_type"] == "SELL":
            raise TimeoutError("Lost sell acknowledgement")
        return result
    client.place_order.side_effect = place
    assert manager.submit(payload, client)["state"] == "UNKNOWN"
    client.client.order_report.side_effect = lambda: {"data": [
        order(buy, nOrdNo="buy-id", ordSt="complete", fldQty=130),
        order(sell, nOrdNo="sell-id", tag=placed[-1]["client_order_id"]),
    ]}
    result = manager.get(batches.ManagedBroker(client).account, payload.request_id, client)
    assert result["state"] == "ACKNOWLEDGED"
    assert [row["status"] for row in result["legs"]] == ["FILLED", "ACKNOWLEDGED"]
    assert len(placed) == 2


def test_qualified_token_pending_order_cannot_bypass_hedge_check(setup):
    manager, client = setup
    payload, placed, buy, _ = mixed_basket(setup)
    client.client.order_report.side_effect = lambda: {"data": [order(buy, trdSym="", tok="nse_fo|100", trnsTp="S")]}
    assert manager.submit(payload, client)["state"] == "BLOCKED"
    assert placed == []


def history_response(item, **changes):
    return {"data": {"stat": "Ok", "data": [
        order(item, ordSt="complete", fldQty=item["quantity"], flDtTm="26-Nov-2020 14: 33: 01", **changes),
        order(item, ordSt="open", flDtTm="26-Nov-2020 14: 32: 53"),
    ]}}


def stored_leg(manager):
    with manager.db() as db:
        return json.loads(db.execute("SELECT body FROM batches ORDER BY rowid LIMIT 1").fetchone()[0])["legs"][0]


def test_previous_day_history_releases_exit_and_persists_confirmation(setup):
    manager, client = setup
    payload = request()
    manager.submit(payload, client)
    client.client.order_history = Mock(return_value=history_response(leg()))
    # Today has no order book row, and a new position need not equal yesterday's zero.
    with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
        pass
    saved = stored_leg(manager)
    assert not saved["_reserved"]
    assert saved["exit_reconciled"] and saved["_terminal_source"] == "order_history"
    assert saved["filled_quantity"] == 130
    assert saved["_released_at"]
    restored = batches.BatchManager(manager.path, current_client=lambda: client)
    client.client.order_history.side_effect = AssertionError("A released exit must never query history again")
    restored.check_active_exits(batches.ManagedBroker(client).account, client, leg())
    client.place_order.assert_called_once()


@pytest.mark.parametrize("history", [
    {"data": []}, {"data": {"stCode": 5203, "stat": "Not_Ok", "errMsg": "No Data"}},
    {"Error": "timeout"}, {"data": {"Error": "session expired"}},
])
def test_empty_or_failed_old_history_never_releases_flat_position(setup, history):
    manager, client = setup
    manager.submit(request(), client)
    client.client.positions.return_value = {"data": []}
    client.client.order_history = Mock(return_value=history)
    with pytest.raises(ValueError, match="order order-1"):
        with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
            pytest.fail("No terminal proof")
    assert stored_leg(manager)["_reserved"]
    client.place_order.assert_called_once()


@pytest.mark.parametrize("patch", [{"tok": "999"}, {"prod": "MIS"}, {"nOrdNo": "wrong"}, {"trnsTp": "B"}, {"fldQty": 65}, {"qty": 65}])
def test_history_requires_exact_terminal_identity_and_full_complete_fill(setup, patch):
    from backend.batch_reconciliation import read_exit_history
    _, client = setup
    row = order(leg(), ordSt="complete", fldQty=130)
    client.client.order_history = Mock(return_value={"data": {"data": [{**row, **patch}]}})
    with pytest.raises(ValueError):
        read_exit_history(client, {**leg(), "order_id": "order-1"})


def test_history_conflicting_finals_and_newer_open_event_remain_blocked(setup):
    from backend.batch_reconciliation import read_exit_history
    _, client = setup
    final = order(leg(), ordSt="complete", fldQty=130, flDtTm="26-Nov-2020 14:33:01")
    for other in [order(leg(), ordSt="cancelled", fldQty=65), order(leg(), ordSt="open", flDtTm="26-Nov-2020 14:34:01")]:
        client.client.order_history = Mock(return_value={"data": [final, other]})
        with pytest.raises(ValueError):
            read_exit_history(client, {**leg(), "order_id": "order-1"})


def test_current_pending_order_cannot_be_overridden_by_old_final_history(setup):
    manager, client = setup
    manager.submit(request(), client)
    client.client.order_history = Mock(return_value=history_response(leg()))
    client.client.order_report.return_value = {"data": [order(leg())]}
    client.client.positions.return_value = {"data": []}
    with pytest.raises(ValueError, match="Broker status is open"):
        with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
            pass
    client.client.order_history.assert_not_called()
    assert stored_leg(manager)["_reserved"]


def test_status_lookup_reconciles_acknowledged_exit_without_another_order(setup):
    manager, client = setup
    payload = request()
    manager.submit(payload, client)
    client.client.order_report.return_value = {"data": [order(leg(), ordSt="complete", fldQty=130)]}
    client.client.positions.return_value = {"data": []}
    result = manager.get(batches.ManagedBroker(client).account, payload.request_id, client)
    assert result["legs"][0]["exit_reconciled"]
    assert result["legs"][0]["status"] == "FILLED"
    assert not stored_leg(manager)["_reserved"]
    client.place_order.assert_called_once()


def test_same_day_close_and_external_reentry_requires_matching_executions(setup):
    manager, client = setup
    manager.submit(request(), client)
    client.client.order_report.return_value = {"data": [order(leg(), ordSt="complete", fldQty=130)]}
    client.client.positions.return_value = {"data": [position(leg(), 65)]}
    rows = [
        order(leg(), nOrdNo="entry-1", trnsTp="B", fldQty=130, flId="1"),
        order(leg(), fldQty=130, flId="2"),
        order(leg(), nOrdNo="entry-2", trnsTp="B", fldQty=65, flId="3"),
    ]
    client.client.trade_report = Mock(return_value={"data": rows[:-1]})
    with pytest.raises(ValueError, match="position confirmation is pending"):
        with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
            pass
    client.client.trade_report.return_value = {"data": rows}
    with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
        pass
    assert not stored_leg(manager)["_reserved"]
    client.place_order.assert_called_once()


def test_partial_cancel_releases_only_confirmed_remaining_position(setup):
    manager, client = setup
    manager.submit(request(), client)
    client.client.order_report.return_value = {"data": [order(leg(), ordSt="cancelled", fldQty=65)]}
    with pytest.raises(ValueError, match="position confirmation is pending"):
        with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
            pass
    client.client.positions.return_value = {"data": [position(leg(), 65)]}
    with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
        pass
    assert stored_leg(manager)["filled_quantity"] == 65
    assert not stored_leg(manager)["_reserved"]


def test_background_reconciles_without_holding_order_lock_during_broker_calls(setup):
    import threading
    manager, client = setup
    manager.submit(request(), client)
    checks = []
    def report():
        def other_thread():
            with batches.batch_order_guard(client, symbol="UNRELATED"):
                checks.append("responsive")
        worker = threading.Thread(target=other_thread)
        worker.start()
        worker.join(timeout=2)
        assert not worker.is_alive(), "Network reads must not hold the order lock"
        return {"data": [order(leg(), ordSt="complete", fldQty=130)]}
    client.client.order_report.side_effect = report
    client.client.positions.return_value = {"data": []}
    manager.reconcile_account(client)
    assert checks == ["responsive"]
    assert not stored_leg(manager)["_reserved"]
    client.place_order.assert_called_once()


def test_background_does_not_query_history_repeatedly_or_release_unknown(setup):
    manager, client = setup
    manager.submit(request(), client)
    client.client.order_history = Mock(return_value={"data": []})
    manager.reconcile_account(client)
    manager.reconcile_account(client)
    client.client.order_history.assert_called_once()
    assert stored_leg(manager)["_reserved"]
    client.place_order.assert_called_once()


def test_saved_terminal_proof_survives_next_day_empty_order_book(setup):
    manager, client = setup
    manager.submit(request(), client)
    client.client.order_report.return_value = {"data": [order(leg(), ordSt="complete", fldQty=130)]}
    # A lagging position keeps the guard, but terminal broker evidence is saved.
    with pytest.raises(ValueError):
        with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
            pass
    with manager.db() as db:
        body = json.loads(db.execute("SELECT body FROM batches").fetchone()[0])
        body["legs"][0]["_terminal_observed_at"] = "2020-11-26T14:33:01+05:30"
        db.execute("UPDATE batches SET body=?", (json.dumps(body),))
    client.client.order_report.return_value = {"data": []}
    with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
        pass
    assert not stored_leg(manager)["_reserved"]


def queue_operator_confirmation(manager, **changes):
    with manager.db() as db:
        body = json.loads(db.execute("SELECT body FROM batches ORDER BY rowid LIMIT 1").fetchone()[0])
        body["legs"][0]["_operator_resolution_pending"] = {
            "order_id": "order-1", "trading_symbol": leg()["trading_symbol"], "quantity": 130,
            "confirmed_status": "CANCELLED_OR_REJECTED", "confirmed_at": "2026-11-30T10:00:00+05:30",
            "source": "explicit_user_confirmation_in_chat", **changes,
        }
        db.execute("UPDATE batches SET body=? WHERE request_id=?", (json.dumps(body), body["request_id"]))


def test_operator_confirmation_recovers_legacy_exit_without_claiming_fill(setup):
    manager, client = setup
    manager.submit(request(), client)
    queue_operator_confirmation(manager)
    client.client.positions.return_value = {"data": []}
    client.client.order_history = Mock(side_effect=AssertionError("Explicit recovery should not wait on unavailable history"))
    manager.reconcile_account(client)
    saved = stored_leg(manager)
    assert not saved["_reserved"]
    assert saved["status"] == "ACKNOWLEDGED"
    assert "_terminal_proof" not in saved and "filled_quantity" not in saved
    assert saved["_operator_resolution"]["confirmed_status"] == "CANCELLED_OR_REJECTED"
    assert saved["resolution_source"] == "user_confirmed_final"
    assert "_operator_resolution_pending" not in saved
    client.client.order_history.assert_not_called()
    client.place_order.assert_called_once()


@pytest.mark.parametrize("condition", ["position", "pending_order", "wrong_confirmation", "managed", "report_failed", "other_account", "inflight"])
def test_operator_recovery_never_bypasses_fresh_checks(setup, monkeypatch, condition):
    manager, client = setup
    manager.submit(request(), client)
    queue_operator_confirmation(manager, **({"order_id": "wrong"} if condition == "wrong_confirmation" else {}))
    client.client.positions.return_value = {"data": []}
    if condition == "position":
        client.client.positions.return_value = {"data": [position(leg(), 65)]}
    if condition == "pending_order":
        client.client.order_report.return_value = {"data": [order(leg(), nOrdNo="another-pending-order")]}
    if condition == "managed":
        @contextmanager
        def active_managed(*args, **kwargs):
            raise ValueError("Contract is actively managed")
            yield
        monkeypatch.setattr(batches, "manual_order_guard", active_managed)
    if condition == "report_failed":
        client.client.positions.return_value = {"Error": "network unavailable"}
    if condition == "other_account":
        client.config["ucc"] = "different-account"
    if condition == "inflight":
        with manager.db() as db:
            body = json.loads(db.execute("SELECT body FROM batches").fetchone()[0])
            body["state"] = "SUBMITTING"
            db.execute("UPDATE batches SET body=?", (json.dumps(body),))
    manager.reconcile_account(client)
    assert stored_leg(manager)["_reserved"]
    client.place_order.assert_called_once()


def test_operator_recovery_runs_on_next_guard_after_restart(setup, monkeypatch):
    manager, client = setup
    manager.submit(request(), client)
    queue_operator_confirmation(manager)
    client.client.positions.return_value = {"data": []}
    restored = batches.BatchManager(manager.path, current_client=lambda: client)
    monkeypatch.setattr(batches, "_manager", restored)
    with batches.batch_order_guard(client, symbol=leg()["trading_symbol"]):
        pass
    assert not stored_leg(manager)["_reserved"]
    client.place_order.assert_called_once()
