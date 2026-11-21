# Basket orders and multiple position exits

Available in the live workspace. These are individually submitted Kotak orders,
not an exchange-atomic basket. Each leg fills independently. No live order is
sent when adding or selecting a leg; the review form requires explicit submission.

## Basket

Open a Buy/Sell ticket from Search or Option Chain, set quantity and Market/Limit,
then choose **Add to basket**. The basket holds up to 20 distinct contract/product
legs in the current tab. **Review basket** allows price, side, quantity, product,
sequence within each side and removal changes. Baskets automatically put BUY legs
before SELL legs. **Send N real orders** first submits all BUY orders, then waits
up to 60 seconds for every BUY to be fully filled with its resulting position
confirmed. Only then can SELL legs be sent. Quantities and order identities are
checked again before each SELL. A BUY which merely covers an existing short does
not count as a long hedge; cover that short separately first. Sell-only baskets
have no BUY hedge gate. Position-exit batches retain their separate exit behavior.

Rejected, cancelled, ambiguous or timed-out BUY legs stop remaining SELL submissions.
Partial fills do not unlock sells. Pending BUY limits are left in Order Book and
are not automatically cancelled, even when the sell phase is stopped. The review
shows fill progress during the wait. Closing/refreshing the page does not cancel an
already submitted basket; a backend restart stops all unsent legs without replay.
Other contracts can still be traded while the basket waits. Broker margin checks
still apply; BUY-first execution does not guarantee margin availability or fills.

Drafts do not survive a page refresh. Combine repeated contract/product
entries into a single leg. This workflow does not create managed target/stop orders.

## Positions

Select position checkboxes, then **Exit selected**, or choose **Exit all**.
The review contains current open positions, not holdings or pending entry orders.
BUY covers negative net quantities; SELL closes positive quantities. Short covers
are listed first. Acknowledgement does not mean a short is filled before the next
leg is submitted. Each exit uses the full reviewed position and its original
product, segment and instrument token. Market and Limit are available per leg.

The backend checks fresh signed quantities and pending orders, then rechecks each
exit immediately before submission. A changed quantity requires a fresh review.
Pending orders are not automatically cancelled. Managed instruments must be exited
through Managed Trades or have management explicitly released first; otherwise the
batch preflight is blocked. Avoid placing conflicting orders from another terminal
while a batch is being submitted; this terminal cannot lock broker-side actions.

## Results and interrupted submissions

The review shows each broker order ID or a blocked, unknown or not-sent status.
Any failed/uncertain leg stops later submissions; it does not cancel earlier orders.
Check Order Book and Positions for fills, partial fills, rejections and pending limits.
**Check submission status** only reads/reconciles the original batch; it never sends
another order. An uncertain leg is never retried automatically.

Account-scoped request IDs, payloads and submission intent are stored in
`backend/data/batch_orders.sqlite3` before crossing the broker boundary. Do not delete
this database to clear an uncertain trade. Exit reservations prevent another batch,
manual order or managed entry/attachment from acting on an unresolved exit. They
clear only when the matching broker order's terminal result agrees with the fresh
position. An unknown order without matching broker evidence remains blocked.

Restart only the live workspace to load backend changes, when no pending orders or
positions require local monitoring; paper workspace need not be restarted.
