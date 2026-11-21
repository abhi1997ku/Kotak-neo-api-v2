import pandas as pd
from screener.hourly_structure_v2_research import cycle_ready,filled_position,replay


def test_new_leg_requires_both_pivots_after_actual_entry():
    f=dict(side=1,last_high_bar=10,last_low_bar=15)
    assert cycle_ready(f,None) and cycle_ready(f,9)
    assert not cycle_ready(f,10)
    assert not cycle_ready(dict(side=1,last_high_bar=15,last_low_bar=10),None)
    assert cycle_ready(dict(side=-1,last_high_bar=15,last_low_bar=10),9)


def test_fill_price_recomputes_target_without_retroactive_quantity_change():
    order=dict(side=1,stop=90,quantity=500,signal_at='2026-05-07T10:15:00+05:30',planned_risk_cash=5000,risk_budget=5000)
    at=pd.Timestamp(order['signal_at'])
    p=filled_position(order,105,at,1,'NIFTY','test')
    assert p['quantity']==500 and p['initial_risk']==15 and p['target']==135
    assert p['actual_risk_cash']==7500 and p['risk_budget_exceeded']
    short=filled_position({**order,'side':-1,'stop':110},95,at,1,'NIFTY','test')
    assert short['initial_risk']==15 and short['target']==65


def test_signal_close_is_not_fill_and_exit_does_not_leave_stale_position(monkeypatch):
    import screener.hourly_structure_v2_research as module
    ix=pd.date_range('2026-05-07 09:15',periods=375,freq='min',tz='Asia/Kolkata')
    one=pd.DataFrame(dict(Open=100.,High=101.,Low=99.,Close=100.),index=ix)
    one.loc[ix[60],['Open','High']]=[105,106]
    one.loc[ix[61],['Open','High','Low','Close']]=[85,86,84,85]
    f=dict(at=ix[60].isoformat(),bar_index=0,last_high_bar=0,last_low_bar=1,close=100.,side=1,ph=None,pl=None,atr=4.,last_high=99.,last_low=91.)
    monkeypatch.setattr(module,'features',lambda *args:[f])
    r=replay(one,'2026-05-07','2026-05-07','NIFTY','test')
    assert len(r['trades'])==1 and r['open_position'] is None and r['pending_order'] is None
    t=r['trades'][0]
    assert t['entry']==105 and t['entered_at']==ix[60].isoformat() and t['target']==135
    assert t['weighted_points']==-20 and t['fills'][0]['reason']=='GAP_STOP'
    assert len(r['risk_overruns'])==1
