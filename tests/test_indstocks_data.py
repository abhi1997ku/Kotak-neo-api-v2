"""Data-only boundaries and provider failure handling without network access."""
from unittest.mock import Mock
from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest
import requests

from backend.indstocks_data import INDstocksData, INDstocksError


def test_observed_double_encoded_stream():
    import json
    from backend.indstocks_data import decode_stream_event
    event = {"mode": "quote", "instrument": "48699", "data": {"close": 55930}}
    assert decode_stream_event(json.dumps(json.dumps(event))) == event
    assert decode_stream_event(json.dumps(event)) == event


def test_observed_nested_depth_and_invalid_spread():
    from backend.indstocks_data import best_bid_ask
    levels = [{"buy": {"price": "1,234.50"}, "sell": {"price": "1,235"}}]
    quote = {"market_depth": {"NFO_123": {"depth": levels}}}
    result = best_bid_ask("NFO_123", quote)
    assert result["bid"] == 1234.5 and result["ask"] == 1235
    assert result["timestamp_verified"] is False
    levels[0]["buy"]["price"] = "1,240"
    assert not best_bid_ask("NFO_123", quote)["depth_valid"]
    assert not best_bid_ask("NFO_123", {})["depth_valid"]


@pytest.fixture
def transport(monkeypatch, tmp_path):
    # A user can rotate .env while tests run. Never let a real token replace
    # this fixture's fake token or enter mock-call assertion output.
    monkeypatch.setattr("backend.indstocks_data._TOKEN_FILE", tmp_path / "absent.env")
    monkeypatch.setattr("backend.indstocks_data._TOKEN_MTIME", None)
    monkeypatch.setenv("INDSTOCKS_ACCESS_TOKEN", "secret-test-token")
    response = Mock(status_code=200)
    response.json.return_value = {"status": "success", "data": {"NFO_123": {"live_price": 100}}}
    get = Mock(return_value=response)
    session = Mock(get=get)
    return INDstocksData(session_factory=lambda: session), get, response


def test_quotes_are_read_only_and_do_not_invent_exchange_time(transport):
    client, get, _ = transport
    result = client.quotes(["NFO_123", "NFO_456"])
    assert result["timestamp_verified"] is False
    assert result["missing_codes"] == ["NFO_456"]
    assert get.call_args.args == ("https://api.indstocks.com/market/quotes/full",)
    assert get.call_args.kwargs["allow_redirects"] is False
    assert get.call_args.kwargs["headers"] == {"Authorization": "secret-test-token"}
    assert get.call_args.kwargs["timeout"] == (3, 3)
    assert set(result['request_timing']) == {'queue_seconds', 'rate_limit_seconds', 'http_seconds',
                                            'decode_seconds', 'total_seconds'}
    assert all(value >= 0 for value in result['request_timing'].values())


def test_order_paths_blocked_before_network(transport):
    client, get, _ = transport
    with pytest.raises(ValueError):
        client._get("/order")
    get.assert_not_called()


@pytest.mark.parametrize("status", [302, 401, 403, 429, 500])
def test_http_errors_redacted(transport, status):
    client, _, response = transport
    response.status_code = status
    with pytest.raises(INDstocksError) as error:
        client.check_connection()
    assert "secret-test-token" not in str(error.value)


def test_network_error_redacted(transport):
    client, get, _ = transport
    get.side_effect = requests.ConnectionError("secret-test-token")
    with pytest.raises(INDstocksError, match="network"):
        client.check_connection()


def test_missing_token_no_network(transport, monkeypatch):
    client, get, _ = transport
    monkeypatch.delenv("INDSTOCKS_ACCESS_TOKEN")
    with pytest.raises(INDstocksError, match="Set INDSTOCKS"):
        client.check_connection()
    get.assert_not_called()


def test_profile_not_exposed(transport):
    client, _, response = transport
    response.json.return_value = {"status": "success", "data": {"email": "private", "is_nse_fno_onboarded": True}}
    result = client.check_connection()
    assert "private" not in str(result)
    assert result["orders_enabled"] is False
    assert result["market_data_verified"] is False


def test_expired_history_keeps_contract_and_timestamp_units(transport):
    client, get, response = transport
    response.json.return_value = {"success": True, "data": {}}
    result = client.history(["BANKNIFTY26OCT2755000CE"], 1000, 61000, expired=True)
    assert get.call_args.kwargs["params"]["trading-symbols"] == "BANKNIFTY26OCT2755000CE"
    assert get.call_args.kwargs["params"]["start_time"] == 1000
    assert result["timestamp_label"] == "candle_open"
    assert result["missing_codes"] == ["BANKNIFTY26OCT2755000CE"]
    assert get.call_args.kwargs['timeout'] == (5, 15)


def test_oversized_history_rejected_before_network(transport):
    client, get, _ = transport
    with pytest.raises(ValueError):
        client.history(["NFO_123"], 0, 8 * 86400000)
    get.assert_not_called()


@pytest.mark.parametrize("payload", [{}, [], {"success": False, "data": {}}, {"status": "success", "data": None}])
def test_invalid_payload_fails_closed(transport, payload):
    client, _, response = transport
    response.json.return_value = payload
    with pytest.raises(INDstocksError):
        client.check_connection()


