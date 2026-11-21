"""Causal local replay of supplied Hourly Structure Swing logic, not a Pine VM.

One-time 50% partial and stop-first minute ambiguity. Historical fill-triggered
recalculations/repeated exit reservations are deliberately not emulated.
"""
import json
import math
from pathlib import Path
import pandas as pd
from backend.indstocks_monitor import completed_bars


def hourly(one):
    result=[]
    for day,g in one.groupby(one.index.date):
        start=pd.Timestamp(day,tz='Asia/Kolkata')+pd.Timedelta(hours=9,minutes=15)
        for offset in range(0,375,60):
            n=min(60,375-offset);at=start+pd.Timedelta(minutes=offset)
            part=g[(g.index>=at)&(g.index<at+pd.Timedelta(minutes=n))]
            if len(part)==n:
                result.append(dict(at=at,close_at=at+pd.Timedelta(minutes=n),Open=float(part.Open.iloc[0]),High=float(part.High.max()),Low=float(part.Low.min()),Close=float(part.Close.iloc[-1])))
    return pd.DataFrame(result).set_index('at')


def features(bars,delay):
    """Pivots released at confirmation, Wilder ATR seeded with 14-bar SMA."""
    last_h=prev_h=last_l=prev_l=None;high_bar=low_bar=None;atr=None;trs=[];out=[]
    for i,(at,b) in enumerate(bars.iterrows()):
        previous_close=float(bars.Close.iloc[i-1]) if i else None
        tr=b.High-b.Low if previous_close is None else max(b.High-b.Low,abs(b.High-previous_close),abs(b.Low-previous_close))
        trs.append(tr)
        if i==13:atr=sum(trs)/14
        elif i>13:atr=(13*atr+tr)/14
        old_h,old_l=last_h,last_l;ph=pl=None
        if i>=2*delay:
            center=i-delay;left=bars.iloc[center-delay:center];right=bars.iloc[center+1:i+1];c=bars.iloc[center]
            # Rightmost equal extreme wins; ties on left permitted.
            if c.High>=left.High.max() and c.High>right.High.max():ph=float(c.High);prev_h,last_h=last_h,ph;high_bar=center
            if c.Low<=left.Low.min() and c.Low<right.Low.min():pl=float(c.Low);prev_l,last_l=last_l,pl;low_bar=center
        side=0
        if all(x is not None for x in (last_h,prev_h,last_l,prev_l,atr)):
            if last_h>prev_h and last_l>prev_l and b.Close>last_h and old_h is not None and previous_close<=old_h:side=1
            elif last_h<prev_h and last_l<prev_l and b.Close<last_l and old_l is not None and previous_close>=old_l:side=-1
        out.append(dict(at=b.close_at.isoformat(),bar_index=i,last_high_bar=high_bar,last_low_bar=low_bar,close=float(b.Close),side=side,ph=ph,pl=pl,atr=atr,last_high=last_h,last_low=last_l))
    return out


def fill_exits(p,bar,at):
    """Standing orders only; new close-based trailing applies to later minutes."""
    sign=p['side'];fills=[]
    stop_gap=sign*(bar.Open-p['stop'])<=0
    target_gap=not p['partial_done'] and sign*(bar.Open-p['target'])>=0
    stop_hit=bar.Low<=p['stop'] if sign==1 else bar.High>=p['stop']
    target_hit=not p['partial_done'] and (bar.High>=p['target'] if sign==1 else bar.Low<=p['target'])
    def execute(fraction,price,reason):
        points=sign*(float(price)-p['entry'])*fraction
        fill=dict(at=at.isoformat(),price=float(price),fraction=fraction,points=points,reason=reason)
        p['fills'].append(fill);fills.append(fill);p['remaining']-=fraction
    if stop_gap:execute(p['remaining'],bar.Open,'GAP_STOP')
    else:
        if target_gap:execute(.5,bar.Open,'PARTIAL_GAP_TARGET');p['partial_done']=True
        if stop_hit:execute(p['remaining'],p['stop'],'TRAIL_OR_INITIAL_STOP')
        elif target_hit and not p['partial_done']:execute(.5,p['target'],'PARTIAL_2R');p['partial_done']=True
    return fills


