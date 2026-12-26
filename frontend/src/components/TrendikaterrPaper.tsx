import { optionTradeCharges, roundMoney } from "./paperOptionCharges";
import { useEffect, useState } from "react";
import { API_BASE_URL } from "../services/api";

type Signal = { index: string; side: string; candle_at: string; closed_at: string };
type Fill = { price: number; quantity: number; market_time_verified: boolean };
type Excursion = {
  marks: number; gaps: number;
  peak_points: number; peak_pnl: number; peak_at: string;
  trough_points: number; trough_pnl: number; trough_at: string;
  giveback_points: number | null;
};
type Position = { id: string; contract: { symbol: string; code: string }; entry_fill: Fill; signal: Signal; entered_at: string; excursion?: Excursion };
type Trade = Position & { exited_at: string; exit_fill: Fill; exit_reason: string; interruption_reason?: string | null; interruption_attempts?: number | null; gross_pnl: number };
type Dashboard = {
  fills_enabled: boolean;
  config: { nifty_lots: number; banknifty_lots: number; itm_offset: number | null };
  symbols: Record<string, { reader_status: string; status: string; last_signal: Signal | null; position: Position | null; exit_reason?: string | null; interruption_reason?: string | null; reader_recovery?: { at: string; attempts: number } }>;
  trades: Trade[];
};
type ExitMark = { price: number; receivedAt: string } | { reason: string };
type DepthLevel = Partial<Record<"buy" | "sell", { price?: unknown; quantity?: unknown }>>;
type QuoteResponse = {
  received_at?: string;
  request_timing?: { http_seconds?: number };
  data?: Record<string, { market_depth?: Record<string, unknown> }>;
};
const MAX_QUOTE_AGE_MS = 3000;
const money = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
function tradeCharges(trade: Trade) {
  return optionTradeCharges(trade.gross_pnl, trade.entry_fill.price, trade.exit_fill.price, trade.entry_fill.quantity);
}
const sessionDate = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Kolkata", year: "numeric", month: "2-digit", day: "2-digit",
});
const sessionClock = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Kolkata", hourCycle: "h23", hour: "2-digit", minute: "2-digit",
});

const formatTime = (value: string) => new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata", dateStyle: "medium", timeStyle: "medium",
}).format(new Date(value)) + " IST";

function fillText(fill: Fill) {
  return `${fill.quantity} @ ₹${fill.price.toFixed(2)}${fill.market_time_verified ? "" : " (depth time unverified)"}`;
}

function depthNumber(value: unknown): number {
  if (typeof value === "number") return value;
  if (typeof value !== "string") return NaN;
  const normalized = value.replace(/,/g, "").trim();
  return normalized ? Number(normalized) : NaN;
}

function readBook(levels: DepthLevel[], side: "buy" | "sell") {
  const book: { price: number; quantity: number }[] = [];
  for (const level of levels) {
    const part = level?.[side];
    const price = depthNumber(part?.price);
    const quantity = depthNumber(part?.quantity);
    if (!Number.isFinite(price) || price < 0 || !Number.isSafeInteger(quantity)
      || quantity < 0 || (price === 0 && quantity > 0)) {
      throw new Error("invalid market depth");
    }
    if (quantity === 0) continue;
    const previous = book[book.length - 1];
    if (previous && (side === "buy" ? price >= previous.price : price <= previous.price)) {
      throw new Error("invalid market depth");
    }
    book.push({ price, quantity });
  }
  if (!book.length) throw new Error(side === "buy" ? "no bid depth" : "no ask depth");
  return book;
}

function markExit(position: Position, quote: QuoteResponse): ExitMark {
  const receivedAt = quote.received_at;
  const age = receivedAt ? Date.now() - Date.parse(receivedAt) : NaN;
  const requestDuration = quote.request_timing?.http_seconds ?? NaN;
  if (!receivedAt || !Number.isFinite(age) || age < -500 || age > MAX_QUOTE_AGE_MS
    || !Number.isFinite(requestDuration) || requestDuration < 0 || requestDuration > 3) {
    return { reason: "quote is missing or stale" };
  }
  try {
    const code = position.contract.code;
    const depth = quote.data?.[code]?.market_depth;
    const nested = depth?.[code] as { depth?: unknown } | undefined;
    const levels = nested?.depth ?? depth?.depth;
    if (!Array.isArray(levels)) throw new Error("market depth is unavailable");
    const bids = readBook(levels as DepthLevel[], "buy");
    const asks = readBook(levels as DepthLevel[], "sell");
    if (bids[0].price > asks[0].price) throw new Error("invalid market depth");
    const quantity = position.entry_fill.quantity;
    if (!Number.isSafeInteger(quantity) || quantity <= 0) throw new Error("invalid position quantity");
    let remaining = quantity;
    let value = 0;
    for (const bid of bids) {
      const take = Math.min(remaining, bid.quantity);
      value += bid.price * take;
      remaining -= take;
      if (remaining === 0) return { price: value / quantity, receivedAt };
    }
    return { reason: "not enough bid depth for the full position" };
  } catch (error) {
    return { reason: error instanceof Error ? error.message : "market depth is unavailable" };
  }
}

