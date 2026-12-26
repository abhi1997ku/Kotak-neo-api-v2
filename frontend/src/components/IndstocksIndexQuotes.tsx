import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { API_BASE_URL } from "../services/api";

type Quote = { live_price?: number; prev_close?: number };
type Snapshot = { data: Record<string, Quote>; received_at?: string; outside_regular_session: boolean; source?: string; session_date?: string };
type Tick = {
  price: number; received_at: string; provider_at?: string;
  freshness?: { fresh: boolean; reason: string; max_age_seconds: number };
};
type FeedHealth = { connected?: boolean; subscription_count?: number; consumer_count?: number; last_error?: string | null; last_close_code?: number | null };
type ServerClock = { upper: number; at: number };
const number = (v?: number) => typeof v === "number" && Number.isFinite(v) ? v.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "—";
const time = (value?: string) => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString("en-IN", { timeZone: "Asia/Kolkata" }) : "—";

export default function IndstocksIndexQuotes() {
  const [ticks, setTicks] = useState<Record<string, Tick>>({});
  const [connection, setConnection] = useState("Connecting");
  const [feed, setFeed] = useState<FeedHealth>({});
  const [clock, setClock] = useState(performance.now());
  const [serverClock, setServerClock] = useState<ServerClock>();
  const referenceSession = useRef<string>();
  const query = useQuery<Snapshot>({ queryKey: ["indstocks-index-reference"], queryFn: async () => {
    const response = await fetch(`${API_BASE_URL}/paper-data/indstocks/indices`);
    if (!response.ok) throw new Error("Reference snapshot unavailable");
    const snapshot: Snapshot = await response.json();
    if (!snapshot.outside_regular_session) referenceSession.current = snapshot.session_date;
    return snapshot;
  }, retry: false, staleTime: Infinity, refetchOnWindowFocus: false });
  useEffect(() => {
    let stopped = false, outsideSession = false;
    let socket: WebSocket;
    let retry: ReturnType<typeof setTimeout>;
    let sequence = 0, lastClockReply = 0, lastClockRequest = -Infinity;
    const requests = new Map<number, number>();
    const invalidatePrices = () => setTicks(old => Object.fromEntries(Object.entries(old).map(([code, tick]) =>
      [code, { ...tick, freshness: { ...tick.freshness, fresh: false, reason: "AWAITING_NEW_CONNECTION_TICK", max_age_seconds: tick.freshness?.max_age_seconds ?? 3 } }])));
    const requestClock = () => {
      if (socket?.readyState !== WebSocket.OPEN) return;
      const now = performance.now();
      for (const [id, at] of requests) if (now - at > 15000) requests.delete(id);
      requests.set(++sequence, now);
      lastClockRequest = now;
      socket.send(JSON.stringify({ type: "clock", id: sequence }));
    };
    const connect = () => {
      outsideSession = false;
      setServerClock(undefined);
      invalidatePrices();
      setConnection("Connecting");
      socket = new WebSocket(`${API_BASE_URL.replace(/^http/, "ws")}/paper-data/indstocks/indices-stream`);
      socket.onopen = () => { setConnection("Connected · waiting for ticks"); requestClock(); };
      socket.onmessage = event => {
        try {
          const message = JSON.parse(event.data);
          if (message.feed_health) {
            setFeed(message.feed_health);
            if (message.feed_health.connected === false && !outsideSession) setConnection("Upstream disconnected · recovering");
          }
          if (message.state === "clock") {
            const started = requests.get(message.id);
            const server = Date.parse(message.server_at);
            if (started !== undefined && Number.isFinite(server) && message.id > lastClockReply) {
              const at = performance.now();
              // Full roundtrip is a conservative bound on the reply's transit time.
              setServerClock({ upper: server + Math.max(0, at - started), at });
              lastClockReply = message.id;
              requests.delete(message.id);
            }
          } else if (message.state === "tick" && ["NIDX_40000001", "NIDX_40000003"].includes(message.code) && Number.isFinite(message.price)) {
            if (message.session_date && referenceSession.current !== message.session_date) {
              referenceSession.current = message.session_date;
              void query.refetch();
            }
            setTicks(old => ({ ...old, [message.code]: { price: message.price, received_at: message.received_at, provider_at: message.provider_at, freshness: message.freshness } }));
            setConnection("Receiving ticks");
          } else if (message.state === "outside_session") {
            outsideSession = true;
            setConnection("Outside market session");
          } else if (message.state === "disconnected") { invalidatePrices(); setConnection("Disconnected · reconnecting"); }
          else if (message.state === "connected") { invalidatePrices(); setConnection("Connected · waiting for ticks"); }
        } catch { setConnection("Invalid update"); }
      };
      socket.onclose = () => {
        if (!stopped) {
          setServerClock(undefined);
          if (!outsideSession) setConnection("Disconnected · reconnecting");
          retry = setTimeout(connect, outsideSession ? 30000 : 5000);
        }
      };
      socket.onerror = () => socket.close();
    };
    connect();
    const timer = setInterval(() => {
      const now = performance.now();
      setClock(now);
      if (now - lastClockRequest >= 5000) requestClock();
    }, 1000);
    return () => { stopped = true; clearTimeout(retry); clearInterval(timer); socket?.close(); };
  }, []);
  const clockReady = !!serverClock && clock - serverClock.at <= 15000;
  const serverNow = serverClock ? serverClock.upper + Math.max(0, clock - serverClock.at) : NaN;
  return <section aria-label="INDstocks index quotes" className="space-y-2">
    <div className="flex items-center justify-between text-sm text-slate-400"><span>Spot indices · Shared INDstocks feed · {connection}</span><button className="rounded border border-slate-600 px-3 py-1" onClick={() => query.refetch()} disabled={query.isFetching}>Refresh reference snapshot</button></div>
    <p className="text-xs text-slate-400">Fresh requires both provider and receipt times within the worker's age limit. A connected socket alone does not confirm fresh prices.</p>
    {query.isError && <p className="text-amber-300 text-sm">{query.error.message}; streaming prices can still update.</p>}
    <div className="grid gap-4 md:grid-cols-2">{[["NIFTY 50", "NIDX_40000001"], ["BANKNIFTY", "NIDX_40000003"]].map(([name, code]) => {
      const q = query.data?.data[code];
      const tick = ticks[code];
      const sourceAge = tick?.provider_at ? serverNow - Date.parse(tick.provider_at) : NaN;
      const receiptAge = tick?.received_at ? serverNow - Date.parse(tick.received_at) : NaN;
      const maxAge = (tick?.freshness?.max_age_seconds ?? 3) * 1000;
      const fresh = !!tick?.freshness?.fresh && clockReady && connection === "Receiving ticks" && feed.connected !== false
        && sourceAge >= 0 && sourceAge <= maxAge && receiptAge >= 0 && receiptAge <= maxAge;
      const price = tick?.price ?? q?.live_price;
      const change = price !== undefined && q?.prev_close ? price - q.prev_close : undefined;
      const percent = change !== undefined && q?.prev_close ? 100 * change / q.prev_close : undefined;
      return <article key={code} className="rounded-xl border border-slate-700 bg-slate-800 p-4">
        <h2 className="text-sm text-slate-300">{name} Spot · {fresh ? "Fresh live price" : tick ? "Stale / awaiting fresh tick" : "Reference / awaiting ticks"}</h2>
        <p className="mt-2 text-3xl font-semibold">{number(price)}</p>
        <p className={change === undefined || change === 0 ? "text-slate-300" : change > 0 ? "text-emerald-300" : "text-red-300"}>{number(change)} ({number(percent)}%)</p>
        <p className="text-xs text-slate-400 mt-2">Previous close: {number(q?.prev_close)} · {query.data?.source === "SAVED_CANDLES" ? "Saved candle reference" : "Reference snapshot"}: {time(query.data?.received_at)}</p>
        <p className="text-xs text-slate-400">Provider event: {time(tick?.provider_at)} · Received: {time(tick?.received_at)}</p>
        {tick && <p className="text-xs text-slate-400">Provider age: {number(sourceAge / 1000)}s · Receipt age: {number(receiptAge / 1000)}s · Limit: {maxAge / 1000}s{!clockReady ? " · Clock check pending" : ""}</p>}
      </article>;
    })}</div>
    {feed.last_error && <p className="text-xs text-amber-300">Feed recovery: {feed.last_error.replace(/_/g, " ")}{feed.last_close_code ? ` · Close code ${feed.last_close_code}` : ""}</p>}
    <p className="text-xs text-slate-500">The worker and dashboard share upstream subscriptions. Provider timestamps are checked; exchange quote time remains unverified.</p>
  </section>;
}