def replay(one,start,end,symbol,contract):
    fs=features(hourly(one),4 if symbol=='BANKNIFTY' else 3);events={pd.Timestamp(f['at']):f for f in fs}
    p=None;trades=[];cash=1_000_000.;rejected=[];signals=0;peak=cash;dd=0.;ambiguous=0
    selected=one[(one.index.date>=pd.Timestamp(start).date())&(one.index.date<=pd.Timestamp(end).date())]
    for at,b in selected.iterrows():
        if p:
            if not p['partial_done'] and b.Low<=min(p['stop'],p['target']) and b.High>=max(p['stop'],p['target']):ambiguous+=1
            for fill in fill_exits(p,b,at):cash+=fill['points']*p['quantity']
            if p['remaining']<=0:
                p.update(exited_at=at.isoformat(),weighted_points=sum(f['points'] for f in p['fills']))
                p['r']=p['weighted_points']/p['initial_risk'];trades.append(p);p=None
        close_at=at+pd.Timedelta(minutes=1);f=events.get(close_at)
        if f and f['atr'] is not None:
            if p:
                pivot=f['pl'] if p['side']==1 else f['ph']
                if pivot is not None:
                    candidate=pivot-p['side']*.25*f['atr']
                    p['stop']=max(p['stop'],candidate) if p['side']==1 else min(p['stop'],candidate)
            elif f['side']:
                signals+=1;side=f['side'];extreme=f['last_low'] if side==1 else f['last_high']
                stop=extreme-side*.25*f['atr'];risk=side*(f['close']-stop)
                qty=math.floor(cash*.005/risk) if risk>0 else 0
                reason='INVALID_RISK_OR_ZERO_QTY' if qty<1 else 'NOTIONAL_EXCEEDS_EQUITY' if qty*f['close']>cash else None
                if reason:rejected.append(dict(at=close_at.isoformat(),reason=reason));continue
                p=dict(symbol=symbol,contract=contract,entered_at=close_at.isoformat(),side=side,entry=f['close'],initial_risk=risk,initial_stop=stop,stop=stop,target=f['close']+side*2*risk,quantity=qty,remaining=1.,partial_done=False,fills=[])
        marked=cash+(p['side']*(float(b.Close)-p['entry'])*p['quantity']*p['remaining'] if p else 0)
        peak=max(peak,marked);dd=max(dd,peak-marked)
    if p:
        p.update(mark=float(selected.Close.iloc[-1]),marked_at=(selected.index[-1]+pd.Timedelta(minutes=1)).isoformat(),booked_weighted_points=sum(f['points'] for f in p['fills']))
        p['unrealized_weighted_points']=p['side']*(p['mark']-p['entry'])*p['remaining']
    return dict(symbol=symbol,contract=contract,trades=trades,open_position=p,signals=signals,rejections=rejected,synthetic_realized_cash_pnl=cash-1_000_000,synthetic_minute_close_drawdown=dd,ambiguous_stop_target_minutes=ambiguous)


def main():
    root=Path('backend/data/six_month_index_review');segments=[]
    for item in json.loads((root/'manifest.json').read_text()):
        raw=json.loads((Path(item['folder'])/(item['symbol']+'_candles.json')).read_text())
        one,_=completed_bars(raw['candles'],pd.Timestamp(item['end']+' 15:30',tz='Asia/Kolkata'))
        segments.append(replay(one,item['start'],item['end'],item['symbol'],item['contract']))
    summary=[]
    for symbol in ('NIFTY','BANKNIFTY'):
        ss=[s for s in segments if s['symbol']==symbol];ts=[t for s in ss for t in s['trades']];op=[s['open_position'] for s in ss if s['open_position']]
        wins=[t for t in ts if t['weighted_points']>0];losses=[t for t in ts if t['weighted_points']<0]
        summary.append(dict(symbol=symbol,entries=len(ts)+len(op),closed=len(ts),wins=len(wins),losses=len(losses),win_rate=round(100*len(wins)/len(ts),2) if ts else None,closed_weighted_points=round(sum(t['weighted_points'] for t in ts),2),closed_r=round(sum(t['r'] for t in ts),2),closed_profit_factor=round(sum(t['weighted_points'] for t in wins)/-sum(t['weighted_points'] for t in losses),3) if losses else None,segment_end_open_positions=len(op),open_partial_booked_points=round(sum(t['booked_weighted_points'] for t in op),2),segment_end_unrealized_points=round(sum(t['unrealized_weighted_points'] for t in op),2),rejected=len([r for s in ss for r in s['rejections']]),ambiguous_minutes=sum(s['ambiguous_stop_target_minutes'] for s in ss)))
    out=Path('backend/data/hourly_structure_research');out.mkdir(exist_ok=True)
    result=dict(period=['2026-05-07','2026-11-06'],scope='Causal local logical approximation, NOT exact Pine broker-emulator execution',assumptions=['60-minute session-anchored candles, including final 15-minute session bar','Pivots NIFTY 3/BANKNIFTY 4, ATR14 Wilder, buffer .25ATR, risk .5%, partial .5 at 2R','Close entries; minute-resolution exits, stop first on ambiguous minute','One-time partial; no fill-triggered historical recalculation or same-bar re-entry','Synthetic pointvalue=1, whole-unit entries; theoretical exact half-unit exits; initial cash 1m per contract segment; reject notional above equity; margin liquidation not replicated','Same-contract 30-day warmup; independent contract segments; open ends marked, no rollover or forced daily exit','Zero fees/slippage; no options, exchange lot sizing or TradingView data parity'],summary=summary,segments=segments)
    (out/'six_month_result.json').write_text(json.dumps(result,indent=2,allow_nan=False));print(json.dumps(summary,indent=2))


if __name__=='__main__':main()
