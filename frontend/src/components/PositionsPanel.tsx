import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { apiClient, type Position } from "../services/api";
import { positionKey, positionQuantity, positionQuantityLabel, positionStreamKey, sortPositions } from "../services/positionDisplay";
import { summarizeClosedTrades } from "../services/closedPositionPnl";
import { openPositionBasis, openPositionPnl } from "../services/openPositionPnl";
import { TrendingDown, TrendingUp } from "lucide-react";

type LivePositionQuote = { ltp: number; source: "snapshot" | "stream" };
interface PositionsPanelProps {
  onExitPosition: (position: Position) => void;
  onExitPositions?: (positions: Position[]) => void;
}

const normalizeSymbol = (symbol: string) => symbol.toUpperCase().replace(/-EQ$/, "");

export function PositionsPanel({ onExitPosition, onExitPositions }: PositionsPanelProps) {
  const tradeListRef = useRef<HTMLDivElement>(null);
  const [tradeListMaxHeight, setTradeListMaxHeight] = useState<number | null>(null);
  const [selectedKeys, setSelectedKeys] = useState<Set<string>>(() => new Set());
  const { data, isLoading, error } = useQuery({
    queryKey: ["positions"],
    queryFn: () => apiClient.getPositions(),
    refetchInterval: 5000,
  });
  const rawPositions = useMemo(() => sortPositions((data?.positions || []).filter(position => positionQuantity(position) !== 0)), [data?.positions]);
  const selectedPositions = rawPositions.filter(position => selectedKeys.has(positionKey(position)));
  useEffect(() => {
    const openKeys = new Set(rawPositions.map(positionKey));
    setSelectedKeys(current => [...current].every(key => openKeys.has(key)) ? current : new Set([...current].filter(key => openKeys.has(key))));
  }, [rawPositions]);
  const { data: tradeData, isError: tradeBookError } = useQuery({
    queryKey: ["trade-book"],
    queryFn: () => apiClient.getTradeBook(),
    refetchInterval: 10000,
  });
  const closedResult = useMemo(() => summarizeClosedTrades(tradeData?.trades || []), [tradeData?.trades]);
  const closedTrades = tradeBookError ? [] : closedResult.trades;
  const openBases = useMemo(() => new Map(rawPositions.map(position => [
    positionKey(position), openPositionBasis(position, tradeBookError ? null : tradeData?.trades ?? null),
  ])), [rawPositions, tradeData?.trades, tradeBookError]);

  const positionTokenKey = positionStreamKey(rawPositions);
  const [liveQuotes, setLiveQuotes] = useState<Record<string, LivePositionQuote>>({});
  const [feedState, setFeedState] = useState("waiting");

  useEffect(() => {
    const tokens = JSON.parse(positionTokenKey) as Array<{
      symbol: string;
      exchange_segment: string;
      instrument_token: string;
    }>;
    setLiveQuotes({});
    if (tokens.length === 0) {
      setFeedState("unavailable");
      return;
    }

    let stopped = false;
    let unauthorized = false;
    let reconnectTimer: number | undefined;
    let socket: WebSocket | undefined;

    const connect = () => {
      if (stopped) return;
      setFeedState("connecting");
      socket = apiClient.createPositionStream(tokens);
      socket.onopen = () => setFeedState("connecting");
      socket.onmessage = (message) => {
        let event: any;
        try {
          event = JSON.parse(message.data);
        } catch {
          return;
        }
        if (event.type === "status") {
          if (event.state === "unauthorized") {
            unauthorized = true;
            window.dispatchEvent(new Event("kotak:unauthorized"));
          }
          if (event.state === "error") setFeedState("unavailable");
          else if (event.state === "connected") setFeedState("connected");
          return;
        }
        if (event.type !== "quote" || typeof event.symbol !== "string" || !(Number(event.ltp) > 0)) return;

        setLiveQuotes((current) => ({
          ...current,
          [normalizeSymbol(event.symbol)]: {
            ltp: Number(event.ltp),
            source: event.source === "stream" ? "stream" : "snapshot",
          },
        }));
        if (event.source === "stream") setFeedState("live");
      };
      socket.onerror = () => setFeedState("reconnecting");
      socket.onclose = () => {
        if (stopped || unauthorized) return;
        setFeedState("reconnecting");
        reconnectTimer = window.setTimeout(connect, 3000);
      };
    };

    connect();
    return () => {
      stopped = true;
      if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
      socket?.close();
    };
  }, [positionTokenKey]);

  useLayoutEffect(() => {
    const list = tradeListRef.current;
    if (!list) return;

    const measureVisibleRows = () => {
      const cards = list.querySelectorAll<HTMLElement>("[data-position-card]");
      if (cards.length <= 4) {
        setTradeListMaxHeight((current) => current === null ? current : null);
        return;
      }
      const listTop = list.getBoundingClientRect().top;
      const fourthCardBottom = cards[3].getBoundingClientRect().bottom;
      const nextHeight = Math.ceil(fourthCardBottom - listTop);
      setTradeListMaxHeight((current) => current === nextHeight ? current : nextHeight);
    };

    measureVisibleRows();
    const observer = new ResizeObserver(measureVisibleRows);
    observer.observe(list);
    list.querySelectorAll<HTMLElement>("[data-position-card]").forEach((card) => observer.observe(card));
    window.addEventListener("resize", measureVisibleRows);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", measureVisibleRows);
    };
  }, [rawPositions, closedTrades]);

  if (isLoading) {
    return (
      <div className="flex min-h-36 flex-col rounded-xl border border-slate-800 bg-slate-900 p-4">
        <h3 className="mb-3 text-sm uppercase tracking-wide text-slate-400">Positions</h3>
        <div className="flex flex-1 items-center justify-center text-center text-sm text-slate-500">Loading...</div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="flex min-h-36 flex-col rounded-xl border border-slate-800 bg-slate-900 p-4">
        <h3 className="mb-3 text-sm uppercase tracking-wide text-slate-400">Positions</h3>
        <div className="flex flex-1 items-center rounded bg-red-500/10 p-2 text-xs text-red-300">
          {error instanceof Error ? error.message : "Error loading positions"}
        </div>
      </div>
    );
  }

  const positions = rawPositions;
  const openPnlResult = positions.reduce((result, position) => {
    const ltp = liveQuotes[normalizeSymbol(position.symbol)]?.ltp || position.current_price || 0;
    const pnl = openPositionPnl(openBases.get(positionKey(position)) ?? null, ltp);
    if (pnl) result.value += pnl.value;
    else result.complete = false;
    return result;
  }, { value: 0, complete: true });
  const closedPnl = tradeData && !tradeBookError && closedResult.complete
    ? closedTrades.reduce((total, trade) => total + trade.realized_pnl, 0)
    : null;
  const dayPnl = closedPnl !== null && openPnlResult.complete
    ? closedPnl + openPnlResult.value
    : null;
  const pnlLabel = (value: number | null) => value === null
    ? "—"
    : `${value > 0 ? "+" : value < 0 ? "-" : ""}₹${Math.abs(value).toFixed(2)}`;
  const pnlColor = (value: number | null) => value === null
    ? "text-slate-400"
    : value >= 0 ? "text-emerald-400" : "text-red-400";
  const displayedTradeCount = positions.length + closedTrades.length;
  const shouldScrollTrades = displayedTradeCount > 4;

  return (
    <div className="flex flex-col overflow-hidden rounded-xl border border-slate-800 bg-slate-900 p-4">
      <div className="mb-3 flex shrink-0 items-center justify-between">
        <h3 className="text-sm uppercase tracking-wide text-slate-400">Positions</h3>
        {positions.length > 0 && (
          <span className={`text-[10px] font-semibold uppercase tracking-wide ${feedState === "live" ? "text-emerald-400" : "text-slate-500"}`}>
            {feedState === "live" ? "Live LTP" : feedState === "connecting" || feedState === "reconnecting" ? "Connecting LTP" : "LTP unavailable"}
          </span>
        )}
      </div>
      {onExitPositions && positions.length > 0 && <div className="mb-3 flex flex-wrap items-center gap-3 text-xs">
        <label className="flex items-center gap-2"><input type="checkbox" aria-label="Select all open positions" checked={selectedPositions.length === positions.length} onChange={event => setSelectedKeys(event.target.checked ? new Set(rawPositions.map(positionKey)) : new Set())} />Select all</label>
        <button type="button" disabled={!selectedPositions.length} onClick={() => onExitPositions(selectedPositions)} className="rounded border border-red-700 px-3 py-2 text-red-200 disabled:opacity-40">Exit selected ({selectedPositions.length})</button>
        <button type="button" onClick={() => onExitPositions(rawPositions)} className="rounded bg-red-800 px-3 py-2 text-white">Exit all ({positions.length})</button>
        <span className="text-slate-400">Review quantities and prices before sending.</span>
      </div>}
      <div className="mb-3 grid shrink-0 grid-cols-3 gap-2 rounded-lg border border-slate-800 bg-slate-950/70 px-3 py-2 text-xs">
        <div>
          <p className="text-[10px] uppercase tracking-wide text-slate-500">Open P&amp;L</p>
          <p className={`mt-0.5 font-semibold tabular-nums ${openPnlResult.complete ? pnlColor(openPnlResult.value) : "text-slate-400"}`}>
            {pnlLabel(openPnlResult.complete ? openPnlResult.value : null)}
          </p>
        </div>
        <div>
          <p className="text-[10px] uppercase tracking-wide text-slate-500">Closed P&amp;L</p>
          <p className={`mt-0.5 font-semibold tabular-nums ${pnlColor(closedPnl)}`}>{pnlLabel(closedPnl)}</p>
        </div>
        <div>
          <p className="text-[10px] uppercase tracking-wide text-slate-500">Day P&amp;L</p>
          <p className={`mt-0.5 font-semibold tabular-nums ${pnlColor(dayPnl)}`}>{pnlLabel(dayPnl)}</p>
        </div>
        <p className="col-span-3 text-[9px] leading-3 text-slate-500">Open + closed gross P&amp;L; charges excluded. Open P&amp;L uses remaining entry fills (FIFO), excluding earlier closed trades.</p>
      </div>
      {(!openPnlResult.complete || closedPnl === null) && <p role="status" className="mb-3 text-xs text-amber-200">
        {tradeBookError ? "Execution history refresh failed." : "Waiting for matching execution history or LTP."} P&amp;L is pending until fills reconcile with open quantity.
      </p>}
      {positions.length === 0 && closedTrades.length === 0 ? (
        <div className="py-8 text-center text-sm text-slate-500">No open positions</div>
      ) : (
        <div
          ref={tradeListRef}
          style={shouldScrollTrades && tradeListMaxHeight !== null ? { maxHeight: `${tradeListMaxHeight}px` } : undefined}
          className={`min-h-0 space-y-2 pr-1 ${shouldScrollTrades ? "overflow-y-auto" : ""}`}
        >
          {positions.length > 0 && <section aria-label="Open positions" className="space-y-2">
            {positions.map((pos: Position) => {
            const basis = openBases.get(positionKey(pos)) ?? null;
            const averagePrice = basis?.averagePrice ?? null;
            const quote = liveQuotes[normalizeSymbol(pos.symbol)];
            const ltp = quote?.ltp || pos.current_price || 0;
            const pnlQuantity = positionQuantity(pos);
            const calculatedPnl = openPositionPnl(basis, ltp);
            const pnl = calculatedPnl?.value ?? null;
            const pnlPct = calculatedPnl?.pct ?? null;
            const quantityLabel = positionQuantityLabel(pos);

            return (
              <div data-position-card key={positionKey(pos)} className="flex items-center justify-between rounded-lg border border-slate-700 bg-slate-800 p-3 text-sm">
                {onExitPositions && <input type="checkbox" aria-label={`Select ${pos.symbol} ${pos.product || ""} ${pos.exchange_segment || ""}`} checked={selectedKeys.has(positionKey(pos))} onChange={event => {
                  const checked = event.target.checked;
                  setSelectedKeys(current => { const next = new Set(current); if (checked) next.add(positionKey(pos)); else next.delete(positionKey(pos)); return next; });
                }} className="mr-3" />}
                <div>
                  <p className="font-medium">{pos.symbol} <span className={`text-[10px] ${pnlQuantity < 0 ? "text-red-300" : "text-emerald-300"}`}>{pnlQuantity < 0 ? "SHORT" : "LONG"}</span></p>
                  <p className="text-xs text-slate-400">
                    {quantityLabel} &middot; Open entry avg {averagePrice !== null ? <> &#8377;{averagePrice.toFixed(2)}</> : "pending"}
                  </p>
                  <p className="mt-1 text-xs text-slate-300">
                    LTP {ltp > 0 ? <> &#8377;{ltp.toFixed(2)}</> : "pending"}
                    {quote?.source === "stream" && <span className="ml-1 text-emerald-400">LIVE</span>}
                    {quote?.source === "snapshot" && <span className="ml-1 text-slate-500">QUOTE</span>}
                  </p>
                </div>
                <div className="text-right">
                  <div className={`flex items-center justify-end gap-1 font-semibold ${pnlColor(pnl)}`}>
                    {pnl !== null && (pnl >= 0 ? <TrendingUp size={14} /> : <TrendingDown size={14} />)}
                    {pnlLabel(pnl)}
                  </div>
                  <p className={`text-xs ${pnlColor(pnl)}`}>
                    {pnlPct === null ? "P&L pending" : `${pnlPct > 0 ? "+" : ""}${pnlPct.toFixed(2)}%`}
                  </p>
                  <button
                    type="button"
                    onClick={() => onExitPosition(pos)}
                    className="mt-1 rounded border border-red-800/80 px-2 py-1 text-[10px] font-semibold text-red-300 hover:bg-red-900/30"
                  >
                    Exit
                  </button>
                </div>
              </div>
            );
            })}
          </section>}
          {closedTrades.length > 0 && <section aria-label="Closed trades" className="space-y-2">
            <h4 className="pt-2 text-[10px] font-semibold uppercase tracking-wide text-slate-400">Closed trades</h4>
            <p className="text-[10px] text-slate-500">Realized P&amp;L from matched fills; charges are excluded.</p>
            {closedTrades.map((trade) => {
              const isProfit = trade.realized_pnl >= 0;
              const pnlPct = trade.average_entry > 0 ? trade.realized_pnl / (trade.average_entry * trade.quantity) * 100 : 0;
              return (
                <div data-position-card key={JSON.stringify([trade.symbol, trade.exchange_segment, trade.product, trade.direction])} className="flex items-center justify-between gap-2 rounded-lg border border-slate-700 bg-slate-800/70 p-3 text-sm">
                  <div className="min-w-0">
                    <p className="truncate font-medium">{trade.symbol} <span className="text-[10px] text-slate-400">{trade.direction} · CLOSED</span></p>
                    <p className="mt-1 text-xs text-slate-400">{trade.quantity} units · Avg {trade.average_entry.toFixed(2)} → {trade.average_exit.toFixed(2)}</p>
                    <p className="mt-1 text-[10px] text-slate-500">{trade.closed_at}</p>
                  </div>
                  <div className={`shrink-0 text-right font-semibold tabular-nums ${isProfit ? "text-emerald-400" : "text-red-400"}`}>
                    <p>{trade.realized_pnl > 0 ? "+" : trade.realized_pnl < 0 ? "-" : ""}&#8377;{Math.abs(trade.realized_pnl).toFixed(2)}</p>
                    <p className="text-xs">{pnlPct > 0 ? "+" : ""}{pnlPct.toFixed(2)}%</p>
                  </div>
                </div>
              );
            })}
          </section>}
        </div>
      )}
    </div>
  );
}
