import type { Position } from "./api";
import type { BatchLeg } from "./batchOrders";
import { positionKey, sortPositions } from "./positionDisplay";

export function positionExitLegs(positions: Position[]): BatchLeg[] {
  if (!positions.length || positions.length > 20) throw new Error("Select between 1 and 20 open positions.");
  const identities = new Set<string>();
  const legs = sortPositions(positions).map(position => {
    const key = positionKey(position);
    if (identities.has(key)) throw new Error(`Duplicate position: ${position.symbol}. Refresh Positions before exiting.`);
    identities.add(key);
    const units = position.order_quantity;
    if (!Number.isSafeInteger(units) || !units || !position.instrument_token || !position.exchange_segment || !position.product) {
      throw new Error(`Full position details are unavailable for ${position.symbol}. Refresh Positions before exiting.`);
    }
    return {
      trading_symbol: position.symbol,
      exchange_segment: position.exchange_segment,
      scrip_token: position.instrument_token,
      product: position.product,
      transaction_type: units > 0 ? "SELL" as const : "BUY" as const,
      quantity: Math.abs(units), expected_quantity: units,
      order_type: "MKT" as const,
    };
  });
  // Submit short covers first. Broker acknowledgements do not guarantee fills.
  return legs.sort((a, b) => (a.transaction_type === "BUY" ? 0 : 1) - (b.transaction_type === "BUY" ? 0 : 1));
}