function RunningPnl({ position, mark }: { position: Position; mark?: ExitMark }) {
  if (!mark || "reason" in mark) {
    return <p className="text-sm text-slate-300">
      Running P&amp;L: {mark && "reason" in mark ? `unavailable (${mark.reason})` : "waiting for bid depth"}
    </p>;
  }
  const pnl = (mark.price - position.entry_fill.price) * position.entry_fill.quantity;
  return <>
    <p>
      Running P&amp;L:{" "}
      <strong className={pnl < 0 ? "text-red-300" : pnl > 0 ? "text-emerald-300" : ""}>
        {pnl > 0 ? "+" : ""}{money.format(pnl)}
      </strong>
      {" · Estimated sell price "}{money.format(mark.price)}
    </p>
    <p className="text-sm text-slate-400">Quote received {formatTime(mark.receivedAt)} · Depth time unverified · Before charges</p>
  </>;
}

function TradeRange({ position }: { position: Position }) {
  const range = position.excursion;
  if (!range) return <p className="text-xs text-slate-400">Trade range not recorded yet</p>;
  return <div className="text-xs text-slate-300">
    <p>Peak: {range.peak_points.toFixed(2)} pts ({money.format(range.peak_pnl)}) · {formatTime(range.peak_at)}</p>
    <p>Trough: {range.trough_points.toFixed(2)} pts ({money.format(range.trough_pnl)}) · {formatTime(range.trough_at)}</p>
    <p>{range.marks} bid samples · {range.gaps} gaps
      {range.giveback_points !== null && ` · Giveback: ${range.giveback_points.toFixed(2)} pts`}
    </p>
  </div>;
}

