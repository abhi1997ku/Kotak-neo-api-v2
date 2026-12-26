import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { API_BASE_URL } from "../services/api";
import { optionTradeCharges, roundMoney } from "./paperOptionCharges";

const sessionDate = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Kolkata", year: "numeric", month: "2-digit", day: "2-digit",
});
const inr = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", signDisplay: "exceptZero" });

type Position = {
  symbol: string; quantity: number; premium: number; entered_at: string;
  mark?: number; gross_pnl?: number; mark_at?: string; management_gap_since?: string;
  entry_market_data_at?: string; mark_market_data_at?: string;
  mark_provider_time_verified?: boolean; mark_exchange_time_verified?: boolean;
  entry_execution_source?: string; mark_execution_source?: string;
  entry_time_basis?: string; mark_time_basis?: string;
  entry_order_type?: string; entry_limit_price?: number; entry_reference_ltp?: number;
  indicative_ltp?: number; indicative_at?: string; indicative_provider_at?: string;
  indicative_gross_pnl?: number; indicative_fresh?: boolean;
  excursion?: {
    peak_points: number; peak_pnl: number; peak_at: string;
    trough_points: number; trough_pnl: number; trough_at: string;
    giveback_points?: number;
  };
};
type PendingEntry = {
  side?: string; timestamp?: string; reason?: string; order_type?: string;
  contract?: { symbol: string; quantity: number };
  planned_at?: string;
};
type RequestTiming = {
  queue_seconds?: number; rate_limit_seconds?: number; http_seconds?: number;
  decode_seconds?: number; total_seconds?: number;
};
type IndexState = {
  status: string; line?: number; colour?: string; last_bar?: string; last_input_bar?: string;
  last_signal?: { side: string; timestamp: string; kind?: string };
  latest_line_change?: { side: string; timestamp: string };
  position?: Position | null; pending?: PendingEntry | null;
  error?: string | null; data_error?: string | null; exit_reason?: string | null;
  signal_source?: string;
  stream?: {
    connected: boolean; fresh: boolean; attempts: number;
    provider_at?: string; received_at?: string; last_error?: string | null;
    stream_diagnostics?: { upstream_connections?: number; subscription_count?: number; reconnect_count?: number; last_close_code?: number; last_error?: string };
  };
  quote_clock?: {
    status: string; market_data_at?: string; market_time_kind?: string; market_time_source?: string;
    provider_time_verified?: boolean; exchange_time_verified?: boolean;
    received_at?: string; receipt_time_verified?: boolean; source?: string;
    request_timing?: RequestTiming;
  };
};
type Trade = Position & {
  id: string; index: string; side: string; exit_premium?: number;
  exited_at?: string; exit_reason?: string;
};
type Snapshot = {
  strategy: string; running: boolean; status: string; updated_at?: string; server_at?: string;
  client_clock_at?: number; server_clock_upper?: number;
  orders_enabled: false;
  config: {
    symbols: string[]; timeframe_minutes: number; atr_length: number; multiplier: number;
    lots: number; strike: string; entry_start: string; entry_end: string;
    square_off: string; exit_mode: string; quote_max_age_seconds?: number;
    stream_close_grace_seconds?: number;
    signal_source?: string; quote_time_policy?: string;
    entry_order_type?: string; exit_order_type?: string;
    entry_symbols?: string[]; chop_efficiency_min?: number | null; nifty_daily_spot_loss?: number | null;
    opening_entry?: boolean;
    banknifty_timeframe_minutes?: number; banknifty_daily_spot_loss?: number | null;
    banknifty_opening_entry?: boolean;
    trade_run?: string | null;
  };
  symbols: Record<string, IndexState>;
  trades: Trade[];
  events: { at: string; index?: string; reason: string; detail?: string }[];
  summary: { closed: number; wins: number; losses: number; gross_pnl: number };
};

const label = (value?: string | null) => value ? value.replace(/_/g, " ") : "—";
const number = (value?: number | null) => typeof value === "number" && Number.isFinite(value)
  ? value.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "—";
