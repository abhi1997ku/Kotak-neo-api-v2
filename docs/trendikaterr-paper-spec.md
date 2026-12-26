# TRENDIKATERR paper trading

## Start the paper agent

Run `.\run_servers.ps1 -Action start -Workspace paper` (or use the paper Start shortcut).
The paper agent opens the INDstocks chart in a dedicated Chrome profile. Sign in
there once and save a two-pane layout: **NIFTY 50 spot** and **BANK NIFTY spot**,
both at **1 minute**, with **TRENDIKATERR** and **TTC** enabled. TTC provides the
timestamp cross-check; it does not provide trade signals. The agent opens the
dashboard and chart in adjacent tabs. Keep that Chrome window unminimized.

Open the TRENDIKATERR tab at http://localhost:5174/?workspace=paper for reader
status, the last confirmed label per index, positions and closed trades.
After market close the reader can check the day's table history without
allowing entries. During the session the reader must verify closed candles for
each index independently before it can enter. A chart tab outage, stale or
missing rows, mismatched timestamps, and ambiguous labels block new entries.

## Strategy

- At 09:16 IST, use the signal on the just-closed 09:15 candle if present.
  Otherwise carry forward the latest confirmed BUY or SELL from the chart's
  preceding session. A blank plot is not a signal change.
- BUY buys an ATM CE; SELL buys an ATM PE. Select the nearest valid strike
  to that confirmed spot close using the nearest listed expiry and instrument
  master lot size. Default: one lot per index.
- Hold one option per index. On each new opposite signal close the old
  option first, then open the new one. Ignore repeated same-side labels.
- On a fresh late start before cutoff, validate chart history and enter once
  on the current confirmed side, using the latest closed spot candle for ATM
  selection and a current ask for entry. Never backdate a fill.
- If you stop and start Paper again during the session, an index that already
  completed startup and was flat at restart waits 60 seconds. It can then
  enter once on the latest verified direction at the current ask. A position
  open at restart follows outage-exit handling instead. A chart reconnect
  alone does not trigger a restart entry.
- On a chart or quote failure, cancel pending entries and request an exit for
  an open position on that index. Keep retrying the exit with current bid
  depth, even after the chart recovers. Once flat, wait for a new confirmed
  flip; never re-enter from the recovered history alone.
- At the minute boundary, wait up to eight seconds for a verified table to
  publish the latest closed candle. Do not enter from the older candle.
  For a transient read timeout or delayed snapshot, retry for up to 15 seconds
  from the first failed check before requesting an outage exit. A confirmed
  disconnect, wrong chart or inconsistent labels still trigger immediate
  outage handling. The dashboard shows failed-read counts and the last recovery.
- At 15:15 IST stop entries and request exits. If valid depth is unavailable,
  keep the exit pending and retry; never fabricate a fill.
- Paper fills consume the ask for buys and the bid for exits, for the full
  quantity. Depth without a verified market timestamp is labeled in the UI.
  No broker orders are sent. SQLite history is separate from Supertrend.

## Research recording

The paper agent records verified closed spot OHLC and BUY/SELL/no-signal rows
in `backend/data/trendikaterr_paper/research.sqlite`, with the first verification
time (which can be later than candle close during history recovery). A separate
recorder polls one batched quote about every five seconds while positions are
open, storing full-quantity bid marks or an explicit reason why a mark was
unavailable. The dashboard shows sampled peak and trough in points and rupees,
their timestamps, exit points and giveback. The limits include the actual entry
and exit; unsampled moves may be missed. Recording does not drive trading.

Optional configuration: `TRENDIKATERR_NIFTY_LOTS`,
`TRENDIKATERR_BANKNIFTY_LOTS` and `TRENDIKATERR_ITM_OFFSET` (0 means ATM).
Set these in the environment of the paper launcher before starting it.
