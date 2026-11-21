import type { Position, Trade } from "./api";
import { openScalpFills } from "./openScalpFills";

export interface OpenPositionBasis {
  quantity: number;
  averagePrice: number;
}

// Reconcile executions to the broker's net units before displaying an entry.
// Earlier completed trades and broker day averages do not belong to this basis.
export function openPositionBasis(position: Position, trades: Trade[] | null): OpenPositionBasis | null {
  if (!trades) return null;
  const fills = openScalpFills(position, trades);
  if (!fills?.length) return null;
  const units = fills.reduce((sum, fill) => sum + fill.quantity, 0);
  const averagePrice = fills.reduce((sum, fill) => sum + fill.quantity * fill.price, 0) / units;
  return { quantity: position.order_quantity!, averagePrice };
}

export function openPositionPnl(basis: OpenPositionBasis | null, ltp: number): { value: number; pct: number } | null {
  if (!basis || !Number.isFinite(ltp) || ltp <= 0) return null;
  const value = (ltp - basis.averagePrice) * basis.quantity;
  return { value, pct: value / (basis.averagePrice * Math.abs(basis.quantity)) * 100 };
}
