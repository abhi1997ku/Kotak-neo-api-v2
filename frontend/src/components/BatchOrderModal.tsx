import { useEffect, useRef, useState, type FormEvent } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { batchOrders, prepareBatch, sortedBatchLegs, type BatchLeg, type BatchMode, type BatchResult } from "../services/batchOrders";

interface BatchOrderModalProps {
  mode: BatchMode;
  legs: BatchLeg[];
  onClose: () => void;
  onAttempt?: () => void;
}

export function BatchOrderModal({ mode, legs, onClose, onAttempt }: BatchOrderModalProps) {
  const cache = useQueryClient();
  const [draft, setDraft] = useState(() => sortedBatchLegs(mode, legs.map((leg, index) => ({ ...leg, rowId: index }))));
  const [attempted, setAttempted] = useState(false);
  const [busy, setBusy] = useState(false);
  const [waitingForSubmission, setWaitingForSubmission] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<BatchResult | null>(null);
  const requestId = useRef("");
  if (!requestId.current) requestId.current = crypto.randomUUID();
  const sending = useRef(false);
  const didAttempt = useRef(false);
  const postPending = useRef(false);
  const exiting = mode === "exit";

  useEffect(() => {
    if (!waitingForSubmission) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const controller = new AbortController();
    const poll = async () => {
      try {
        const progress = await batchOrders.status(requestId.current, controller.signal);
        if (!stopped && postPending.current) setResult(progress);
      } catch {
        // The first GET may arrive before the POST has persisted its reference.
        // Progress reads never retry the POST or override its eventual response.
      }
      if (!stopped && postPending.current) timer = setTimeout(poll, 1000);
    };
    timer = setTimeout(poll, 1000);
    return () => { stopped = true; clearTimeout(timer); controller.abort(); };
  }, [waitingForSubmission]);

  function refreshBooks() {
    for (const key of ["positions", "orders", "trade-book", "managed-trades"]) {
      void cache.invalidateQueries({ queryKey: [key] });
    }
  }

  function edit(rowId: number, values: Partial<BatchLeg>) {
    if (didAttempt.current) return;
    setDraft(current => sortedBatchLegs(mode, current.map(leg => leg.rowId === rowId ? { ...leg, ...values } : leg)));
    setError("");
  }

  function move(index: number, direction: number) {
    if (didAttempt.current) return;
    setDraft(current => {
      const updated = [...current];
      const target = index + direction;
      if (target < 0 || target >= updated.length) return current;
      if (updated[index].transaction_type !== updated[target].transaction_type) return current;
      [updated[index], updated[target]] = [updated[target], updated[index]];
      return updated;
    });
  }

  async function submit(event: FormEvent) {
    event.preventDefault();
    if (sending.current || didAttempt.current) return;
    try {
      prepareBatch(mode, draft);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Review the leg details.");
      return;
    }
    sending.current = true;
    didAttempt.current = true;
    setAttempted(true);
    setBusy(true);
    postPending.current = true;
    setWaitingForSubmission(true);
    setError("");
    onAttempt?.();
    try {
      setResult(await batchOrders.submit(requestId.current, mode, draft));
    } catch (err) {
      setError(`${err instanceof Error ? err.message : "Submission response unavailable."} Submission is not being retried. Check batch status and Order Book before placing any replacement order.`);
    } finally {
      postPending.current = false;
      setWaitingForSubmission(false);
      sending.current = false;
      setBusy(false);
      refreshBooks();
    }
  }

  async function checkStatus() {
    if (sending.current) return;
    sending.current = true;
    setBusy(true);
    setError("");
    try {
      setResult(await batchOrders.status(requestId.current));
    } catch (err) {
      setError(`${err instanceof Error ? err.message : "Status unavailable."} No new orders were sent. Check Order Book before placing replacements.`);
    } finally {
      sending.current = false;
      setBusy(false);
      refreshBooks();
    }
  }

  const inputClass = "mt-1 w-full rounded border border-slate-700 bg-slate-800 px-2 py-2 text-sm text-slate-100 disabled:opacity-60";
  const rows = result?.legs || draft;
  return <div className="fixed inset-0 z-[110] flex items-center justify-center bg-slate-950/85 p-4">
    <form onSubmit={submit} role="dialog" aria-modal="true" aria-labelledby="batch-title" className="flex max-h-[90vh] w-full max-w-4xl flex-col rounded-xl border border-slate-700 bg-slate-900 text-slate-100 shadow-2xl">
      <div className="flex items-start justify-between gap-3 border-b border-slate-800 px-5 py-4">
        <div>
          <h2 id="batch-title" className="font-semibold">{exiting ? "Review position exits" : "Review basket"} · Real orders</h2>
          <p className="mt-1 text-xs text-slate-400">{rows.length} legs · Sent one at a time in the displayed order. Each order can fill independently.</p>
        </div>
        <button type="button" disabled={busy} onClick={onClose} aria-label="Close batch review" className="rounded px-2 py-1 text-slate-400 hover:bg-slate-800 disabled:opacity-40">✕</button>
      </div>
      <div className="space-y-3 overflow-y-auto px-5 py-4">
        <p className="rounded bg-amber-500/10 p-3 text-xs text-amber-200">{exiting
          ? "Buys close shorts; sells close longs. Open quantities are checked again before sending. Existing pending orders or managed protection can block an exit."
          : "Review the side, product, quantity and sequence of every leg. A basket does not guarantee that all legs will fill together."} A failed or uncertain leg stops the remaining submissions. Limit orders may stay unfilled.</p>
        {exiting && <p className="text-xs text-slate-400">No pending orders are cancelled automatically. Check Order Book and Managed Trades for any leg that cannot be exited here.</p>}
        {!exiting && <p className="rounded border border-sky-800 bg-sky-950/30 p-3 text-xs text-sky-200">BUY legs first; SELL legs only after all BUY fills are confirmed. Waits up to 60 seconds. Unfilled buys remain in Order Book if stopped; no automatic cancellation. You can reorder legs within each side. Broker margin checks still apply.</p>}
        {!rows.length && <p className="text-sm text-slate-400">No legs in this basket.</p>}
        {rows.map((leg, index) => {
          const item = draft[index];
          const status = result?.legs[index]?.status;
          const acknowledgement = result?.legs[index];
          return <fieldset key={result ? index : item.rowId} disabled={attempted || busy} className="rounded-lg border border-slate-700 p-3">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div><span className="text-xs text-slate-500">{index + 1}. </span><strong className="text-sm">{leg.trading_symbol}</strong><span className="ml-2 text-xs text-slate-500">{leg.exchange_segment}</span></div>
              {!exiting && !attempted && <div className="flex gap-2 text-xs">
                <button type="button" aria-label={`Move leg ${index + 1} up`} disabled={index === 0 || draft[index - 1].transaction_type !== leg.transaction_type} onClick={() => move(index, -1)} className="rounded border border-slate-700 px-2 py-1 disabled:opacity-30">↑</button>
                <button type="button" aria-label={`Move leg ${index + 1} down`} disabled={index === draft.length - 1 || draft[index + 1].transaction_type !== leg.transaction_type} onClick={() => move(index, 1)} className="rounded border border-slate-700 px-2 py-1 disabled:opacity-30">↓</button>
                <button type="button" onClick={() => setDraft(current => current.filter(row => row.rowId !== item.rowId))} className="text-red-300">Remove</button>
              </div>}
            </div>
            {exiting && <p className="mb-2 text-xs text-slate-400">Reviewed net position: {leg.expected_quantity} units</p>}
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-5">
              <label className="text-xs text-slate-400">Side<select aria-label={`Leg ${index + 1} side`} disabled={exiting} value={leg.transaction_type} onChange={e => edit(item.rowId, { transaction_type: e.target.value as "BUY" | "SELL" })} className={inputClass}><option>BUY</option><option>SELL</option></select></label>
              <label className="text-xs text-slate-400">Product<select aria-label={`Leg ${index + 1} product`} disabled={exiting} value={leg.product} onChange={e => edit(item.rowId, { product: e.target.value })} className={inputClass}>{(leg.exchange_segment.endsWith("_fo") ? ["NRML", "MIS"] : ["CNC", "MIS"]).map(product => <option key={product}>{product}</option>)}</select></label>
              <label className="text-xs text-slate-400">Quantity (units)<input aria-label={`Leg ${index + 1} quantity`} disabled={exiting} type="number" min={leg.lot_size || 1} step={leg.lot_size || 1} value={leg.quantity || ""} onChange={e => edit(item.rowId, { quantity: Number(e.target.value) })} className={inputClass} />{!exiting && leg.lot_size && <span className="mt-1 block text-[10px]">1 lot = {leg.lot_size}</span>}</label>
              <label className="text-xs text-slate-400">Order type<select aria-label={`Leg ${index + 1} order type`} value={leg.order_type} onChange={e => edit(item.rowId, { order_type: e.target.value as "MKT" | "L" })} className={inputClass}><option value="MKT">Market</option><option value="L">Limit</option></select></label>
              <label className="text-xs text-slate-400">Limit price<input aria-label={`Leg ${index + 1} limit price`} disabled={leg.order_type === "MKT"} required={leg.order_type === "L"} type="number" min="0.01" step="0.01" value={leg.order_type === "MKT" ? "" : leg.price || ""} placeholder={leg.order_type === "MKT" ? "Market" : "Enter price"} onChange={e => edit(item.rowId, { price: Number(e.target.value) })} className={inputClass} /></label>
            </div>
            {attempted && <div className={`mt-3 text-xs ${status === "ACKNOWLEDGED" || status === "FILLED" ? "text-emerald-300" : "text-amber-200"}`}>
              <strong>{status === "FILLED" ? "Broker confirmed full fill" : status === "ACKNOWLEDGED" ? "Broker acknowledged" : status === "NOT_SENT" ? "Not sent" : status === "BLOCKED" ? "Blocked" : status === "UNKNOWN" ? "Acknowledgement unknown" : busy ? "Waiting for submission status…" : "Check submission status"}</strong>
              {acknowledgement?.order_id && <span> · Order {acknowledgement.order_id}</span>}
              {acknowledgement?.filled_quantity !== undefined && <span> · Filled {acknowledgement.filled_quantity}/{leg.quantity}</span>}
              {acknowledgement?.message && <p className="mt-1">{acknowledgement.message}</p>}
            </div>}
          </fieldset>;
        })}
        {attempted && <p className="break-all text-[10px] text-slate-500">Batch reference: {requestId.current}</p>}
        {result && <p role="status" className="text-sm text-slate-300">{result.state === "WAITING_BUY_FILLS" ? "Waiting for BUY fills before sending SELL legs. " : ""}{result.message || `Batch status: ${result.state}.`} Broker acknowledgement is not a fill. Check Order Book and Positions for execution.</p>}
        {error && <p role="alert" className="rounded bg-red-500/10 p-3 text-sm text-red-300">{error}</p>}
      </div>
      <div className="flex flex-wrap justify-end gap-2 border-t border-slate-800 px-5 py-4">
        <button type="button" disabled={busy} onClick={onClose} className="rounded border border-slate-700 px-4 py-2 text-sm disabled:opacity-40">{attempted ? "Close" : "Cancel"}</button>
        {attempted ? <button type="button" disabled={busy} onClick={() => void checkStatus()} className="rounded bg-slate-700 px-4 py-2 text-sm disabled:opacity-40">{busy ? "Checking…" : "Check submission status"}</button>
          : <button type="submit" disabled={busy || !draft.length || draft.length > 20} className="rounded bg-red-600 px-4 py-2 text-sm font-semibold disabled:opacity-40">{exiting ? `Exit ${draft.length} positions` : `Send ${draft.length} real orders`}</button>}
      </div>
    </form>
  </div>;
}
