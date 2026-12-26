from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from backend.paper_trading import OneMinuteCandle
from backend.paper_trend import OpeningTrendEngine, TrendRunnerRules

INDIA = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026,10,12,9,20,tzinfo=INDIA)
OPEN = int(NOW.replace(minute=15).timestamp()//60)


def engine_bars(step=10, count=3):
    return [OneMinuteCandle(OPEN+i,55000+step*i,55005+step*i,54995+step*i,55000+step*i,100) for i in range(count)]


@pytest.mark.parametrize("step,direction",[(10,"long"),(-10,"short")])
def test_early_readiness_without_yesterday_or_25_bars(step,direction):
    engine=OpeningTrendEngine()
    bars=engine_bars(step)
    engine.candles=bars[:2]
    assert engine._short_trigger() is None
    engine.candles=bars
    assert engine._short_trigger()==direction
    assert engine._short_trigger() is None
    assert engine.diagnostics()["required_candles"]==3


def test_mixed_open_and_missing_opening_history_do_not_signal():
    engine=OpeningTrendEngine()
    engine.candles=engine_bars(0)
    assert engine._short_trigger() is None
    engine.candles=engine_bars(10)
    for bar in engine.candles: bar.minute+=10
    assert engine._short_trigger() is None
    assert engine.diagnostics()["phase"]=="missing_opening_history"


def test_runner_has_no_fixed_target_and_stop_never_recedes():
    rules=TrendRunnerRules()
    trade=rules.open_trade("PE",90,100,"short")
    assert trade.target_price is None
    rules.on_tick(trade,130)
    assert trade.stop_price==105
    rules.on_tick(trade,200)
    assert trade.status=="open" and trade.stop_price==170
    rules.on_tick(trade,190)
    assert trade.stop_price==170
    rules.on_tick(trade,169)
    assert trade.exit_reason=="trailing_stop" and trade.exit_price==169


@pytest.mark.parametrize("step,direction", [(10,"long"),(-10,"short")])
def test_late_start_skips_partial_minute_and_requires_three_complete_bars(step,direction):
    engine=OpeningTrendEngine(allow_late_start=True)
    bars=engine_bars(step,4)
    for bar in bars: bar.minute+=2
    engine.candles=bars[:3]
    assert engine._short_trigger() is None
    assert engine.diagnostics()['phase']=='late_start_warming_up'
    engine.candles=bars
    assert engine._short_trigger()==direction
    assert engine._short_trigger() is None
    assert engine.diagnostics()['readiness_mode']=='observed_session'
    assert engine.diagnostics()['anchor_minute']==bars[1].minute


def test_late_start_gap_requires_fresh_confirmation_and_restart_avoids_duplicate():
    engine=OpeningTrendEngine(allow_late_start=True)
    bars=engine_bars(10,5)
    for bar in bars: bar.minute+=2
    bars[-1].minute+=5
    engine.candles=bars
    assert engine._short_trigger() is None
    assert engine.diagnostics()['analysis_candles']==1
    bars=engine_bars(10,4)
    for bar in bars: bar.minute+=2
    engine.load_completed_candles(bars,allow_initial_signal=False)
    assert engine._short_trigger() is None


def test_restart_does_not_repeat_opening_signal_before_25_bars():
    engine=OpeningTrendEngine()
    engine.load_completed_candles(engine_bars(count=4),allow_initial_signal=False)
    engine.candles.append(engine_bars(count=5)[-1])
    assert engine._short_trigger() is None


