import type { Trade } from "./api";

export interface ClosedTradeSummary {
  symbol: string;
  product: string;
  exchange_segment: string;
  direction: "LONG" | "SHORT";
  quantity: number;
  average_entry: number;
  average_exit: number;
  realized_pnl: number;
  closed_at: string;
}

export interface ClosedTradeResult {
  trades: ClosedTradeSummary[];
  complete: boolean;
}

type Execution = Trade & { product: string; exchange_segment: string; time: number; identity: string };
type InventoryFill = { remaining: number; price: number };
type Accumulator = ClosedTradeSummary & { entryValue: number; exitValue: number; closedTime: number };

// Reconstruct only confirmed executions. Incomplete history must not produce a
// plausible-looking realized total, including when one product hedges another.
export function summarizeClosedTrades(trades: Trade[]): ClosedTradeResult {
  const incomplete: ClosedTradeResult = { trades: [], complete: false };
  const executions: Execution[] = [];
  const seen = new Map<string, string>();
  for (const trade of trades) {
    const symbol = typeof trade?.symbol === "string" ? trade.symbol.trim().toUpperCase().replace(/-EQ$/, "") : "";
    const product = typeof trade?.product === "string" ? trade.product.trim().toUpperCase() : "";
    const segment = typeof trade?.exchange_segment === "string" ? trade.exchange_segment.trim().toLowerCase() : "";
    const tradeId = typeof trade?.trade_id === "string" ? trade.trade_id.trim() : "";
    const timestamp = typeof trade?.timestamp === "string" ? trade.timestamp.trim() : "";
    const time = Date.parse(timestamp.replace(/^(\d{2})-([A-Za-z]{3})-(\d{4})/, "$2 $1, $3"));
    if (!symbol || !product || !segment || !tradeId || !Number.isFinite(time)
      || !Number.isSafeInteger(trade.qty) || trade.qty <= 0
      || !Number.isFinite(trade.price) || trade.price <= 0
      || !["BUY", "SELL"].includes(trade.side)) return incomplete;

    const identity = JSON.stringify([symbol, product, segment]);
    const executionKey = JSON.stringify([identity, tradeId]);
    const fingerprint = JSON.stringify([trade.side, trade.qty, trade.price, time, trade.order_id || ""]);
    const previous = seen.get(executionKey);
    if (previous !== undefined) {
      if (previous !== fingerprint) return incomplete;
      continue;
    }
    seen.set(executionKey, fingerprint);
    executions.push({ ...trade, symbol, product, exchange_segment: segment, trade_id: tradeId, timestamp, time, identity });
  }
  executions.sort((a, b) => a.time - b.time);

  // The feed can only sequence executions to its timestamp precision. Do not
  // guess which side opened the trade when opposite fills share that timestamp.
  const sidesAtTime = new Map<string, string>();
  for (const trade of executions) {
    const key = JSON.stringify([trade.identity, trade.time]);
    const previous = sidesAtTime.get(key);
    if (previous && previous !== trade.side) return incomplete;
    sidesAtTime.set(key, trade.side);
  }

  const inventories = new Map<string, { long: InventoryFill[]; short: InventoryFill[] }>();
  const realized = new Map<string, Accumulator>();
  for (const trade of executions) {
    const inventory = inventories.get(trade.identity) || { long: [], short: [] };
    inventories.set(trade.identity, inventory);
    const opposite = trade.side === "BUY" ? inventory.short : inventory.long;
    const direction = trade.side === "BUY" ? "SHORT" : "LONG";
    let remaining = trade.qty;
    while (remaining > 0 && opposite.length > 0) {
      const opening = opposite[0];
      const matched = Math.min(remaining, opening.remaining);
      const key = JSON.stringify([trade.identity, direction]);
      const summary = realized.get(key) || {
        symbol: trade.symbol, product: trade.product, exchange_segment: trade.exchange_segment,
        direction, quantity: 0, average_entry: 0, average_exit: 0, realized_pnl: 0,
        closed_at: trade.timestamp, entryValue: 0, exitValue: 0, closedTime: trade.time,
      };
      summary.quantity += matched;
      summary.entryValue += opening.price * matched;
      summary.exitValue += trade.price * matched;
      summary.realized_pnl += (direction === "LONG" ? trade.price - opening.price : opening.price - trade.price) * matched;
      if (!Number.isSafeInteger(summary.quantity) || ![summary.entryValue, summary.exitValue, summary.realized_pnl].every(Number.isFinite)) return incomplete;
      summary.average_entry = summary.entryValue / summary.quantity;
      summary.average_exit = summary.exitValue / summary.quantity;
      if (trade.time >= summary.closedTime) {
        summary.closedTime = trade.time;
        summary.closed_at = trade.timestamp;
      }
      realized.set(key, summary);
      opening.remaining -= matched;
      remaining -= matched;
      if (!opening.remaining) opposite.shift();
    }
    if (remaining) {
      const own = trade.side === "BUY" ? inventory.long : inventory.short;
      own.push({ remaining, price: trade.price });
    }
  }

  return {
    trades: [...realized.values()]
      .sort((a, b) => b.closedTime - a.closedTime
        || JSON.stringify([a.symbol, a.product, a.exchange_segment, a.direction]).localeCompare(JSON.stringify([b.symbol, b.product, b.exchange_segment, b.direction])))
      .map(({ entryValue, exitValue, closedTime, ...summary }) => summary),
    complete: true,
  };
}
