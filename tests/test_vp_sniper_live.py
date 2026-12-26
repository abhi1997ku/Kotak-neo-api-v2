from datetime import datetime
from unittest.mock import Mock

import pytest

from backend import vp_sniper_live as vp


@pytest.mark.parametrize("index,ask,blocked", [
    ("NIFTY","110.05",False), ("NIFTY","110.10",True),
    ("BANKNIFTY","120.05",False), ("BANKNIFTY","120.10",True),
])
def test_spread_boundary(index, ask, blocked):
    client = Mock()
    client.get_quotes.return_value = {"quotes":[{"instrument_token":"123","bid":"100.05","ask":ask}]}
    assert bool(vp.spread_check(client,index,{"instrument_token":"123"})) == blocked


@pytest.mark.parametrize("side", ["B","S"])
@pytest.mark.parametrize("wide", [True,False])
def test_automatic_order_and_withheld_notification(monkeypatch,side,wide):
    t = datetime(2026,12,22,10,tzinfo=vp.IST)
    key = [t.isoformat(),"BUY",25000]
    sig = dict(at=key[0],side=key[1],entry=key[2],active=side=="B")
    c = dict(symbol="TESTCE",instrument_token="123",quantity=50,expiry="2026-12-29",
             exchange_segment="nse_fo",product="NRML")
    s = dict(enabled=True,seen=["old"],signal=key)
    if side=="S":
        s["position"] = c
    broker = Mock()
    broker.position.return_value = 50 if side=="S" else 0
    broker.orders.return_value = []
    broker.client.get_quotes.return_value = {"quotes":[dict(instrument_token="123",bid=100,ask=111 if wide else 110)]}
    mail = Mock()
    monkeypatch.setattr(vp,"now",lambda:t)
    monkeypatch.setattr(vp,"read_signal",lambda index:sig)
    monkeypatch.setattr(vp,"contract_for",lambda *args:c)
    monkeypatch.setattr(vp,"send_alert",mail)
    from contextlib import nullcontext
    monkeypatch.setattr(vp,"manual_order_guard",lambda *args,**kwargs:nullcontext())
    for _ in range(2):
        vp.cycle(broker,"NIFTY",s,lambda:None)
    place = broker.client.client.place_order
    if wide:
        place.assert_not_called()
        mail.assert_called_once()
        assert bool(s.get("position")) == (side=="S")
    else:
        place.assert_called_once()
        assert place.call_args.kwargs["order_type"] == "MKT"
        assert place.call_args.kwargs["transaction_type"] == side
        mail.assert_not_called()

def test_attach_existing_position_without_buy_then_exit(monkeypatch, tmp_path):
    t = datetime(2026,12,22,10,tzinfo=vp.IST)
    sig = dict(at=t.isoformat(), side="BUY", entry=25000, active=True)
    broker = Mock(account="account")
    broker.client.get_positions.return_value = {"positions":[dict(instrument_token="123",symbol="TESTCE",
        exchange_segment="nse_fo",product="NRML",order_quantity=50)]}
    broker.client._load_scrip_master.return_value = [dict(pSymbol="123",pTrdSymbol="TESTCE",
        pSymbolName="NIFTY",pOptionType="CE",lLotSize="50")]
    broker.position.return_value = 50
    broker.orders.return_value = []
    monkeypatch.setattr(vp,"DATA",tmp_path)
    monkeypatch.setattr(vp,"now",lambda:t)
    monkeypatch.setattr(vp,"_nse_fo_row_expiry",lambda row:datetime(2026,12,29))
    monkeypatch.setattr(vp,"read_signal",lambda index:sig)
    monkeypatch.setattr(vp,"broker_session",lambda:broker)
    from contextlib import nullcontext
    monkeypatch.setattr(vp,"manual_order_guard",lambda *args,**kw:nullcontext())
    monkeypatch.setattr("backend.batch_orders.batch_order_guard",lambda *args,**kw:nullcontext())
    options = vp.attach_options("NIFTY")
    request = dict(account=broker.account, signal=options["signal"], position=options["positions"][0])
    with pytest.raises(vp.HTTPException):
        vp.attach("NIFTY",dict(request,signal=[]),"vp-live")
    s = vp.attach("NIFTY",request,"vp-live")
    with pytest.raises(vp.HTTPException):
        vp.attach("NIFTY",request,"vp-live")
    assert s["enabled"] and s["attached_only"] and s["position"]["quantity"] == 50
    vp.cycle(broker,"NIFTY",s,lambda:None)
    broker.client.client.place_order.assert_not_called()
    sig["active"] = False
    broker.client.get_quotes.return_value = {"quotes":[dict(instrument_token="123",bid=100,ask=105)]}
    vp.cycle(broker,"NIFTY",s,lambda:None)
    assert broker.client.client.place_order.call_args.kwargs["transaction_type"] == "S"
    broker.orders.return_value = [dict(tag=s["order"]["tag"],status="complete",id="1",filled=50,symbol="TESTCE")]
    vp.reconcile(broker,s)
    assert not s["enabled"] and "position" not in s

