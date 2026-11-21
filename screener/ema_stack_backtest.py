"""Research only: EMA20 crossing the EMA50/100/200 envelope on closed 5m bars."""
import json
import argparse
from pathlib import Path

import pandas as pd
from backend.indstocks_monitor import completed_bars


def crossings(emas):
    """Neutral-to-aligned counts; already aligned does not repeatedly signal."""
    ready=emas.notna().all(axis=1)
    long=ready & emas[20].gt(emas[[50,100,200]].max(axis=1))
    short=ready & emas[20].lt(emas[[50,100,200]].min(axis=1))
    previous_ready=ready.shift(1,fill_value=False)
    return pd.Series(0,index=emas.index).mask(long & ~long.shift(1,fill_value=False) & previous_ready,1).mask(short & ~short.shift(1,fill_value=False) & previous_ready,-1)


def signals(one, exit50=False, minutes=5, cross50200=False):
    """EMA warm-up uses preceding bars; only complete session-anchored 5m bars."""
    five=one.resample(f'{minutes}min',origin='start_day',offset='15min').agg(dict(Open='first',High='max',Low='min',Close='last',Volume='sum'))
    counts=one.Close.resample(f'{minutes}min',origin='start_day',offset='15min').count()
    five=five[counts==minutes]
    emas=pd.DataFrame({n:five.Close.ewm(span=n,adjust=False,min_periods=n).mean() for n in (20,50,100,200)})
    if exit50 or cross50200:
        delta=emas[50]-emas[200] if cross50200 else emas[20]-emas[50];previous=delta.shift(1)
        events=pd.Series(0,index=emas.index).mask((delta>0)&(previous<=0),1).mask((delta<0)&(previous>=0),-1)
    else:
        events=crossings(emas)
    events.index=events.index+pd.Timedelta(minutes=minutes)
    return events[events!=0]


