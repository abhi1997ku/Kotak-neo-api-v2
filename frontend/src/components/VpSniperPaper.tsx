import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { API_BASE_URL } from "../services/api";
import { optionTradeCharges, roundMoney } from "./paperOptionCharges";

type Fill = { price: number; quantity: number; provider_time_verified?: boolean };
type Position = { id: string; contract: { symbol: string; expiry: string }; entered_at: string; entry_fill: Fill };
type Trade = Position & { exited_at: string; exit_reason: string; exit_fill: Fill; gross_pnl: number };
type State = {
  worker_running: boolean;
  reader_current: boolean;
  symbols: Record<string, {
    status: string; reader_status?: string; position: Position | null;
    signal_current: boolean; last_verified_at?: string; position_alert?: string;
    signal?: { side: string; active: boolean; at: string; entry: number; stop: number | null };
  }>;
  trades: Trade[];
};

const money = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });
const clock = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", dateStyle: "medium", timeStyle: "short" });

export default function VpSniperPaper() {
  const [browserMessage, setBrowserMessage] = useState("");
  async function openSignIn() {
    setBrowserMessage("");
    try {
      const response = await fetch(`${API_BASE_URL}/paper/vp-sniper/show-browser`, {
        method: "POST", headers: { "X-Strategy-Workspace": "vp-sniper" },
      });
      if (!response.ok) throw new Error("Worker unavailable");
      setBrowserMessage("Switch to the VP Financials Chrome window when it opens. Sign in there and open Sniper Strategy.");
    } catch {
      setBrowserMessage("Could not reach the VP Sniper browser worker.");
    }
  }
  const { data, isError } = useQuery<State>({
    queryKey: ["vp-sniper-paper"],
    queryFn: async () => {
      const response = await fetch(`${API_BASE_URL}/paper/vp-sniper`, { cache: "no-store" });
      if (!response.ok) throw new Error("VP Sniper status unavailable");
      return response.json();
    },
    refetchInterval: 3000,
  });
  const trades = (data?.trades ?? []).map(trade => ({
    ...trade, net: optionTradeCharges(trade.gross_pnl, trade.entry_fill.price,
      trade.exit_fill.price, trade.entry_fill.quantity).net,
  }));
  const paused = data?.worker_running === false;
  return <section className="space-y-4 rounded-lg border border-slate-700 p-4" aria-label="VP Sniper overnight strategy">
    <header className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="text-lg font-semibold">VP Sniper · Overnight</h2>
      {data?.worker_running && <button type="button" className="rounded border border-sky-800 px-3 py-1 text-sm text-sky-200"
        onClick={openSignIn}>Open worker sign-in</button>}
    </header>
    {browserMessage && <p role="status" className="text-sm text-slate-300">{browserMessage}</p>}
    <p className="text-sm text-slate-300">1 lot · 5 strikes ITM from spot · NIFTY weekly / BANKNIFTY monthly · 15:00 IST expiry roll</p>
    {paused ? <p role="status" className="text-sm text-slate-300">Paper monitoring paused · Saved records only</p>
      : isError || (data && !data.reader_current)
      ? <p role="status" className="text-amber-300">Data delayed · VP Sniper worker not reporting</p>
      : !data && <p role="status">Loading strategy…</p>}
    <div className="grid gap-3 md:grid-cols-2">
      {Object.entries(data?.symbols ?? {}).map(([index, item]) => <section key={index} className="space-y-1 rounded border border-slate-700 p-3">
        <h3 className="font-semibold">{index}</h3>
        {!paused && (item.signal_current && !isError
          ? <p className="text-sm text-emerald-300">VP signal verified</p>
          : <p role="status" className="text-sm text-amber-300"><strong>Data delayed</strong>
            {!isError && data?.reader_current && item.reader_status && <> · {item.reader_status}</>}
          </p>)}
        <p className="text-xs text-slate-400">Last verified: {item.last_verified_at
          ? `${clock.format(new Date(item.last_verified_at))} IST` : "Not yet verified"}</p>
        {item.signal && <p>
          {item.signal.side} · {item.signal.active ? "Active since" : "Exited"} {clock.format(new Date(item.signal.at))} IST
          {item.signal.active && item.signal.stop != null && <> · Futures SL {item.signal.stop}</>}
        </p>}
        {item.position_alert && <p role="alert" className="rounded bg-amber-950/40 p-2 text-sm text-amber-300">
          {item.position_alert}
        </p>}
        {!paused && <p>{item.status}</p>}
        {item.position ? <div className="text-sm">
          <strong>{item.position.contract.symbol}</strong> · {item.position.entry_fill.quantity} units at {money.format(item.position.entry_fill.price)}
          <p>Opened {clock.format(new Date(item.position.entered_at))} IST · Expires {item.position.contract.expiry}</p>
          {!item.position.entry_fill.provider_time_verified && <p className="text-amber-300">Depth time unverified</p>}
        </div> : <p className="text-sm text-slate-400">No open position</p>}
      </section>)}
    </div>
    <h3 className="font-semibold">Closed trades · Net P&amp;L {money.format(roundMoney(trades.reduce((sum, trade) => sum + trade.net, 0)))}</h3>
    {trades.length ? <div className="overflow-auto"><table className="w-full text-left text-sm">
      <thead><tr>{["Contract", "Entry (IST)", "Exit (IST)", "Buy → Sell", "Exit reason", "Net P&L"].map(label =>
        <th className="whitespace-nowrap p-2" key={label}>{label}</th>)}</tr></thead>
      <tbody>{trades.map(trade => <tr key={trade.id} className="border-t border-slate-800">
        <td className="p-2">{trade.contract.symbol}</td>
        <td className="whitespace-nowrap p-2">{clock.format(new Date(trade.entered_at))}</td>
        <td className="whitespace-nowrap p-2">{clock.format(new Date(trade.exited_at))}</td>
        <td className="whitespace-nowrap p-2">{money.format(trade.entry_fill.price)} → {money.format(trade.exit_fill.price)}
          {(!trade.entry_fill.provider_time_verified || !trade.exit_fill.provider_time_verified) &&
            <p className="text-xs text-amber-300">Depth time unverified</p>}</td>
        <td className="p-2">{trade.exit_reason === "EXPIRY_ROLL" ? "Expiry roll" : "VP signal exit"}</td>
        <td className="whitespace-nowrap p-2">{money.format(trade.net)}</td>
      </tr>)}</tbody>
    </table></div> : <p className="text-sm text-slate-400">No closed trades</p>}
  </section>;
}