const money = (value?: number | null) => typeof value === "number" && Number.isFinite(value) ? `₹${number(value)}` : "—";
const time = (value?: string | null) => value && Number.isFinite(Date.parse(value))
  ? new Date(value).toLocaleString("en-IN", { timeZone: "Asia/Kolkata" }) : "—";
const recent = (value: string | undefined, clock: number, maxAge: number) => {
  const age = value ? clock - Date.parse(value) : NaN;
  return Number.isFinite(age) && age >= 0 && age <= maxAge;
};
const minuteMs = 60_000;
const marketOpenMinute = 9 * 60 + 15;

function ObservedRange({ excursion }: { excursion: Position["excursion"] }) {
  if (!excursion) return <span className="text-slate-400">Not recorded</span>;
  return <div className="space-y-1 whitespace-nowrap text-xs tabular-nums">
    <p>Peak: {excursion.peak_points.toFixed(2)} pts ({money(excursion.peak_pnl)}) · {time(excursion.peak_at)} IST</p>
    <p>Trough: {excursion.trough_points.toFixed(2)} pts ({money(excursion.trough_pnl)}) · {time(excursion.trough_at)} IST</p>
    {excursion.giveback_points != null && <p>Peak to exit: {excursion.giveback_points.toFixed(2)} pts</p>}
  </div>;
}