def replay(one,start,end,symbol,contract,exit50=False,overnight=False,expiry=None,marks=None,minutes=5,cross50200=False):
    events=signals(one) if minutes==5 else signals(one,minutes=minutes);trades=[];position=None;equity=[];realized=0.;missing=0
    if cross50200:events=signals(one,minutes=minutes,cross50200=True)
    exits=(signals(one,exit50=True) if minutes==5 else signals(one,exit50=True,minutes=minutes)) if exit50 and not cross50200 else events
    trading=one[(one.index.date>=pd.Timestamp(start).date()) & (one.index.date<=pd.Timestamp(end).date())]
    if overnight:
        def next_open(series):
            mapped={}
            for stamp,value in series.items():
                i=one.index.searchsorted(stamp)
                if i<len(one):mapped[one.index[i]]=int(value)
            return pd.Series(mapped,dtype=int)
        events=next_open(events);exits=next_open(exits)
    for at,bar in trading.iterrows():
        signal=int(events.get(at,0));clock=at.strftime('%H:%M')
        reason=None
        if position and not overnight and at.date()!=pd.Timestamp(position['entry_at']).date():
            raise ValueError('MISSING_INTRADAY_EXIT_BAR')
        if position and overnight and expiry and at.date()==pd.Timestamp(expiry).date() and clock>='15:15':reason='FUTURES_EXPIRY_EXIT'
        elif position and not overnight and clock>='15:15':reason='SESSION_EXIT'
        elif position and int(exits.get(at,0))==-position['side']:reason='EMA20_50_CROSS' if exit50 else 'OPPOSITE_CROSS'
        if reason:
            points=position['side']*(float(bar.Open)-position['entry'])
            trades.append({**position,'exit_at':at.isoformat(),'exit':float(bar.Open),'points':points,'reason':reason})
            realized+=points;position=None
        allowed=('09:15'<=clock<'15:30' and not (expiry and at.date()==pd.Timestamp(expiry).date() and clock>='15:15')) if overnight else '09:20'<=clock<'15:15'
        if signal and position is None and allowed:
            position=dict(symbol=symbol,contract=contract,entry_at=at.isoformat(),side=signal,entry=float(bar.Open),mae_points=0.,mfe_points=0.)
        if position:
            p=position;adverse=(bar.Low-p['entry']) if p['side']==1 else (p['entry']-bar.High)
            favorable=(bar.High-p['entry']) if p['side']==1 else (p['entry']-bar.Low)
            p['mae_points']=min(p['mae_points'],float(adverse));p['mfe_points']=max(p['mfe_points'],float(favorable))
        equity.append({'at':at.isoformat(),'points':realized+(position['side']*(float(bar.Close)-position['entry']) if position else 0.)})
    if position:
        if not overnight:raise ValueError('UNRESOLVED_INTRADAY_POSITION')
        if marks is not None:marks.append({**position,'marked_at':trading.index[-1].isoformat(),'mark':float(trading.Close.iloc[-1]),'unrealized_points':position['side']*(float(trading.Close.iloc[-1])-position['entry'])})
    for at in events.index.union(exits.index):
        if pd.Timestamp(start).date()<=at.date()<=pd.Timestamp(end).date() and '09:20'<=at.strftime('%H:%M')<'15:15' and at not in trading.index:missing+=1
    return trades,equity,missing


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--cross50200',action='store_true');parser.add_argument('--minutes',type=int,choices=[1,5],default=5);parser.add_argument('--exit50',action='store_true');parser.add_argument('--overnight',action='store_true');args=parser.parse_args()
    source=Path('backend/data/six_month_index_review');manifest=json.loads((source/'manifest.json').read_text())
    trades=[];marks=[];curves={'NIFTY':[],'BANKNIFTY':[]};offsets=dict.fromkeys(curves,0.);coverage=[]
    for item in manifest:
        raw=json.loads((Path(item['folder'])/(item['symbol']+'_candles.json')).read_text())
        one,_=completed_bars(raw['candles'],pd.Timestamp(item['end']+' 15:30',tz='Asia/Kolkata'))
        selected=one[(one.index.date>=pd.Timestamp(item['start']).date()) & (one.index.date<=pd.Timestamp(item['end']).date())]
        counts=selected.groupby(selected.index.date).size()
        if (counts!=375).any():raise ValueError('INCOMPLETE_SESSION')
        ts,eq,missing=replay(one,item['start'],item['end'],item['symbol'],item['contract'],exit50=args.exit50,overnight=args.overnight,expiry=item['expiry'],marks=marks,minutes=args.minutes,cross50200=args.cross50200)
        if missing:raise ValueError('MISSING_NEXT_MINUTE_FILL')
        symbol=item['symbol'];trades.extend(ts)
        curves[symbol].extend({'at':e['at'],'points':e['points']+offsets[symbol]} for e in eq)
        offsets[symbol]+=sum(t['points'] for t in ts)
        coverage.append({'symbol':symbol,'contract':item['contract'],'sessions':len(counts),'trades':len(ts)})
    summary=[];monthly=[]
    for symbol in curves:
        ts=[t for t in trades if t['symbol']==symbol];wins=[t for t in ts if t['points']>0];losses=[t for t in ts if t['points']<0]
        peak=dd=0.
        for e in curves[symbol]:peak=max(peak,e['points']);dd=max(dd,peak-e['points'])
        gross=sum(t['points'] for t in ts)
        summary.append(dict(symbol=symbol,trades=len(ts),wins=len(wins),losses=len(losses),flat=len(ts)-len(wins)-len(losses),win_rate=round(100*len(wins)/len(ts),2) if ts else None,gross_points=round(gross,2),open_positions=sum(m['symbol']==symbol for m in marks),unrealized_points=round(sum(m['unrealized_points'] for m in marks if m['symbol']==symbol),2),profit_factor=round(sum(t['points'] for t in wins)/-sum(t['points'] for t in losses),3) if losses else None,minute_close_drawdown_points=round(dd,2),worst_trade_points=round(min((t['points'] for t in ts),default=0),2),cost_sensitivity={str(c):round(gross-c*len(ts),2) for c in (1,2,5)}))
        for month in sorted({t['exit_at'][:7] for t in ts}):
            group=[t for t in ts if t['exit_at'].startswith(month)]
            monthly.append(dict(symbol=symbol,month=month,trades=len(group),points=round(sum(t['points'] for t in group),2)))
    out=Path('backend/data/ema_stack_research');out.mkdir(exist_ok=True)
    result={'period':['2026-05-07','2026-11-06'],'scope':f'{args.minutes}m futures price-only research, not option P&L','rules':{'entry':'EMA20 transitions above all EMA50/100/200, or below all; not necessarily three crosses on same bar','fill':f'Next minute open after completed {args.minutes}-minute bar','exit':('Opposite EMA20/50 crossover; new entries still require full alignment crossover; forced 15:15 IST' if args.exit50 else 'Opposite full crossover, reversal allowed; forced 15:15 IST'),'stop':'None','target':'None','warmup':'200 completed bars required, same contract history; no entry on first readiness','session':'09:20 inclusive to 15:15 exclusive entries; no automatic morning entry when already aligned'},'summary':summary,'monthly':monthly,'coverage':coverage,'trades':trades}
    if args.overnight:
        result['rules']['exit']='Opposite EMA crossover; no daily exit; futures expiry exit at 15:15; no automatic rollover'
        result['rules']['session']='Carry across sessions; 15:30 closing-bar signals execute at next available open. Each contract segment starts flat.'
        result['open_positions']=marks
    filename=('six_month_overnight_exit50_result.json' if args.overnight and args.exit50 else 'six_month_overnight_result.json' if args.overnight else 'six_month_exit50_result.json' if args.exit50 else 'six_month_result.json')
    if args.cross50200:
        result['rules']['entry']='EMA50 crosses above EMA200 for long; below for short'
        result['rules']['exit']='Opposite EMA50/200 crossover and reversal; futures-expiry exit at 15:15; no daily exit' if args.overnight else 'Opposite EMA50/200 crossover and reversal; forced 15:15 daily exit'
        filename='six_month_ema50_200_'+('overnight' if args.overnight else 'intraday')+'_result.json'
    if args.minutes!=5:filename=filename.replace('.json',f'_{args.minutes}m.json')
    (out/filename).write_text(json.dumps(result,indent=2))
    print(json.dumps({'summary':summary,'monthly':monthly},indent=2))


if __name__=='__main__':main()
