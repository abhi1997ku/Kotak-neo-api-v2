import pandas as pd
from screener.ema_stack_backtest import crossings,signals,replay


def test_envelope_cross_requires_transition_and_all_three():
    frame=pd.DataFrame({20:[90,110,140,150,120,70,60],50:[100]*7,100:[120]*7,200:[130]*7})
    assert crossings(frame).tolist()==[0,0,1,0,0,-1,0]


def test_initial_warmup_is_not_a_cross():
    frame=pd.DataFrame({20:[140,140,140],50:[100]*3,100:[120]*3,200:[float('nan'),130,130]})
    assert crossings(frame).tolist()==[0,0,0]


def test_one_minute_events_are_causal_and_delayed_one_minute():
    import numpy as np
    ix=pd.date_range('2026-05-07 09:15',periods=375,freq='min',tz='Asia/Kolkata')
    price=100+np.sin(np.arange(375)/15)*10
    one=pd.DataFrame(dict(Open=price,High=price+1,Low=price-1,Close=price,Volume=1),index=ix)
    emas=pd.DataFrame({n:one.Close.ewm(span=n,adjust=False,min_periods=n).mean() for n in (20,50,100,200)})
    expected=crossings(emas);expected=expected[expected!=0];expected.index+=pd.Timedelta(minutes=1)
    actual=signals(one,minutes=1)
    pd.testing.assert_series_equal(actual,expected,check_freq=False)
    prefix=signals(one.iloc[:300],minutes=1)
    pd.testing.assert_series_equal(actual[actual.index<=ix[300]],prefix,check_freq=False)


def test_ema50_200_crosses_match_direct_calculation_and_are_causal():
    import numpy as np
    ix=pd.date_range('2026-05-07 09:15',periods=375,freq='min',tz='Asia/Kolkata')
    price=100+10*np.sin(np.arange(375)/25)
    one=pd.DataFrame(dict(Open=price,High=price+1,Low=price-1,Close=price,Volume=1),index=ix)
    delta=one.Close.ewm(span=50,adjust=False,min_periods=50).mean()-one.Close.ewm(span=200,adjust=False,min_periods=200).mean()
    expected=pd.Series(0,index=ix).mask((delta>0)&(delta.shift(1)<=0),1).mask((delta<0)&(delta.shift(1)>=0),-1)
    expected=expected[expected!=0];expected.index+=pd.Timedelta(minutes=1)
    actual=signals(one,minutes=1,cross50200=True)
    assert len(actual)>0
    pd.testing.assert_series_equal(actual,expected,check_freq=False)
    pd.testing.assert_series_equal(actual[actual.index<=ix[300]],signals(one.iloc[:300],minutes=1,cross50200=True),check_freq=False)


def test_future_candles_do_not_change_prior_crosses():
    import numpy as np
    ix=pd.date_range('2026-05-01 09:15',periods=1500,freq='min',tz='Asia/Kolkata')
    price=100+10*np.sin(np.arange(len(ix))/80)
    one=pd.DataFrame(dict(Open=price,High=price+1,Low=price-1,Close=price,Volume=100),index=ix)
    cutoff=ix[1250]
    whole=signals(one);prefix=signals(one[one.index<cutoff])
    pd.testing.assert_series_equal(whole[whole.index<=cutoff],prefix,check_freq=False)


def test_confirmed_signal_fills_open_and_session_closes(monkeypatch):
    import screener.ema_stack_backtest as module
    ix=pd.date_range('2026-05-07 09:15',periods=375,freq='min',tz='Asia/Kolkata')
    one=pd.DataFrame(dict(Open=100.,High=101.,Low=99.,Close=100.,Volume=1),index=ix)
    one.loc[ix[5],'Open']=102.;one.loc[ix[360],'Open']=110.
    monkeypatch.setattr(module,'signals',lambda _:pd.Series([1],index=[ix[5]]))
    trades,_,missing=replay(one,'2026-05-07','2026-05-07','NIFTY','test')
    assert len(trades)==1 and trades[0]['entry']==102 and trades[0]['exit']==110 and trades[0]['points']==8
    assert trades[0]['reason']=='SESSION_EXIT' and missing==0


def test_ema50_exit_does_not_require_opposite_full_entry(monkeypatch):
    import screener.ema_stack_backtest as module
    ix=pd.date_range('2026-05-07 09:15',periods=375,freq='min',tz='Asia/Kolkata')
    one=pd.DataFrame(dict(Open=100.,High=101.,Low=99.,Close=100.,Volume=1),index=ix)
    one.loc[ix[10],'Open']=105.
    monkeypatch.setattr(module,'signals',lambda _,exit50=False:pd.Series([-1] if exit50 else [1],index=[ix[10] if exit50 else ix[5]]))
    trades,_,_=replay(one,'2026-05-07','2026-05-07','NIFTY','test',exit50=True)
    assert len(trades)==1 and trades[0]['reason']=='EMA20_50_CROSS'
    assert trades[0]['points']==5 and trades[0]['exit_at']==ix[10].isoformat()


def test_overnight_carries_and_executes_closing_signal_at_next_open(monkeypatch):
    import screener.ema_stack_backtest as module
    day=pd.date_range('2026-05-07 09:15',periods=375,freq='min',tz='Asia/Kolkata')
    next_day=day+pd.Timedelta(days=1);ix=day.append(next_day)
    one=pd.DataFrame(dict(Open=100.,High=101.,Low=99.,Close=100.,Volume=1),index=ix)
    one.loc[next_day[0],'Open']=110.
    monkeypatch.setattr(module,'signals',lambda _,exit50=False:pd.Series([-1] if exit50 else [1],index=[day[-1]+pd.Timedelta(minutes=1) if exit50 else day[5]]))
    marks=[]
    trades,_,_=replay(one,'2026-05-07','2026-05-08','NIFTY','test',exit50=True,overnight=True,expiry='2026-05-26',marks=marks)
    assert len(trades)==1 and trades[0]['exit_at']==next_day[0].isoformat()
    assert trades[0]['points']==10 and not marks
