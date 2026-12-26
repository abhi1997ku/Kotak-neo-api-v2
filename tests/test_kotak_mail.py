from unittest.mock import Mock

from backend import kotak_mail as mail


def test_broker_result_and_mail_retry_are_independent(tmp_path, monkeypatch):
    monkeypatch.setattr(mail, "PATH", tmp_path / "mail.sqlite")
    monkeypatch.setattr(mail, "enabled", True)
    result = {"stat": "Not_Ok", "rejRsn": "Insufficient margin", "errMsg": "Rejected"}
    place = Mock(return_value=result)
    assert mail.broker_action(place, "Place order", trading_symbol="NIFTY") is result
    smtp = Mock(side_effect=[OSError("offline"), None])
    monkeypatch.setattr("backend.vp_sniper_live.send_alert", smtp)
    assert mail.deliver()
    from contextlib import closing
    with closing(mail.connect()) as db, db:
        attempts, due = db.execute("SELECT attempts,due FROM mail").fetchone()
        assert attempts == 1 and due > 0
        db.execute("UPDATE mail SET due=0")
    assert mail.deliver()
    assert not mail.deliver()
    assert "Insufficient margin" in smtp.call_args.args[0]
    assert smtp.call_args.kwargs["subject"].startswith("VP Sniper")
    place.assert_called_once()


def test_reports_deduplicate_fills_cancellations_and_recurring_outages(tmp_path, monkeypatch):
    monkeypatch.setattr(mail, "PATH", tmp_path / "mail.sqlite")
    monkeypatch.setattr(mail, "enabled", True)
    manager = Mock()
    client = manager.get_client.return_value
    client.config = {"ucc":"test"}
    manager.status.return_value = {"session_health":"active"}
    monkeypatch.setattr("backend.session_manager.get_session_manager", lambda: manager)
    monkeypatch.setattr("backend.managed_live_service.get_live_service", lambda: Mock(
        price_state="idle", order_state="idle", error=""))
    order = dict(order_id="1",symbol="NIFTY",side="BUY",status="OPEN",qty=50,
                 filled_qty=10,average_fill_price=12,reason="")
    client.get_order_book.return_value = {"orders":[order]}
    client.get_trade_book.return_value = {"trades":[dict(order_id="1",trade_id="7",timestamp="10:05",
                                                    side="BUY",symbol="NIFTY",qty=10,price=12)]}
    mail.poll()
    order["status"] = "CANCELLED"
    mail.poll()
    mail.poll()
    client.get_order_book.side_effect = OSError()
    mail.poll()
    mail.poll()
    from contextlib import closing
    with closing(mail.connect()) as db:
        titles = [x[0] for x in db.execute("SELECT title FROM mail")]
    assert titles == ["Order OPEN","Trade executed","Order CANCELLED","Trading issue"]

def test_vp_feed_incidents_and_each_observed_trailing_stop(tmp_path, monkeypatch):
    from contextlib import closing
    from datetime import datetime, timedelta
    from time import monotonic
    from backend.vp_sniper_feed import LiveFeed
    from backend.vp_sniper_reader import IST, Signal
    monkeypatch.setattr(mail, "enabled", True)
    monkeypatch.setattr(mail, "PATH", tmp_path / "alerts.sqlite")
    live = LiveFeed()
    at = datetime.now(IST)
    for index in ("BANKNIFTY", "NIFTY"):
        live.record(index, Signal("BUY", True, at, 100, 90))
    live.record("NIFTY", error="Login required")
    live.record("NIFTY", error="Connection lost")
    live = LiveFeed()  # preserve both the incident and SL baseline on restart
    for stop in (92, 92, 95, 92):
        live.record("NIFTY", Signal("BUY", True, at, 100, stop))
    live.record("NIFTY", Signal("SELL", True, at + timedelta(minutes=2), 98, 102))
    live.record("NIFTY", Signal("SELL", False, at + timedelta(minutes=4), 98, None))
    live.started_at = monotonic()-60
    live.items["NIFTY"]["verified_at"] = (at-timedelta(minutes=1)).isoformat()
    live.check_freshness()
    live.check_freshness()
    with closing(mail.connect()) as db:
        alerts = db.execute("SELECT title,body FROM mail ORDER BY rowid").fetchall()
    titles = [title for title,_ in alerts]
    assert titles.count("NIFTY VP feed unavailable") == 2
    assert titles.count("NIFTY trailing SL changed") == 3
    assert "90.0 -> 92" in alerts[1][1]
