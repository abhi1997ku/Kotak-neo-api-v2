import type { Position, PositionToken } from "./api";

// Contract units are signed net quantities; never turn a short into a long label.
export function positionQuantity(position: Position): number {
  return position.order_quantity ?? position.qty;
}

export function positionKey(position: Position): string {
  return JSON.stringify([position.exchange_segment || "", position.symbol, position.product || ""]);
}

export function sortPositions(positions: Position[]): Position[] {
  return [...positions].sort((left, right) => positionKey(left).localeCompare(positionKey(right)));
}

export function positionQuantityLabel(position: Position): string {
  const units = positionQuantity(position);
  if (position.exchange_segment?.endsWith("_fo") && Number.isInteger(position.qty) && Math.abs(units) !== Math.abs(position.qty)) {
    const lots = Math.sign(units) * Math.abs(position.qty);
    return `${lots} lots (${units} units)`;
  }
  return `${units} units`;
}

// A broker response permutation or a second product for the same contract must
// not tear down the price socket. Only changes to the subscribed contracts do.
export function positionStreamKey(positions: Position[]): string {
  const tokens = new Map<string, PositionToken>();
  for (const position of positions) {
    if (!positionQuantity(position) || !position.instrument_token || !position.exchange_segment) continue;
    const token = { symbol: position.symbol, exchange_segment: position.exchange_segment, instrument_token: position.instrument_token };
    tokens.set(JSON.stringify([token.exchange_segment, token.instrument_token, token.symbol]), token);
  }
  return JSON.stringify([...tokens.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([, token]) => token));
}
