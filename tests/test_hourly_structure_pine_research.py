import pandas as pd
from screener.hourly_structure_pine_research import features,hourly,fill_exits


def test_pivot_only_available_after_right_bars():
    ix=pd.date_range('2026-05-07 09:15',periods=5,freq='h',tz='Asia/Kolkata')
    b=pd.DataFrame(dict(Open=[4]*5,High=[5,6,10,7,6],Low=[3,2,1,2,3],Close=[4]*5,close_at=ix+pd.Timedelta(hours=1)),index=ix)
    fs=features(b,2)
    assert fs[3]['ph'] is None and fs[3]['pl'] is None
    assert fs[4]['ph']==10 and fs[4]['pl']==1
    assert features(b.iloc[:4],2)==fs[:4]


def test_hourly_includes_short_final_session_bar():
    ix=pd.date_range('2026-05-07 09:15',periods=375,freq='min',tz='Asia/Kolkata')
    one=pd.DataFrame(dict(Open=100.,High=101.,Low=99.,Close=100.),index=ix)
    bars=hourly(one)
    assert len(bars)==7 and bars.close_at.iloc[-1].strftime('%H:%M')=='15:30'
    assert len(hourly(one.iloc[:-1]))==6


def position(side=1):
    return dict(side=side,entry=100.,stop=90. if side==1 else 110.,target=120. if side==1 else 80.,remaining=1.,partial_done=False,fills=[])


def test_partial_once_then_runner_stop():
    p=position();at=pd.Timestamp('2026-05-07 12:00',tz='Asia/Kolkata')
    fills=fill_exits(p,pd.Series(dict(Open=110,High=125,Low=105)),at)
    assert len(fills)==1 and p['remaining']==.5 and p['partial_done']
    assert not fill_exits(p,pd.Series(dict(Open=121,High=125,Low=115)),at)
    p['stop']=110
    fill_exits(p,pd.Series(dict(Open=108,High=109,Low=100)),at)
    assert p['remaining']==0 and sum(f['points'] for f in p['fills'])==14


def test_ambiguous_bar_stops_first_and_short_mirrors():
    at=pd.Timestamp('2026-05-07 12:00',tz='Asia/Kolkata')
    p=position();fill_exits(p,pd.Series(dict(Open=100,High=125,Low=85)),at)
    assert p['remaining']==0 and p['fills'][0]['points']==-10
    p=position(-1);fill_exits(p,pd.Series(dict(Open=95,High=100,Low=75)),at)
    assert p['remaining']==.5 and p['fills'][0]['points']==10
