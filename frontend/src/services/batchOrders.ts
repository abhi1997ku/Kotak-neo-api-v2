import { API_BASE_URL } from "./api";

export type BatchMode = "basket" | "exit";

export interface BatchLeg {
  exchange_segment: string;
  product: string;
  order_type: "MKT" | "L";
  transaction_type: "BUY" | "SELL";
  quantity: number;
  price?: number;
  trading_symbol: string;
  scrip_token: string;
  expected_quantity?: number;
  /** UI only; contract size is validated again against the broker master. */
  lot_size?: number;
}

export interface BatchLegResult extends BatchLeg {
  status: "PENDING" | "ACKNOWLEDGED" | "FILLED" | "BLOCKED" | "UNKNOWN" | "NOT_SENT";
  order_id?: string;
  message?: string;
  filled_quantity?: number;
}

// Preserve each side's reviewed sequence while putting every BUY ahead of SELL.
// Exit reviews keep their existing order; this gate applies only to baskets.
export function sortedBatchLegs<T extends Pick<BatchLeg, "transaction_type">>(mode: BatchMode, legs: readonly T[]): T[] {
  if (mode === "exit") return [...legs];
  return [...legs].sort((left, right) => Number(left.transaction_type === "SELL") - Number(right.transaction_type === "SELL"));
}

export interface BatchResult {
  request_id: string;
  mode: BatchMode;
  state: string;
  legs: BatchLegResult[];
  message?: string;
}

// Keep UI metadata out of the broker request and validate before recording an
// attempted submission. The server independently rechecks every leg.
export function prepareBatch(mode: BatchMode, legs: BatchLeg[]) {
  if (!legs.length || legs.length > 20) throw new Error("Choose between 1 and 20 legs.");
  const identities = new Set<string>();
  return sortedBatchLegs(mode, legs).map((leg, index) => {
    const label = `Leg ${index + 1} (${leg.trading_symbol || "no contract"})`;
    if (!leg.trading_symbol?.trim() || !leg.scrip_token?.trim()) throw new Error(`${label}: select a contract with its instrument token.`);
    if (!["nse_cm", "bse_cm", "nse_fo", "bse_fo"].includes(leg.exchange_segment)) throw new Error(`${label}: exchange segment is unavailable.`);
    if (!["CNC", "MIS", "NRML"].includes(leg.product)) throw new Error(`${label}: select a valid product.`);
    if ((leg.exchange_segment.endsWith("_fo") && leg.product === "CNC") || (leg.exchange_segment.endsWith("_cm") && leg.product === "NRML")) throw new Error(`${label}: use MIS/NRML for derivatives or MIS/CNC for equities.`);
    if (!["BUY", "SELL"].includes(leg.transaction_type)) throw new Error(`${label}: select Buy or Sell.`);
    if (!Number.isSafeInteger(leg.quantity) || leg.quantity <= 0) throw new Error(`${label}: quantity must be a positive whole number of units.`);
    if (!["MKT", "L"].includes(leg.order_type)) throw new Error(`${label}: choose Market or Limit.`);
    if (leg.order_type === "L" && (!Number.isFinite(leg.price) || leg.price! <= 0)) throw new Error(`${label}: enter a positive limit price.`);
    if (leg.order_type === "L" && leg.exchange_segment.endsWith("_fo") && Math.abs(leg.price! * 20 - Math.round(leg.price! * 20)) > 0.000001) throw new Error(`${label}: derivative limit prices must be multiples of 0.05.`);
    if (mode === "basket" && leg.exchange_segment.endsWith("_fo")) {
      if (!Number.isSafeInteger(leg.lot_size) || leg.lot_size! <= 0) throw new Error(`${label}: lot size is unavailable. Select the contract again.`);
      if (leg.quantity % leg.lot_size! !== 0) throw new Error(`${label}: quantity must be a multiple of ${leg.lot_size} units.`);
    }
    if (mode === "exit") {
      if (!Number.isSafeInteger(leg.expected_quantity) || !leg.expected_quantity) throw new Error(`${label}: refresh positions to obtain the signed open quantity.`);
      if (leg.quantity !== Math.abs(leg.expected_quantity!)) throw new Error(`${label}: exit quantity must equal the reviewed open quantity.`);
      if (leg.transaction_type !== (leg.expected_quantity! > 0 ? "SELL" : "BUY")) throw new Error(`${label}: exit side does not match the open position.`);
    }
    const identity = JSON.stringify([leg.exchange_segment, leg.trading_symbol, leg.product]);
    if (identities.has(identity)) throw new Error(`${label}: the same contract and product appears twice. Combine its quantity into one leg.`);
    identities.add(identity);
    return {
      exchange_segment: leg.exchange_segment,
      product: leg.product,
      order_type: leg.order_type,
      transaction_type: leg.transaction_type,
      quantity: leg.quantity,
      ...(leg.order_type === "L" ? { price: leg.price } : {}),
      trading_symbol: leg.trading_symbol,
      scrip_token: leg.scrip_token,
      ...(mode === "exit" ? { expected_quantity: leg.expected_quantity } : {}),
    };
  });
}

async function request(path: string, options?: RequestInit): Promise<BatchResult> {
  const response = await fetch(`${API_BASE_URL}/orders/batch${path}`, {
    ...options,
    headers: { "Content-Type": "application/json" },
  });
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    if (response.status === 401) window.dispatchEvent(new Event("kotak:unauthorized"));
    const detail = body?.detail;
    const message = typeof detail === "string" ? detail : Array.isArray(detail)
      ? detail.map(item => item.msg || "Invalid batch field").join("; ") : `HTTP ${response.status}`;
    throw new Error(message);
  }
  if (!body || !Array.isArray(body.legs) || typeof body.request_id !== "string") {
    throw new Error("The server did not return a recognizable batch acknowledgement.");
  }
  return body;
}

export const batchOrders = {
  submit(requestId: string, mode: BatchMode, legs: BatchLeg[]) {
    const payload = { request_id: requestId, mode, legs: prepareBatch(mode, legs) };
    return request("", { method: "POST", body: JSON.stringify(payload) });
  },
  status(requestId: string, signal?: AbortSignal) {
    return request(`/${encodeURIComponent(requestId)}`, { method: "GET", signal });
  },
};
