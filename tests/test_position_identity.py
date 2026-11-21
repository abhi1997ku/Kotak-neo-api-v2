from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend.kotak_client import KotakClient, KotakClientError


def positions(*rows):
    client = KotakClient.__new__(KotakClient)
    client.ensure_logged_in = Mock()
    client.client = SimpleNamespace(positions=Mock(return_value={"data": list(rows)}))
    client._load_scrip_master = Mock(return_value=[])
    return client.get_positions()["positions"]


def row(**values):
    return {"trdSym": "NIFTY26NOV25000CE", "tok": "123", "exSeg": "nse_fo",
            "prod": "NRML", "lotSz": "65", "avgPrc": "150", **values}


@pytest.mark.parametrize("buy,sell,expected_lots,expected_units", [
    (130, 0, 2, 130), (0, 130, -2, -130), (65, 130, -1, -65),
])
def test_component_positions_preserve_signed_whole_lots(buy, sell, expected_lots, expected_units):
    result = positions(row(cfBuyQty="0", flBuyQty=str(buy), cfSellQty="0", flSellQty=str(sell)))
    assert len(result) == 1
    assert result[0]["qty"] == expected_lots
    assert result[0]["order_quantity"] == expected_units
    assert result[0]["avg_price"] == 150


def test_same_contract_products_remain_separate_even_when_net_would_be_flat():
    result = positions(row(prod="NRML", netQty="130"), row(prod="MIS", netQty="-130"))
    assert {(p["product"], p["order_quantity"]) for p in result} == {("NRML", 130), ("MIS", -130)}


def test_same_symbol_on_different_exchanges_remains_separate():
    result = positions(row(exSeg="nse_fo", netQty="65"), row(exSeg="bse_fo", tok="456", netQty="-65"))
    assert {(p["exchange_segment"], p["instrument_token"], p["order_quantity"]) for p in result} == {
        ("nse_fo", "123", 65), ("bse_fo", "456", -65),
    }


@pytest.mark.parametrize("buy,sell,expected_units", [(20, 0, 20), (0, 20, -20)])
def test_partial_lot_is_not_dropped(buy, sell, expected_units):
    result = positions(row(flBuyQty=str(buy), flSellQty=str(sell)))
    assert len(result) == 1
    assert result[0]["qty"] == pytest.approx(expected_units / 65)
    assert result[0]["order_quantity"] == expected_units


@pytest.mark.parametrize("side,expected", [("B", 130), ("S", -130), ("BUY", 130), ("SELL", -130)])
def test_fill_shaped_nonzero_quantity_uses_side(side, expected):
    result = positions(row(qty="130", trnsTp=side))
    assert result[0]["qty"] == expected
    assert result[0]["order_quantity"] == expected


def test_executed_fill_quantity_takes_precedence_over_submitted_quantity():
    result = positions(row(qty="130", fldQty="20", trnsTp="S"))
    assert result[0]["order_quantity"] == -20


@pytest.mark.parametrize("net,side", [(130, "S"), (-130, "B"), (0, "S")])
def test_explicit_net_quantity_is_not_resigned_by_last_trade_side(net, side):
    result = positions(row(netQty=str(net), qty="65", fldQty="65", trnsTp=side))
    assert [p["order_quantity"] for p in result] == ([net] if net else [])


def test_fills_net_by_full_position_identity():
    result = positions(row(qty="130", trnsTp="B"), row(qty="65", trnsTp="S"),
                       row(prod="MIS", qty="65", trnsTp="S"))
    assert {(p["product"], p["order_quantity"]) for p in result} == {("NRML", 65), ("MIS", -65)}


def test_partial_fills_cancel_exactly_using_units():
    assert positions(row(flBuyQty="13"), row(flBuyQty="52"), row(flSellQty="65")) == []


def test_mixed_shapes_aggregate_units_not_lots():
    result = positions(row(flBuyQty="130"), row(qty="65", trnsTp="S"))
    assert result[0]["order_quantity"] == 65
    assert result[0]["qty"] == 65


def test_unsigned_fill_without_side_fails_instead_of_guessing_buy():
    with pytest.raises(KotakClientError, match="Cannot determine the side"):
        positions(row(fldQty="65"))


def test_conflicting_tokens_for_same_identity_are_rejected():
    with pytest.raises(KotakClientError, match="Conflicting instrument tokens"):
        positions(row(netQty="65"), row(netQty="65", tok="456"))
