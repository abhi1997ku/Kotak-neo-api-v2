"""Research-only modified V2: causal next-open entries and one-shot partial."""
import hashlib
import json
import math
from pathlib import Path
import pandas as pd
from backend.indstocks_monitor import completed_bars
from screener.hourly_structure_pine_research import hourly,features,fill_exits


def cycle_ready(f,last_entry):
    """Enforce ordered pivots; after entry require both pivots to be newly formed."""
    high,low=f['last_high_bar'],f['last_low_bar']
    if high is None or low is None:return False
    first,second=(high,low) if f['side']==1 else (low,high)
    return first<second and (last_entry is None or first>last_entry)


def filled_position(order,price,at,fill_bar,symbol,contract):
    """Quantity was fixed at submission. Only risk and target use actual fill."""
    side=order['side'];risk=side*(price-order['stop'])
    return dict(symbol=symbol,contract=contract,entered_at=at.isoformat(),fill_bar=fill_bar,
        signal_at=order['signal_at'],side=side,entry=price,initial_risk=risk,
        initial_stop=order['stop'],stop=order['stop'],target=price+side*2*risk,
        quantity=order['quantity'],planned_risk_cash=order['planned_risk_cash'],
        actual_risk_cash=max(0,risk)*order['quantity'],risk_budget_at_signal=order['risk_budget'],
        risk_budget_exceeded=max(0,risk)*order['quantity']>order['risk_budget']+1e-8,
        remaining=1.,partial_done=False,fills=[],trail_updates=[])


