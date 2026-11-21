from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from screener.trendikaterr_table_replay import replay


def bars():
    rows = []
    start = datetime(2026, 10, 1, 9, 15, tzinfo=ZoneInfo('Asia/Kolkata'))
    for i in range(361):
        at = start + timedelta(minutes=i)
        rows.append([at.strftime("%a %d %b '%y %H:%M"), '100', '200', '50', '100', '0',
                     '∅', str(at.timestamp()), str(start.timestamp()), '100', '∅', '∅',
                     '60', '100', '∅', '∅', '0', '1'])
    return rows


def test_next_open_reversal_and_cutoff():
    rows = bars()
    rows[0][14] = '1.00'
    rows[1][1] = '110'
    rows[2][15] = '1.00'
    rows[3][1] = '90'
    rows[-1][1] = '80'
    result = replay(rows)
    assert [t['points'] for t in result['trades']] == [-20, 10]
    assert result['trades'][0]['entry_at'].endswith('09:16:00')
    assert result['trades'][-1]['exit_at'].endswith('15:15:00')


def test_repeated_signal_does_not_add_and_cutoff_cannot_enter():
    rows = bars()
    rows[0][14] = rows[1][14] = rows[-2][15] = '1.00'
    result = replay(rows)
    assert len(result['trades']) == 1
    assert result['trades'][0]['reason'] == 'SESSION_CLOSE'


def test_missing_minute_excludes_session_instead_of_inventing_fill():
    rows = bars()
    rows[0][14] = '1.00'
    del rows[1]
    result = replay(rows)
    assert result['trades'] == []
    assert result['coverage'][0]['missing_minutes'] == ['09:16']


def test_pause_closes_but_does_not_reverse_or_queue():
    rows = bars()
    rows[0][14] = '1.00'
    rows[104][15] = '1.00'  # 10:59 signal closes long at 11:00.
    result = replay(rows, ('11:00', '13:30'))
    assert len(result['trades']) == 1
    assert result['trades'][0]['exit_at'].endswith('11:00:00')
    rows[254][14] = '1.00'  # 13:29 signal can enter at 13:30.
    result = replay(rows, ('11:00', '13:30'))
    assert len(result['trades']) == 2
    assert result['trades'][1]['entry_at'].endswith('13:30:00')


def test_pause_does_not_force_exit_at_eleven():
    rows = bars()
    rows[0][14] = '1.00'
    result = replay(rows, ('11:00', '13:30'))
    assert result['trades'][0]['exit_at'].endswith('15:15:00')
