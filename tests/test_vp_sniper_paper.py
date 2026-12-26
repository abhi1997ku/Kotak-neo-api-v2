from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
from playwright.sync_api import TimeoutError as BrowserTimeout

from backend.supertrend_paper import Journal
from backend.supertrend_options import resolve_option
from backend import vp_sniper_paper
from backend.vp_sniper_paper import BrowserReader, IST, Portfolio, Signal, URL, parse_card


def test_vp_detail_timestamps_not_page_refresh_clock():
    signal = parse_card(
        "NIFTY 50\nNIFTY1!\nBUY\nActive Signal\nActive Since: Dec 18, 2026 - 02:31 PM\n"
        "Entry Price\n25837\nStop Loss (SL)\n25764.1223\nLast Updated at: Dec 18, 2026 - 03:12 PM",
        "NIFTY",
    )
    assert signal == Signal("BUY", True, datetime(2026, 12, 18, 14, 31, tzinfo=IST), 25837, 25764.1223)
    exit_signal = parse_card(
        "BANKNIFTY\nBANKNIFTY1!\nBUY\nTrade Exited\nExited: Dec 18, 2026 - 01:28 PM\n"
        "Entry Price\n64111\nExit Price\n63801",
        "BANKNIFTY",
    )
    assert not exit_signal.active and exit_signal.at.hour == 13


def test_browser_reuses_the_signed_in_tab_and_leaves_login_alone():
    page = Mock(url=URL)
    page.is_closed.return_value = False
    page.locator.return_value.count.return_value = 1
    page.get_by_role.return_value.count.return_value = 1
    page.goto.side_effect = lambda url, **_: setattr(page, "url", url)
    reader = BrowserReader.__new__(BrowserReader)
    reader.context = Mock(pages=[page])
    reader.page = page

    for index, heading in (("NIFTY", "NIFTY 50"), ("BANKNIFTY", "BANKNIFTY")):
        page.locator.return_value.inner_text.return_value = (
            f"{heading}\n{index}1!\nBUY\nActive Signal\nActive Since: Dec 18, 2026 - 02:31 PM\n"
            "Entry Price\n25837\nStop Loss (SL)\n25764.1223"
        )
        assert reader.read(index).side == "BUY"
        assert page.url == f"{URL}/{index.lower()}"
    page.url = "https://www.vpfinancials.in/login"
    reader.show_overview()
    reader.show_overview()
    assert page.goto.call_count == 2
    assert page.bring_to_front.call_count == 2
    reader.context.new_page.assert_not_called()


def test_reader_observes_manual_navigation_before_testing_cached_url():
    page = Mock(url="https://www.vpfinancials.in/login")
    page.is_closed.return_value = False
    page.get_by_role.return_value.count.return_value = 1
    page.locator.return_value.inner_text.return_value = (
        "NIFTY 50\nNIFTY1!\nBUY\nActive Signal\nActive Since: Dec 18, 2026 - 02:31 PM\n"
        "Entry Price\n25837\nStop Loss (SL)\n25764.1223"
    )

    def pump_browser_events():
        page.url = f"{URL}/nifty"
        return 1

    page.locator.return_value.count.side_effect = pump_browser_events
    reader = BrowserReader.__new__(BrowserReader)
    reader.context = Mock(pages=[page])
    reader.page = page
    assert reader.read("NIFTY").side == "BUY"
    page.goto.assert_not_called()


def test_local_credentials_submit_once_and_only_on_exact_vp_login(tmp_path, monkeypatch):
    config = tmp_path / ".env"
    config.write_text("VP_FINANCIALS_EMAIL=fixture@example.invalid\nVP_FINANCIALS_PASSWORD='demo$only'\n")
    monkeypatch.setattr("backend.vp_sniper_reader.ENV_FILE", config)
    page = Mock(url="https://vpfinancials.in/login")
    page.is_closed.return_value = False
    form = page.locator.return_value.filter.return_value
    form.count.return_value = 1
    field = form.locator.return_value
    field.count.return_value = 1
    field.input_value.return_value = ""
    button = form.get_by_role.return_value
    button.count.return_value = 1
    reader = BrowserReader.__new__(BrowserReader)
    reader.context = Mock(pages=[page])
    reader.page = page
    reader.attempted_credentials = None
    reader.last_login_attempt = None

    reader.maybe_sign_in()
    button.click.assert_not_called()
    page.url = "https://www.vpfinancials.in/login"
    form.evaluate.return_value = False
    reader.maybe_sign_in()
    field.fill.assert_not_called()
    form.evaluate.return_value = True
    reader.maybe_sign_in()
    reader.maybe_sign_in()
    button.click.assert_called_once_with(timeout=8000)
    field.select_option.assert_called_once_with("stock", timeout=3000)
    assert [call.args[0] for call in field.fill.call_args_list] == ["fixture@example.invalid", "demo$only"]