def replay(one,start,end,symbol,contract):
    delay=4 if symbol=='BANKNIFTY' else 3;bars=hourly(one)
    events={pd.Timestamp(f['at']):f for f in features(bars,delay)}
    last_entries={1:None,-1:None};position=pending=None;trades=[];rejections=[];risk_overruns=[]
    cash=1_000_000.;peak=cash;dd=0.;signals=0;ambiguous=0;invalid_gap=0;under_margin_minutes=0
    selected=one[(one.index.date>=pd.Timestamp(start).date())&(one.index.date<=pd.Timestamp(end).date())]
    for at,b in selected.iterrows():
        if pending:
            # A market order fills at the next available open, including overnight gaps.
            if pending['quantity']*float(b.Open)>cash:
                rejections.append(dict(at=at.isoformat(),reason='FILL_NOTIONAL_EXCEEDS_EQUITY'))
            else:
                fill_bar=int(bars.index.searchsorted(at,side='right')-1)
                position=filled_position(pending,float(b.Open),at,fill_bar,symbol,contract)
                last_entries[position['side']]=fill_bar
                if position['risk_budget_exceeded']:risk_overruns.append(dict(at=at.isoformat(),planned=position['planned_risk_cash'],actual=position['actual_risk_cash'],budget=position['risk_budget_at_signal']))
                if position['initial_risk']<=0:invalid_gap+=1
            pending=None
        if position:
            p=position
            if not p['partial_done'] and b.Low<=min(p['stop'],p['target']) and b.High>=max(p['stop'],p['target']):ambiguous+=1
            for fill in fill_exits(p,b,at):cash+=fill['points']*p['quantity']
            if p['remaining']<=0:
                p.update(exited_at=at.isoformat(),weighted_points=sum(f['points'] for f in p['fills']))
                p['r']=p['weighted_points']/p['initial_risk'] if p['initial_risk']>0 else None
                trades.append(p);position=None
        close_at=at+pd.Timedelta(minutes=1);f=events.get(close_at)
        if f and f['atr'] is not None:
            if position:
                p=position;pivot=f['pl'] if p['side']==1 else f['ph']
                if pivot is not None and f['bar_index']-delay>p['fill_bar']:
                    candidate=pivot-p['side']*.25*f['atr']
                    new=max(p['stop'],candidate) if p['side']==1 else min(p['stop'],candidate)
                    if new!=p['stop']:p['trail_updates'].append(dict(at=close_at.isoformat(),old=p['stop'],new=new));p['stop']=new
            elif f['side']:
                signals+=1
                if not cycle_ready(f,last_entries[f['side']]):rejections.append(dict(at=close_at.isoformat(),reason='STRUCTURAL_CYCLE_NOT_READY'));continue
                side=f['side'];extreme=f['last_low'] if side==1 else f['last_high']
                stop=extreme-side*.25*f['atr'];risk=side*(f['close']-stop)
                qty=math.floor(cash*.005/risk) if risk>0 else 0
                reason='INVALID_RISK_OR_ZERO_QTY' if qty<1 else 'SIGNAL_NOTIONAL_EXCEEDS_EQUITY' if qty*f['close']>cash else None
                if reason:rejections.append(dict(at=close_at.isoformat(),reason=reason));continue
                pending=dict(signal_at=close_at.isoformat(),side=side,stop=stop,quantity=qty,planned_risk_cash=qty*risk,risk_budget=cash*.005)
        marked=cash+(position['side']*(float(b.Close)-position['entry'])*position['quantity']*position['remaining'] if position else 0)
        if position and marked<position['quantity']*position['remaining']*float(b.Close):under_margin_minutes+=1
        peak=max(peak,marked);dd=max(dd,peak-marked)
    if position:
        p=position;p.update(mark=float(selected.Close.iloc[-1]),marked_at=(selected.index[-1]+pd.Timedelta(minutes=1)).isoformat(),booked_weighted_points=sum(f['points'] for f in p['fills']))
        p['unrealized_weighted_points']=p['side']*(p['mark']-p['entry'])*p['remaining']
    return dict(symbol=symbol,contract=contract,trades=trades,open_position=position,pending_order=pending,
        signals=signals,rejections=rejections,risk_overruns=risk_overruns,invalid_stop_after_gap=invalid_gap,
        synthetic_realized_cash_pnl=cash-1_000_000,synthetic_minute_close_drawdown=dd,
        ambiguous_minutes=ambiguous,unsupported_margin_liquidation_minutes=under_margin_minutes)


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
        summary.append(dict(symbol=symbol,entries=len(ts)+len(op),closed=len(ts),wins=len(wins),losses=len(losses),
            win_rate=round(100*len(wins)/len(ts),2) if ts else None,
            closed_weighted_points=round(sum(t['weighted_points'] for t in ts),2),closed_r=round(sum(t['r'] or 0 for t in ts),2),
            closed_profit_factor=round(sum(t['weighted_points'] for t in wins)/-sum(t['weighted_points'] for t in losses),3) if losses else None,
            segment_end_open_positions=len(op),open_partial_booked_points=round(sum(t['booked_weighted_points'] for t in op),2),
            segment_end_unrealized_points=round(sum(t['unrealized_weighted_points'] for t in op),2),
            risk_budget_overruns=sum(len(s['risk_overruns']) for s in ss),rejected=sum(len(s['rejections']) for s in ss),
            pending_at_segment_end=sum(s['pending_order'] is not None for s in ss),
            unsupported_margin_liquidation_minutes=sum(s['unsupported_margin_liquidation_minutes'] for s in ss)))
    out=Path('backend/data/hourly_structure_v2_research');out.mkdir(exist_ok=True)
    source=Path(r'C:\Users\abhi1\.codex\attachments\c54ede55-00b0-4189-bf9d-a755f025b9b5\Pasted text.txt')
    raw=source.read_bytes();(out/'original_v2.pine').write_bytes(raw)
    result=dict(period=['2026-05-07','2026-11-06'],scope='Modified V2 causal research replay, not exact TradingView execution',source_sha256=hashlib.sha256(raw).hexdigest(),
        modifications=['Each pivot processed once at confirmation','Next available minute-open entry; quantity fixed at signal; actual fill sets risk and 2R target','Entry cycles and trailing pivot timestamps use actual fill bar','One-shot 50% partial; runner stop never widens; no breakeven rule added','Closed fill clears position state; no historical fill-triggered recalculations'],
        limitations=['Hourly candles include last 15-minute session bar; pivots 3/4, Wilder ATR14, .25ATR buffer, .5% risk','Zero costs; synthetic pointvalue=1; whole-unit entries and fractional half exits, not exchange lots/options','Initial equity 1m for each independent contract segment; 100% notional entry test; no full Pine margin-liquidation emulation','Contract-end positions only marked, no rollover or max-hold/daily close added','Gap risk overruns are accepted and reported; market-order quantity is not resized with future information','Minute OHLC stop-first ambiguity; pending orders at final sample boundary are not filled'],summary=summary,segments=segments)
    (out/'six_month_result.json').write_text(json.dumps(result,indent=2,allow_nan=False));print(json.dumps(summary,indent=2))


if __name__=='__main__':main()