def test_session_reused_on_one_thread_and_separate_across_threads(transport):
    _, _, response = transport  # Isolates the fake token from the real .env.
    created = []
    factory_lock = threading.Lock()
    def factory():
        session = Mock()
        session.get.return_value = response
        with factory_lock:
            created.append((threading.get_ident(), session))
        return session
    client = INDstocksData(session_factory=factory, min_request_spacing=0)
    client.quotes(['NFO_123'])
    client.quotes(['NFO_123'])
    assert len(created) == 1 and created[0][1].get.call_count == 2
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(client.quotes, ['NFO_123']).result(timeout=2)
        pool.submit(client.quotes, ['NFO_123']).result(timeout=2)
    assert len(created) == 2
    assert created[0][0] != created[1][0]
    assert created[1][1].get.call_count == 2


def test_slow_history_http_does_not_hold_quote_request_lock(transport):
    _, _, response = transport
    history_started, release_history, quote_called = threading.Event(), threading.Event(), threading.Event()
    admissions = []
    def get(url, **kwargs):
        admissions.append((url.rsplit('/', 1)[-1], time.monotonic()))
        if '/historical/' in url:
            history_started.set()
            assert release_history.wait(2)
        else:
            quote_called.set()
        return response
    client = INDstocksData(session_factory=lambda: Mock(get=get), min_request_spacing=.025)
    with ThreadPoolExecutor(max_workers=2) as pool:
        history = pool.submit(client.history, ['NFO_123'], 1000, 61000)
        assert history_started.wait(1)
        quote = pool.submit(client.quotes, ['NFO_123'])
        try:
            assert quote_called.wait(1), 'Quote waited for in-flight history HTTP'
            result = quote.result(timeout=1)
            assert not history.done()
            assert admissions[1][1] - admissions[0][1] >= .024
            assert result['request_timing']['http_seconds'] < .1
            assert result['request_timing']['rate_limit_seconds'] > 0
        finally:
            release_history.set()
        history.result(timeout=1)


def test_queued_quote_has_priority_and_shares_spacing_with_history(transport):
    _, _, response = transport
    order = []
    def get(url, **kwargs):
        order.append(('quote' if '/quotes/' in url else 'history', time.monotonic()))
        return response
    client = INDstocksData(session_factory=lambda: Mock(get=get), min_request_spacing=.025)
    # Reserve a future initial slot so both requests are queued deterministically.
    client._last_request = time.monotonic() + .06
    with ThreadPoolExecutor(max_workers=2) as pool:
        history = pool.submit(client.history, ['NFO_123'], 1000, 61000)
        with client._condition:
            assert client._condition.wait_for(lambda: len(client._waiting) == 1, timeout=1)
        quote = pool.submit(client.quotes, ['NFO_123'])
        quote_result = quote.result(timeout=1)
        history.result(timeout=1)
    assert [name for name, _ in order] == ['quote', 'history']
    assert order[1][1] - order[0][1] >= .024
    assert quote_result['request_timing']['rate_limit_seconds'] > 0


def test_timing_separates_local_spacing_http_and_decode(transport):
    client, get, response = transport
    client._spacing = .03
    client._last_request = time.monotonic()
    def network(*args, **kwargs):
        time.sleep(.02)
        return response
    def decode():
        time.sleep(.01)
        return {'success': True, 'data': {'NFO_123': {}}}
    get.side_effect = network
    response.json.side_effect = decode
    timing = client.quotes(['NFO_123'])['request_timing']
    assert timing['rate_limit_seconds'] >= .02
    assert timing['http_seconds'] >= .019
    assert timing['decode_seconds'] >= .009
    assert timing['total_seconds'] >= sum(timing[key] for key in ('queue_seconds', 'rate_limit_seconds', 'http_seconds', 'decode_seconds'))
    response.close.assert_called_once()


def test_errors_include_numeric_redacted_timing_and_do_not_retry(transport):
    client, get, _ = transport
    get.side_effect = requests.Timeout('Authorization: secret-test-token; account-id private')
    with pytest.raises(INDstocksError) as caught:
        client.quotes(['NFO_123'])
    assert get.call_count == 1
    error = caught.value
    assert error.request_timing['http_seconds'] >= 0
    assert error.request_timing['total_seconds'] >= error.request_timing['http_seconds']
    assert all(isinstance(value, float) for value in error.request_timing.values())
    assert 'secret-test-token' not in str(error) + repr(error.__dict__)
    assert 'private' not in str(error) + repr(error.__dict__)


def test_thread_local_timing_is_not_overwritten_by_another_request(transport):
    _, _, response = transport
    slow_entered, slow_release = threading.Event(), threading.Event()
    def get(url, **kwargs):
        if kwargs['params']['scrip-codes'] == 'NFO_456':
            slow_entered.set()
            assert slow_release.wait(2)
        return response
    client = INDstocksData(session_factory=lambda: Mock(get=get), min_request_spacing=0)
    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(client.quotes, ['NFO_456'])
        assert slow_entered.wait(1)
        fast = pool.submit(client.quotes, ['NFO_123']).result(timeout=1)
        fast_timing = dict(fast['request_timing'])
        slow_release.set()
        slow_result = slow.result(timeout=1)
    assert fast['request_timing'] == fast_timing
    assert slow_result['request_timing']['http_seconds'] > fast_timing['http_seconds']