def test_lots_persist_and_lock_even_if_paused(monkeypatch, tmp_path):
    monkeypatch.setattr(vp, "DATA", tmp_path)
    monkeypatch.setattr(vp, "broker_session", lambda: Mock(account="account"))
    assert vp.set_lots("NIFTY", {"lots":3}, "vp-live")["lots"] == 3
    assert vp.snapshot()["NIFTY"]["lots"] == 3
    for field, value in (("position", {"quantity":150}), ("order", {"tag":"pending"}),
                         ("roll_date", vp.now().date().isoformat())):
        vp.update("account", "NIFTY", lambda s,save:s.update({field:value}))
        with pytest.raises(vp.HTTPException) as error:
            vp.set_lots("NIFTY", {"lots":2}, "vp-live")
        assert error.value.status_code == 409
        vp.update("account", "NIFTY", lambda s,save:s.pop(field))
    assert vp.set_lots("NIFTY", {"lots":2}, "vp-live")["lots"] == 2
    for invalid in (True, 0, -1, 1.5):
        with pytest.raises(vp.HTTPException):
            vp.set_lots("NIFTY", {"lots":invalid}, "vp-live")

def test_live_feed_never_trades_on_stale_or_failed_reads(monkeypatch):
    from backend.vp_sniper_feed import LiveFeed
    from backend.vp_sniper_reader import Signal
    from datetime import timedelta
    feed = LiveFeed()
    monkeypatch.setattr(vp, "feed", feed)
    assert vp.read_signal("NIFTY") is None
    feed.record("NIFTY", Signal("BUY", True, vp.now(), 25000, 24900))
    assert vp.read_signal("NIFTY")["side"] == "BUY"
    feed.record("NIFTY", error="VP login is open")
    assert vp.read_signal("NIFTY") is None
    assert feed.status("NIFTY")["signal"]["side"] == "BUY"
    feed.record("BANKNIFTY", Signal("SELL", False, vp.now(), 62000, None))
    feed.items["BANKNIFTY"]["verified_at"] = (vp.now()-timedelta(minutes=1)).isoformat()
    assert vp.read_signal("BANKNIFTY") is None
    assert feed.status("BANKNIFTY")["status"] == "VP signal stale"

def test_persistent_ledger_tracks_partial_exit_without_double_counting(tmp_path, monkeypatch):
    import sqlite3
    from backend import vp_trade_ledger
    monkeypatch.setattr(vp, "DATA", tmp_path)
    c = dict(symbol="TEST", instrument_token="1", exchange_segment="nse_fo", quantity=60, entry_price=100)
    def open_position(s, save):
        s.update(position=c, signal=["stamp","BUY",25000])
    vp.update("account","NIFTY",open_position)
    broker = Mock()
    for tag, filled, price, qty in (("one",30,120,60),("two",30,110,30)):
        vp.update("account","NIFTY",lambda s,save:s.update(order=dict(
            tag=tag,side="S",contract=dict(c,quantity=qty))))
        broker.orders.return_value = [dict(tag=tag,id=tag,status="cancelled" if filled<qty else "complete",
                                           filled=filled,symbol="TEST",average=price)]
        vp.update("account","NIFTY",lambda s,save:vp.reconcile(broker,s))
    vp.update("account","NIFTY",lambda s,save:None)
    with sqlite3.connect(vp.DATA/"vp_live.sqlite") as db:
        rows = vp_trade_ledger.rows(db,"account")
        assert len(rows)==1 and rows[0]["remaining"]==0
        assert rows[0]["exit_price"]==115 and rows[0]["realized"]==900
        assert not vp_trade_ledger.rows(db,"other account")
