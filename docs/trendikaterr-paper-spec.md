# TRENDIKATERR UI-driven paper trading

Status: requirements collected; live UI reader not validated or implemented.

## Confirmed requirements

- Source: https://www.indstocks.com/app/tv?theme=light, private TRENDIKATERR indicator, settings shown as `11`.
- User confirmed BUY/SELL labels remain with TTC hidden.
- Monitor individual NIFTY CE and PE option charts on the 1-minute timeframe, not the index chart.
- Select ATM using the opening NIFTY market price; retain those strikes for the day. Use the nearest listed expiry, including expiry today. Resolve actual contracts and lot sizes from instrument data.
- BUY on a contract's chart buys that contract; SELL closes that contract. No automatic opposite-option purchase. This supersedes the earlier close-and-reverse instruction.
- CE and PE are independent; both may be open simultaneously, 3 lots each. Repeated BUY labels must not add to an existing position.
- Act only on signals confirmed after their candle closes. Entries begin at 09:16 IST.
- No strategy stop-loss or target. Close on that contract's SELL, or at 15:15 IST; no new entries at or after cutoff.
- Use fresh INDstocks bid/ask and available depth for simulated fills of all 3 lots, not LTP. No broker orders.
- A pending BUY waits for adequate quotes/depth until SELL or cutoff, subject to reader health and startup/recovery restrictions.
- Start/reconnect: wait for a new confirmed BUY; do not enter using an earlier signal.
- Reader outage: flag visibly, block entries, retain open positions until recovery or cutoff.
- On recovery, a missed SELL for an open position requests exit at the current fresh quote, never a historical fill price.
- The reader must accommodate a minimized Chrome window and an inactive chart tab. This supersedes the earlier visible-window assumption. The browser and chart tabs must remain open; closing the browser or computer sleep is not background operation.
- Use local reading without paid AI tokens. Prefer accessible chart text if available; otherwise evaluate local image recognition.

## Engineering requirements and remaining validation

- Verify contract identity, timeframe, indicator identity, candle timestamp, and closed-bar status together before accepting an observation.
- Distinguish signal appearance time from candle time; store both. Do not assume historical labels prove real-time availability or absence of repainting.
- Persist observed signals, deduplication keys, pending intents, fills, open positions and history in SQLite for restart recovery and review.
- Fail closed on ambiguous chart recognition; never infer a BUY from line/background colour alone.
- At cutoff, cancel pending buys and request exits. If executable depth is unavailable, retain a visible pending exit and retry; do not fabricate a 15:15 fill.
- Validate actual reader access before claiming automatic chart switching, ATM selection or unattended operation works.
- Validate chart updates and signal timestamp detection with the window minimized and with another tab active. Foreground screen coordinates/screenshots alone cannot satisfy this requirement. Investigate a browser-attached local reader with chart-render capture or accessible chart data; do not assume private indicator data is exposed. Detect stale/frozen chart observations and apply the confirmed outage rules. Do not silently restore/focus the user's window to claim background support.
- Validate quote freshness, depth size units, contract lot size and fill accounting against existing market-data components.
- Fee reporting and opening-price fallback on late startup are not yet specified.

## Inspection blocker

On 2026-11-09, native desktop access returned `Computer Use native pipe is unavailable` and browser inventory returned `The browser access host is unavailable`. No accessible apps or browser tabs were returned. The supplied screenshot establishes visual labels but cannot establish machine-readable timestamps or real-time detection reliability. No paper strategy has been activated by this specification.