export default function TrendikaterrPaper() {
  const [data, setData] = useState<Dashboard>();
  const [error, setError] = useState("");
  const [marks, setMarks] = useState<Record<string, ExitMark>>({});
  const [showHistory, setShowHistory] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let quoteRequest: AbortController | undefined;
    async function refresh() {
      try {
        const response = await fetch(`${API_BASE_URL}/paper/trendikaterr`, {
          signal: controller.signal, cache: "no-store",
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const snapshot = await response.json() as Dashboard;
        setData(snapshot);
        setError("");
        const positions = Object.values(snapshot.symbols)
          .map(item => item.position).filter((position): position is Position => position !== null);
        if (!positions.length) {
          setMarks({});
        } else {
          const request = new AbortController();
          quoteRequest = request;
          const timeout = setTimeout(() => request.abort(), MAX_QUOTE_AGE_MS);
          const codes = [...new Set(positions.map(position => position.contract.code))];
          try {
            const quotes = await fetch(`${API_BASE_URL}/paper-data/indstocks/quotes?codes=${encodeURIComponent(codes.join(","))}`, {
              signal: request.signal, cache: "no-store",
            });
            if (!quotes.ok) throw new Error(`HTTP ${quotes.status}`);
            const book = await quotes.json() as QuoteResponse;
            if (!controller.signal.aborted) {
              setMarks(Object.fromEntries(positions.map(position => [position.id, markExit(position, book)])));
            }
          } catch {
            if (!controller.signal.aborted) {
              setMarks(Object.fromEntries(positions.map(position => [position.id, { reason: "quote unavailable" }])));
            }
          } finally {
            clearTimeout(timeout);
            quoteRequest = undefined;
          }
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          setError(`Strategy status unavailable: ${String(error)}`);
          setMarks({});
        }
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(refresh, 2000);
      }
    }
    void refresh();
    return () => { controller.abort(); quoteRequest?.abort(); clearTimeout(timer); };
  }, []);

  const now = new Date();
  const afterMarket = sessionClock.format(now) >= "15:30";
  const ledgerDate = sessionDate.format(afterMarket ? new Date(now.getTime() + 86400000) : now);
  const today = sessionDate.format(now);
  const totals = { cumulative: 0, NIFTY: 0, BANKNIFTY: 0, day: 0 };
  for (const trade of data?.trades ?? []) {
    const { net } = tradeCharges(trade);
    totals.cumulative += net;
    if (trade.signal.index === "NIFTY" || trade.signal.index === "BANKNIFTY") {
      totals[trade.signal.index] += net;
    }
    if (sessionDate.format(new Date(trade.exited_at)) === today) totals.day += net;
  }
  const trades = data?.trades.filter(trade => showHistory || sessionDate.format(new Date(trade.exited_at)) === ledgerDate) ?? [];
  return <>
    <p role="status" className="text-sm text-amber-300">
      {error ? `Data delayed · ${error}` : data?.fills_enabled ? "Confirmed signals only. Simulated fills." : "New entries disabled until the chart reader is verified."}
    </p>
    {data && <>
      <p className="text-sm text-slate-300">
        {data.config.itm_offset ? `${data.config.itm_offset} strikes ITM` : "ATM"} · NIFTY {data.config.nifty_lots} lot(s) · BANKNIFTY {data.config.banknifty_lots} lot(s)
      </p>
      <div className="grid gap-3 md:grid-cols-2">
        {Object.entries(data.symbols).map(([name, item]) => <section key={name} className="space-y-1 rounded border border-slate-700 p-3">
          <h3 className="font-semibold">{name}</h3>
          {item.status === "Waiting for verified chart data; new entries blocked" || item.reader_status === "Chart reader heartbeat expired"
            ? <p role="status" className="text-amber-300"><strong>Data delayed</strong> · {item.reader_status}</p>
            : <p>{item.reader_status}</p>}
          {item.reader_status !== item.status && <p>{item.status}</p>}
          {item.reader_recovery && <p className="text-sm text-slate-400">
            Last chart recovery: {formatTime(item.reader_recovery.at)} · {item.reader_recovery.attempts} failed read(s)
          </p>}
          <p>{item.last_signal
            ? `Last confirmed: ${item.last_signal.side} · candle ${formatTime(item.last_signal.candle_at)} · closed ${formatTime(item.last_signal.closed_at)}`
            : "No confirmed signal"}</p>
          <p>{item.position ? <>
            <strong className="text-emerald-300">Open position:</strong>{" "}
            {item.position.contract.symbol} · {fillText(item.position.entry_fill)} · {formatTime(item.position.entered_at)}
          </> : "No open position"}</p>
          {item.position && <RunningPnl position={item.position} mark={marks[item.position.id]} />}
          {item.position && <TradeRange position={item.position} />}
          {item.position && item.exit_reason && <p className="text-amber-300">
            Exit pending: {item.exit_reason.replace(/_/g, " ").toLowerCase()}
            {item.interruption_reason ? ` · ${item.interruption_reason}` : ""}
          </p>}
        </section>)}
      </div>
      <div className="flex flex-wrap items-center gap-3">
        <h3 className="font-semibold">{showHistory ? "Closed trade history" : `Closed trades · ${ledgerDate}`}</h3>
        <button type="button" className="text-sm text-blue-300" onClick={() => setShowHistory(!showHistory)}>
          {showHistory ? "Back to session ledger" : "Show trade history"}
        </button>
        <dl aria-label="Estimated realized net P&L" className="flex flex-wrap gap-x-5 gap-y-1 text-xs tabular-nums">
          {([
            ["Cumulative net P&L", totals.cumulative],
            ["NIFTY net P&L", totals.NIFTY],
            ["BANKNIFTY net P&L", totals.BANKNIFTY],
            [`Day net P&L · ${today}`, totals.day],
          ] as const).map(([label, total]) => {
            const value = roundMoney(total);
            return <div key={label} className="flex items-baseline gap-1.5">
              <dt className="text-slate-300">{label}</dt>
              <dd className={value > 0 ? "font-semibold text-emerald-300" : value < 0 ? "font-semibold text-red-300" : "text-slate-300"}>
                {value > 0 ? "+" : ""}{money.format(value)}
              </dd>
            </div>;
          })}
        </dl>
      </div>
      {trades.length ? <div className="overflow-x-auto"><table className="w-full text-left text-sm">
        <thead><tr>{["Index", "Contract", "Entry", "Exit", "Reason", "Gross P&L", "Est. charges", "Net P&L"].map(label => <th key={label} className="p-2">{label}</th>)}</tr></thead>
        <tbody>{[...trades].reverse().map(trade => {
          const fees = tradeCharges(trade);
          return <tr key={trade.id} className="border-t border-slate-700">
          <td className="p-2">{trade.signal.index}</td><td className="p-2">{trade.contract.symbol}</td>
          <td className="p-2">{formatTime(trade.entered_at)}<br />{fillText(trade.entry_fill)}</td>
          <td className="p-2">{formatTime(trade.exited_at)}<br />{fillText(trade.exit_fill)}</td>
          <td className="p-2">{trade.exit_reason}
            {trade.interruption_reason && <div className="text-amber-300">{trade.interruption_reason}</div>}
            {trade.interruption_attempts != null && <div>{trade.interruption_attempts} failed chart read(s)</div>}
          </td><td className="p-2">₹{trade.gross_pnl.toFixed(2)}
            {" · "}{(trade.exit_fill.price - trade.entry_fill.price).toFixed(2)} pts
            <TradeRange position={trade} />
          </td>
          <td className="p-2">
            <details>
              <summary className="cursor-pointer">{money.format(fees.total)}</summary>
              <div className="text-xs text-slate-300">
                <div>Brokerage: {money.format(fees.brokerage)}</div>
                <div>STT: {money.format(fees.stt)}</div>
                <div>NSE incl. IPFT: {money.format(fees.exchange)}</div>
                <div>SEBI fee: {money.format(fees.sebi)}</div>
                <div>Stamp duty: {money.format(fees.stamp)}</div>
                <div>GST: {money.format(fees.gst)}</div>
              </div>
            </details>
          </td>
          <td className="p-2">{money.format(fees.net)}</td>
        </tr>;
        })}</tbody>
      </table></div> : <p>No closed trades</p>}
    </>}
  </>;
}