@pytest.mark.parametrize("outcome", ["recovered", "failed", "login"])
def test_detail_read_retries_once_in_same_tab(outcome):
    page = Mock(url=f"{URL}/nifty")
    page.is_closed.return_value = False
    heading = page.get_by_role.return_value
    heading.count.return_value = 1
    page.locator.return_value.inner_text.return_value = (
        "NIFTY 50\nNIFTY1!\nBUY\nActive Signal\nActive Since: Dec 18, 2026 - 02:31 PM\n"
        "Entry Price\n25837\nStop Loss (SL)\n25764.1223"
    )
    if outcome == "login":
        def redirected(**_):
            page.url = "https://www.vpfinancials.in/login"
            raise BrowserTimeout("Redirected during read")
        heading.wait_for.side_effect = redirected
    else:
        heading.wait_for.side_effect = [
            BrowserTimeout("First detail read timed out"),
            None if outcome == "recovered" else BrowserTimeout("Second detail read timed out"),
        ]
    reader = BrowserReader.__new__(BrowserReader)
    reader.context = Mock(pages=[page])
    reader.page = page
    if outcome == "recovered":
        assert reader.read("NIFTY").side == "BUY"
    else:
        with pytest.raises(BrowserTimeout):
            reader.read("NIFTY")
    assert heading.wait_for.call_count == (1 if outcome == "login" else 2)
    reader.context.new_page.assert_not_called()


def test_banknifty_expiry_day_entry_selects_next_monthly_expiry():
    rows = [
        dict(EXCH="NSE", INSTRUMENT_NAME="OPTIDX", UNDERLYING_SCRIP_NAME="BANKNIFTY",
             OPTION_TYPE="CE", EXPIRY_DATE=expiry, STRIKE_PRICE=strike,
             SECURITY_ID=str(i + 1), TRADING_SYMBOL=f"BANKNIFTY-{expiry}-{strike}", LOT_UNITS=30)
        for expiry in ("12/29/2026 15:30", "01/05/2027 15:30", "01/25/2027 15:30")
        for i, strike in enumerate(range(63500, 64000, 100))
    ]
    option = resolve_option(rows, "BANKNIFTY", "CE", 64000, datetime(2026, 12, 29, 10, tzinfo=IST),
                            lots=1, itm_offset=5, monthly_only=True, skip_same_day=True)
    assert (option["expiry"], option["strike"], option["quantity"]) == ("2027-01-25", 63500, 30)


def test_overnight_restart_sl_changes_exit_and_expiry_roll(tmp_path):
    now = datetime(2026, 12, 21, 10, tzinfo=IST)
    fills = []
    journal = Journal(tmp_path / "paper.sqlite")
    rows = [
        dict(EXCH="NSE", INSTRUMENT_NAME="OPTIDX", UNDERLYING_SCRIP_NAME="NIFTY",
             OPTION_TYPE="PE", EXPIRY_DATE=f"12/{day}/2026 15:30", STRIKE_PRICE=strike,
             SECURITY_ID=str(day * 100 + i), TRADING_SYMBOL=f"NIFTY-{day}-{strike}-PE", LOT_UNITS=65)
        for day in (22, 29) for i, strike in enumerate(range(26050, 26400, 50))
    ]

    def portfolio():
        engine = Portfolio(journal, clock=lambda: now, spot=lambda *_: 26000, instruments=lambda _: rows)

        def fill(contract, action):
            fills.append((action, contract["expiry"], contract["strike"], contract["option_type"]))
            return {"price": 100, "quantity": 65}

        engine.fill = fill
        return engine

    engine = portfolio()
    engine.cycle("NIFTY", Signal("SELL", True, now, 26020, 26120))
    assert not fills  # The signal already present at startup is only baselined.
    now += timedelta(minutes=1)
    active = Signal("SELL", True, now, 26010, 26110)
    engine.cycle("NIFTY", active)
    assert fills == [("BUY", "2026-12-22", 26250, "PE")]

    now = datetime(2026, 12, 22, 14, 59, tzinfo=IST)
    engine = portfolio()
    updated_sl = Signal("SELL", True, active.at, active.entry, 26080)
    engine.cycle("NIFTY", updated_sl)
    assert len(fills) == 1
    item = engine.state["symbols"]["NIFTY"]
    assert item["signal"]["stop"] == 26080
    assert item["reader_ok"] and item["last_verified_at"] == now.isoformat()
    engine.cycle("BANKNIFTY", error="VP tab unavailable")
    assert item["reader_ok"]  # A failure for one index does not invalidate the other.
    now += timedelta(minutes=1)
    engine.cycle("NIFTY", error="Data delayed")
    assert not item["reader_ok"] and item["last_verified_at"] == (now - timedelta(minutes=1)).isoformat()
    assert fills[-1] == ("SELL", "2026-12-22", 26250, "PE")

    engine = portfolio()
    engine.cycle("NIFTY", updated_sl)
    assert fills[-1] == ("BUY", "2026-12-29", 26250, "PE")
    item = engine.state["symbols"]["NIFTY"]
    assert item["reader_ok"]
    now += timedelta(minutes=1)
    engine.cycle("NIFTY", Signal("BUY", True, now, 26110, 26000))
    assert item["position_alert"].startswith("Possible missed exit")
    assert len(fills) == 3
    engine = portfolio()
    assert engine.state["symbols"]["NIFTY"]["position_alert"].startswith("Possible missed exit")
    now += timedelta(minutes=1)
    engine.cycle("NIFTY", Signal("SELL", False, now, active.entry, None))
    assert fills[-1] == ("SELL", "2026-12-29", 26250, "PE")
    assert [trade["exit_reason"] for trade in engine.state["trades"]] == ["EXPIRY_ROLL", "VP_SIGNAL_EXIT"]
    assert "position_alert" not in engine.state["symbols"]["NIFTY"]
