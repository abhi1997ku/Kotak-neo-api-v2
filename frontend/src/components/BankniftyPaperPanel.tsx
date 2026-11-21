import { useEffect, useState } from "react";
import { API_BASE_URL } from "../services/api";
import IndstocksIndexQuotes from "./IndstocksIndexQuotes";
import OptionPaper from "./OptionPaper";


const time = (value?: string) => value ? new Date(value).toLocaleString("en-IN", { timeZone: "Asia/Kolkata" }) : "-";

export default function BankniftyPaperPanel() {
  const [live, setLive] = useState<{ state: string; price?: number; received?: string }>({ state: "Connecting" });
  useEffect(() => {
    let stopped = false;
    let outsideSession = false;
    let socket: WebSocket;
    let retry: ReturnType<typeof setTimeout>;
    const connect = () => {
      socket = new WebSocket(`${API_BASE_URL.replace(/^http/, "ws")}/paper-data/indstocks/stream`);
      socket.onmessage = event => {
        const message = JSON.parse(event.data);
        outsideSession = message.state === "Outside regular session";
        const price = message.raw?.data?.close ?? message.raw?.data?.ltp;
        setLive({ state: message.state, price: typeof price === "number" ? price : undefined, received: message.received_at });
      };
      socket.onclose = () => { if (!stopped) { if (!outsideSession) setLive({ state: "Disconnected  /  retrying" }); retry = setTimeout(connect, outsideSession ? 60000 : 5000); } };
      socket.onerror = () => socket.close();
    };
    connect();
    return () => { stopped = true; clearTimeout(retry); socket?.close(); };
  }, []);
  return <section className="space-y-5 rounded-xl border border-slate-700 bg-slate-900 p-5 text-slate-100">
    <header><h1 className="text-2xl font-semibold">Index paper trading</h1><p className="mt-2 text-amber-200">No index strategy configured. Paper entries disabled. Broker orders disabled.</p></header>
    <IndstocksIndexQuotes />
    <div className="rounded border border-slate-700 p-4">The previous intraday and swing strategies have been removed. Live market data and archived history remain available.</div>
    <div className="rounded-lg bg-slate-800 p-4"><p className="text-sm text-slate-400">INDstocks live BANKNIFTY futures  /  {live.state}</p><p className="text-2xl font-semibold">{live.price?.toLocaleString("en-IN", { minimumFractionDigits: 2 }) ?? "-"}</p><p className="text-xs text-slate-400">Received: {time(live.received)}  /  Market data only.</p></div>
    <details><summary>Archived strategy history</summary><OptionPaper /></details>
  </section>;
}