export default function SupertrendPaper() {
  const [monotonic, setMonotonic] = useState(performance.now());
  const [showAllTrades, setShowAllTrades] = useState(false);
  const [showHistory, setShowHistory] = useState(false);
  useEffect(() => {
    const timer = setInterval(() => setMonotonic(performance.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const query = useQuery<Snapshot>({
    queryKey: ["supertrend-paper"],
    queryFn: async () => {
      const started = performance.now();
      const response = await fetch(`${API_BASE_URL}/paper/supertrend`);
      if (!response.ok) throw new Error(`Strategy status unavailable (${response.status})`);
      const snapshot = await response.json();
      const received = performance.now();
      return { ...snapshot, client_clock_at: received,
        server_clock_upper: Date.parse(snapshot.server_at) + Math.max(0, received - started) };
    },
    // Read the local worker snapshot often enough for its three-second quote
    // checks. This endpoint never requests market data or triggers execution.
    refetchInterval: 1000,
  });
  const data = query.data;
  const clockElapsed = data?.client_clock_at !== undefined ? Math.max(0, monotonic - data.client_clock_at) : Infinity;
  const clockReady = Number.isFinite(data?.server_clock_upper) && clockElapsed <= 15000;
  const clock = clockReady ? data!.server_clock_upper! + clockElapsed : NaN;
  const stale = !!data && (!clockReady || !recent(data.updated_at, clock, 15000));
  const config = data?.config;
  const sessionClock = clockReady ? clock : Date.now();
  const localTime = new Date(sessionClock).toLocaleTimeString("en-GB", { timeZone: "Asia/Kolkata", hour12: false });
  const localDay = new Date(sessionClock).toLocaleDateString("en-US", { timeZone: "Asia/Kolkata", weekday: "short" });
  const marketSession = !["Sat", "Sun"].includes(localDay) && localTime >= "09:16:00" && localTime < "15:30:00";
  const [hour, minute] = localTime.split(":").map(Number);
  const sessionOpenAt = Math.floor(sessionClock / minuteMs) * minuteMs - (hour * 60 + minute - marketOpenMinute) * minuteMs;
  const closeGraceMs = (config?.stream_close_grace_seconds ?? 3) * 1000;
  const dueClose = (interval: number) => {
    const width = interval * minuteMs;
    return sessionOpenAt + Math.floor((sessionClock - sessionOpenAt - closeGraceMs) / width) * width;
  };
  const inputDue = dueClose(1);
  const today = sessionDate.format(sessionClock);
  const ledgerDate = sessionDate.format(localTime >= "15:30" ? sessionClock + 86400000 : sessionClock);
  const totals = { cumulative: 0, NIFTY: 0, BANKNIFTY: 0, day: 0 };
  const history = (data?.trades ?? []).map(trade => {
    const date = sessionDate.format(new Date(trade.exited_at!));
    const net = trade.exit_premium == null || trade.gross_pnl == null ? undefined
      : optionTradeCharges(trade.gross_pnl, trade.premium, trade.exit_premium, trade.quantity).net;
    if (net != null) {
      totals.cumulative += net;
      if (trade.index === "NIFTY" || trade.index === "BANKNIFTY") totals[trade.index] += net;
      if (date === today) totals.day += net;
    }
    return { ...trade, date, net };
  });
  const trades = history.filter(trade => showHistory || trade.date === ledgerDate);
  const displayedTrades = showAllTrades ? trades : trades.slice(0, 50);
  return <section aria-label="Supertrend strategy" className="space-y-4 rounded-xl border border-sky-800 bg-slate-950/50 p-4">
    <header className="flex flex-wrap items-start justify-between gap-3">
      <div><h2 className="text-xl font-semibold">Supertrend · Options Strategy</h2>
        <p className="mt-1 text-sm text-slate-300">Green change → buy CE · Red change → buy PE · Confirmed candle closes only.</p>
      </div>
    </header>
    {query.isLoading && <p>Loading worker status…</p>}
    {query.isError && <p role="alert" className="rounded border border-red-900 bg-red-950/30 p-3 text-red-200">{query.error.message}. Saved values below may be out of date.</p>}
    {data && <>
      <div className="rounded bg-slate-800/80 p-3 text-sm">
        <p>Worker: <strong>{label(data.status)}</strong> · {data.running ? "Running" : "Stopped"}</p>
        <p className="mt-1 text-xs text-slate-400">Last update: {time(data.updated_at)} IST</p>
        {stale && <p role="status" className="mt-2 text-amber-200">Worker heartbeat is stale. Current operation has not been confirmed.</p>}
      </div>
      {config && <div className="text-sm text-slate-300">
        <p>NIFTY {config.timeframe_minutes}m · BANKNIFTY {config.banknifty_timeframe_minutes ?? config.timeframe_minutes}m · ATR {config.atr_length} · Multiplier {config.multiplier} · {config.strike} options · {config.lots} lots per position</p>
        <p>Entries: {config.entry_start}–{config.entry_end} IST · Square-off: {config.square_off} IST · Exit mode: {label(config.exit_mode)}</p>
        {config.exit_mode === "colour_flip" && <p className="mt-1 text-xs text-slate-400">The Supertrend level moves with completed candles. Exits wait for a colour change; no separate option-premium or intrabar trailing stop is enabled.</p>}
        {config.signal_source === "stream_primary_rest_repair" && <p className="mt-1 text-xs text-slate-400">Signals use completed candles built from timestamped live prices. Historical candles supply warmup and repair gaps.</p>}
        {config.chop_efficiency_min != null && <p>NIFTY entry filters: completed 5-minute Supertrend agreement and 15-minute price efficiency of at least {config.chop_efficiency_min}.</p>}
        {config.opening_entry && <p>Both indices can enter ATM at 09:16 in the first completed 1-minute candle’s Supertrend direction. Later trades reverse on completed colour flips.</p>}
        {config.banknifty_opening_entry && <p>BANKNIFTY can enter in the first completed signal candle’s direction. Later trades follow colour changes.</p>}
        {config.nifty_daily_spot_loss != null && <p>NIFTY daily loss trigger: {config.nifty_daily_spot_loss} spot points, using realized and open spot P&amp;L.</p>}
        {config.banknifty_daily_spot_loss != null && <p>BANKNIFTY daily loss trigger: {config.banknifty_daily_spot_loss} spot points, using realized and open spot P&amp;L.</p>}
        {config.entry_order_type === "MARKET" && <p className="mt-2 rounded border border-sky-800 bg-sky-950/30 p-2 text-sm text-sky-200">Market entries: {(config.entry_symbols ?? config.symbols).join(", ")}. Buys use available ask depth and exits use available bid depth.</p>}
        {config.quote_time_policy === "provider_event_required" && <p className="mt-1 text-xs text-slate-400">Fills require option depth with its own recent provider timestamp. Missing or old timestamps keep fills pending.</p>}
        {config.quote_time_policy === "receipt_estimate" && <p className="mt-2 rounded border border-amber-800 bg-amber-950/30 p-2 text-xs text-amber-200">Estimated fills: fills use recently received REST bid/ask depth. Depth time is unverified. Receipt age, request duration and available quantity are checked; these checks do not establish the age of the exchange depth.</p>}
      </div>}
      <div className="grid gap-4 lg:grid-cols-2">{(config?.symbols ?? ["NIFTY", "BANKNIFTY"]).map(name => {
        const index = data.symbols?.[name];
        const colour = index?.colour?.toLowerCase();
        const position = index?.position;
        const quoteMaxAge = (config?.quote_max_age_seconds ?? 3) * 1000;
        const streamFresh = !!index?.stream?.connected && !!index.stream.fresh && !query.isError && !stale && data.running
          && recent(index.stream.provider_at, clock, quoteMaxAge) && recent(index.stream.received_at, clock, quoteMaxAge);
        const quoteClock = index?.quote_clock;
        const timing = quoteClock?.request_timing;
        const localWait = typeof timing?.queue_seconds === "number" && typeof timing.rate_limit_seconds === "number"
          ? timing.queue_seconds + timing.rate_limit_seconds : undefined;
        const quoteTimeRecent = !!quoteClock?.provider_time_verified && !query.isError && !stale && data.running
          && recent(quoteClock.market_data_at, clock, quoteMaxAge)
          && recent(quoteClock.received_at, clock, quoteMaxAge);
        const quoteReceiptRecent = quoteClock?.status === "RECEIPT_ONLY_ESTIMATE"
          && quoteClock.receipt_time_verified === true && !query.isError && !stale && data.running
          && recent(quoteClock.received_at, clock, quoteMaxAge);
        const signalMinutes = (name === "BANKNIFTY" ? config?.banknifty_timeframe_minutes : undefined)
          ?? config?.timeframe_minutes ?? 1;
        const inputClose = index?.last_input_bar ?? (signalMinutes === 1 ? index?.last_bar : undefined);
        const inputAt = Date.parse(inputClose ?? "");
        const signalClose = Date.parse(index?.last_bar ?? "");
        const signalDue = dueClose(signalMinutes);
        const inputBehind = marketSession && inputDue > sessionOpenAt
          && !(inputAt >= inputDue && inputAt <= sessionClock);
        const waitingFirstSignal = marketSession && signalMinutes > 1 && signalDue <= sessionOpenAt;
        const signalBehind = marketSession && signalDue > sessionOpenAt
          && !(signalClose >= signalDue && signalClose <= sessionClock);
        // Before the first higher-timeframe bar closes, the worker still holds
        // its prior-session signal. A current input minute distinguishes that
        // expected wait from a real candle outage.
        const openingWait = waitingFirstSignal && !inputBehind && signalClose < sessionOpenAt
          && index?.data_error === "STALE_CANDLES";
        const signalIssue = (openingWait ? null : index?.data_error)
          || (inputBehind ? "OVERDUE_1_MINUTE_INPUT" : signalBehind ? "OVERDUE_SIGNAL_CANDLE" : null);
        const signalStale = query.isError || stale || !data.running || !!signalIssue;
        const markIsReceiptEstimate = position?.mark_execution_source === "RECEIVED_OPTION_DEPTH_ESTIMATE"
          && position.mark_time_basis === "RECEIPT_ONLY";
        const markRecent = !!position && !query.isError && !stale && data.running
          && recent(position.mark_at, clock, quoteMaxAge)
          && (markIsReceiptEstimate || (position.mark_provider_time_verified === true
            && recent(position.mark_market_data_at, clock, quoteMaxAge)));
        const entryIsReceiptEstimate = position?.entry_execution_source === "RECEIVED_OPTION_DEPTH_ESTIMATE"
          && position.entry_time_basis === "RECEIPT_ONLY";
        const indicativeRecent = !!position?.indicative_fresh && !query.isError && !stale && data.running
          && recent(position.indicative_at, clock, quoteMaxAge)
          && recent(position.indicative_provider_at, clock, quoteMaxAge);
        return <article key={name} className="space-y-3 rounded-lg border border-slate-700 bg-slate-900 p-4">
          <div className="flex items-center justify-between gap-3"><h3 className="font-semibold">{name}</h3>
            <span className={`rounded px-2 py-1 text-xs ${signalStale ? "bg-slate-800 text-amber-200" : colour === "green" ? "bg-emerald-950 text-emerald-300" : colour === "red" ? "bg-red-950 text-red-300" : "bg-slate-800 text-slate-300"}`}>{colour ? `${colour.toUpperCase()} LINE${signalStale ? " / STALE" : ""}` : "WARMING UP"}</span>
          </div>
          <p className="text-sm text-sky-200">{waitingFirstSignal && !signalStale
            ? `Waiting for the first completed ${signalMinutes}-minute signal candle` : label(index?.status)}</p>
          <div className="grid grid-cols-2 gap-3 text-sm"><div><p className="text-xs text-slate-400">Supertrend level</p><p>{number(index?.line)}</p></div><div><p className="text-xs text-slate-400">Last completed {signalMinutes}-minute signal candle (IST)</p><p>{time(index?.last_bar)}</p></div></div>
          <div className="space-y-1 rounded bg-slate-800/60 p-2 text-xs text-slate-300">
            <p>Last completed 1-minute input: {time(inputClose)} IST</p>
            <p>Candle source: {index?.signal_source === "STREAM" ? "Timestamped live stream" : index?.signal_source === "REST_REPAIR" ? "Historical warmup / gap repair" : "Not yet observed"}</p>
            <p>Index stream: {streamFresh ? "Connected / fresh provider time" : !marketSession ? "Outside market session" : index?.stream?.connected ? "Connected / awaiting fresh provider time" : "Disconnected / waiting"}</p>
            <p className="text-slate-400">Provider event: {time(index?.stream?.provider_at)} IST</p>
            {marketSession && index?.stream?.last_error && <p className="text-amber-200">Stream issue: {label(index.stream.last_error)}</p>}
            <p>Option quote: {quoteTimeRecent ? "Recent provider timestamp checked" : quoteReceiptRecent ? "Recent REST depth estimate" : quoteClock ? label(quoteClock.status) : "No usable depth observed yet"}</p>
            {(quoteReceiptRecent || quoteClock?.status === "RECEIPT_ONLY_ESTIMATE") && <p className="text-amber-200">Depth time unverified. Receipt time only: {time(quoteClock?.received_at)} IST{!quoteReceiptRecent ? " (stale / unavailable)" : ""}.</p>}
            {quoteClock?.market_data_at && <p className="text-slate-400">Option provider event: {time(quoteClock.market_data_at)} IST</p>}
            {timing && <p className="text-slate-400">Depth request: HTTP {number(timing.http_seconds)}s · local wait {number(localWait)}s · total {number(timing.total_seconds)}s</p>}
            <p className="text-slate-400">{quoteClock?.exchange_time_verified ? "Exchange timestamp checked for this quote." : quoteClock?.provider_time_verified ? "Provider event time is separate from exchange time; exchange time remains unverified." : "The source time of this option depth has not been verified."}</p>
          </div>
          <p className="text-xs text-slate-400">Latest line change in candles: {index?.latest_line_change ? `${label(index.latest_line_change.side)} · ${time(index.latest_line_change.timestamp)}` : "None observed"}</p>
          <p className="text-xs text-slate-400">Last entry signal consumed live: {index?.last_signal
            ? `${label(index.last_signal.side)} · ${time(index.last_signal.timestamp)}${index.last_signal.kind === "OPENING_TREND" ? " · Opening trend" : ""}`
            : "None observed"}</p>
          {signalStale && <p role="alert" className="rounded bg-amber-950/40 p-2 text-sm text-amber-200"><strong>Data delayed</strong>{signalIssue ? `: ${label(signalIssue).toLowerCase()}` : ""}. Colour-change exits may be delayed.</p>}
          {index?.error && <p role="alert" className="rounded bg-red-950/40 p-2 text-sm text-red-200">{label(index.error)}</p>}
          {index?.pending && <div role="status" className="space-y-1 rounded bg-amber-950/40 p-3 text-sm text-amber-200">
            <p className="font-semibold">Pending entry: {label(index.pending.side)}</p>
            <p>{label(index.pending.reason)}</p>
            {index.pending.contract && <p>{index.pending.contract.symbol} · Quantity {index.pending.contract.quantity}</p>}
            <p>Market buy: waiting for usable ask depth for the full quantity.</p>
            {index.pending.planned_at && <p className="text-xs">Planned: {time(index.pending.planned_at)} IST</p>}
            <p className="text-xs">The entry fills at available asks after freshness and quantity checks. An opposite signal or session cutoff cancels it.</p>
          </div>}
          {position ? <div className="space-y-2 border-t border-slate-700 pt-3 text-sm">
            <p className="font-semibold">Open position · {position.symbol}</p>
            <p>Quantity {position.quantity} · Entry premium {money(position.premium)}</p>
            <p className="text-xs text-slate-400">Entered: {time(position.entered_at)} IST</p>
            {position.entry_order_type === "LIMIT" && <p className="text-xs text-sky-200">Limit entry: {money(position.entry_limit_price)} · Reference LTP {money(position.entry_reference_ltp)} · Filled at {money(position.premium)}</p>}
            {position.entry_order_type === "MARKET" && <p className="text-xs text-sky-200">Market entry: filled from available ask depth.</p>}
            <p className={`text-xs ${entryIsReceiptEstimate ? "text-amber-200" : "text-slate-400"}`}>{entryIsReceiptEstimate ? "Entry: REST bid/ask estimate; depth time unverified." : `Entry provider event: ${position.entry_market_data_at ? `${time(position.entry_market_data_at)} IST` : "Not verified for this saved entry"}`}</p>
            {index?.exit_reason && <p className="text-amber-200">Exit pending: {label(index.exit_reason)}. A valid quote during market hours is required to record the exit.</p>}
            {position.management_gap_since && <p className="text-amber-200">Trade management was interrupted from {time(position.management_gap_since)} IST. This record is affected by a data or worker outage.</p>}
            <p>Option LTP: {money(position.indicative_ltp)} · {indicativeRecent ? "Fresh stream price" : "Stale / unavailable"}</p>
            <p>Indicative gross P&amp;L from LTP: {indicativeRecent ? money(position.indicative_gross_pnl) : "Unavailable until a fresh option tick"}</p>
            <ObservedRange excursion={position.excursion} />
            <p className="text-xs text-slate-400">LTP is a last-trade mark, not an executable exit price. Depth is requested for pending entries and exits; market exits use fresh bid depth for the full quantity.</p>
            <p className="text-xs text-slate-400">LTP received: {time(position.indicative_at)} IST · Provider event: {time(position.indicative_provider_at)} IST</p>
            {typeof position.mark === "number" && <div className="space-y-1 text-xs text-slate-400">
              <p>Last bid-depth estimate: {money(position.mark)} · {markRecent ? markIsReceiptEstimate ? "Recently received" : "Provider time checked" : "Historical / not current"}</p>
              {markIsReceiptEstimate && <p className="text-amber-200">Depth time unverified; recency is based on receipt time only.</p>}
              <p>Depth received: {time(position.mark_at)} IST</p>
              {!markIsReceiptEstimate && <p>Depth provider event: {time(position.mark_market_data_at)} IST</p>}
            </div>}
          </div> : <p className="border-t border-slate-700 pt-3 text-sm text-slate-400">No open position.</p>}
        </article>;
      })}</div>
      <section className="space-y-3" aria-label="Supertrend trade history">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="font-semibold">{showHistory ? "Closed trade history" : `Closed trades · ${ledgerDate}`}</h3>
          <button type="button" className="text-sm text-sky-300"
            onClick={() => { setShowHistory(!showHistory); setShowAllTrades(false); }}>
            {showHistory ? "Back to session ledger" : "Show trade history"}
          </button>
          <dl aria-label="Estimated realized net P&L" className="flex flex-wrap gap-x-5 gap-y-1 text-xs tabular-nums">
            {([["Cumulative net P&L", totals.cumulative], ["NIFTY net P&L", totals.NIFTY],
              ["BANKNIFTY net P&L", totals.BANKNIFTY], [`Day net P&L · ${today}`, totals.day]] as const).map(([name, total]) => {
              const value = roundMoney(total);
              return <div key={name} className="flex gap-2"><dt>{name}</dt>
                <dd className={value < 0 ? "text-rose-300" : value > 0 ? "text-emerald-300" : undefined}>{inr.format(value)}</dd></div>;
            })}
          </dl>
        </div>
        {trades.some(trade => trade.management_gap_since) && <p className="text-xs text-amber-200">Totals include outage-affected trades labelled below. Those records do not represent uninterrupted strategy execution.</p>}
        <div className="overflow-auto"><table className="w-full text-left text-sm"><thead><tr>{["Index / Contract", "Side / Qty", "Entry (IST)", "Exit (IST)", "Buy → Sell", "Exit reason", "Net P&L", "Peak / trough"].map(heading => <th key={heading} className="whitespace-nowrap p-2">{heading}</th>)}</tr></thead><tbody>{displayedTrades.map(trade => <tr key={trade.id || `${trade.index}-${trade.symbol}-${trade.entered_at}`} className="border-t border-slate-800">
          <td className="p-2">{trade.index}<br /><span className="text-xs text-slate-400">{trade.symbol}</span>{trade.management_gap_since && <p className="mt-1 text-xs text-amber-200">Outage affected since {time(trade.management_gap_since)} IST</p>}</td><td className="p-2">{trade.side} / {trade.quantity}</td><td className="p-2">{time(trade.entered_at)}</td><td className="p-2">{time(trade.exited_at)}</td><td className="whitespace-nowrap p-2">{money(trade.premium)} → {money(trade.exit_premium)}{(trade.entry_time_basis === "RECEIPT_ONLY" || trade.mark_time_basis === "RECEIPT_ONLY") && <p className="mt-1 text-xs text-amber-200">Depth time unverified</p>}</td><td className="p-2">{label(trade.exit_reason)}</td><td className="whitespace-nowrap p-2">{money(trade.net)}</td><td className="p-2"><ObservedRange excursion={trade.excursion} /></td>
        </tr>)}</tbody></table></div>
        {!trades.length && <p className="text-sm text-slate-400">No closed trades</p>}
        {trades.length > 50 && <button className="rounded border border-slate-600 px-3 py-1 text-sm" onClick={() => setShowAllTrades(!showAllTrades)}>{showAllTrades ? "Show latest 50" : `Show all ${trades.length} saved trades`}</button>}
      </section>
      <details><summary className="cursor-pointer text-sm">Recent worker decisions</summary><div className="mt-2 max-h-64 overflow-auto text-xs">{(data.events ?? []).slice().reverse().slice(0, 60).map((event, i) => <p key={`${event.at}-${i}`} className="border-b border-slate-800 py-2">{time(event.at)} · {event.index ?? "Worker"} · {label(event.reason)}{event.detail ? ` · ${event.detail}` : ""}</p>)}{!data.events?.length && <p className="py-2 text-slate-400">No decisions recorded yet.</p>}</div></details>
    </>}
    <p className="text-xs text-slate-400">Market buys use available ask depth and market exits use available bid depth, with enough quantity required for the entire order. In estimate mode, receipt age and HTTP duration are checked while depth time remains unverified. Strict mode additionally requires a matching recent provider timestamp. Provider time does not verify exchange time. Peak and trough use observed option LTP and simulated entry and exit fills, not executable bid history. Live LTP P&amp;L is indicative; realized gross P&amp;L excludes fees and additional slippage. Broker orders remain disabled. The worker runs in the backend while this page is closed or minimized.</p>
  </section>;
}
