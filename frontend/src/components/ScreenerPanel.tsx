import { useQuery } from "@tanstack/react-query";
import { stockPaper } from "../services/stockPaper";

const money = (value?: number | null) => value == null ? "—" : value.toLocaleString("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 2 });

export function ScreenerPanel() {
  const query = useQuery({ queryKey: ["stock-paper-archive"], queryFn: stockPaper.portfolio });
  const data = query.data;
  return <section className="space-y-4 rounded-xl border border-slate-700 bg-slate-900 p-5 text-slate-100">
    <h1 className="text-2xl font-semibold">Stock swing paper history</h1>
    <p className="text-amber-200">No strategy configured. Paper entries and automatic trade management are disabled.</p>
    <p className="text-sm text-slate-400">Saved records are read-only. Records marked OPEN show their last recorded state; they are not being managed or marked with live prices.</p>
    {query.isLoading && <p>Loading saved history…</p>}
    {query.isError && <p role="alert" className="text-red-300">{query.error.message}</p>}
    {data && <>
      <p>Last recorded session: {data.last_session ?? "—"} · Realized net P&amp;L: {money(data.realized_pnl)}</p>
      <a href={stockPaper.exportUrl} className="inline-block text-sky-300 underline">Download saved account and scan history (JSON)</a>
      <div className="overflow-auto"><table className="w-full text-left text-sm"><thead><tr>{["Stock", "Recorded status", "Entry date", "Entry", "Quantity", "Exit date", "Exit", "Net P&L", "Exit reason"].map(label => <th className="p-2" key={label}>{label}</th>)}</tr></thead><tbody>{data.trades.slice().reverse().map(trade => <tr key={trade.id} className="border-t border-slate-700">
        <td className="p-2">{trade.symbol}</td><td>{trade.status}</td><td>{trade.entry_date}</td><td>{money(trade.entry)}</td><td>{trade.quantity}</td><td>{trade.exit_date ?? "—"}</td><td>{money(trade.exit)}</td><td>{money(trade.net_pnl)}</td><td>{trade.exit_reason ?? "—"}</td>
      </tr>)}</tbody></table></div>
      {!data.trades.length && <p>No paper fills recorded.</p>}
      <details><summary>Saved activity journal</summary><div className="max-h-96 overflow-auto">{data.events.slice().reverse().map((event, index) => <p key={index} className="border-b border-slate-800 py-2 text-xs">{event.date} · {event.symbol} · {event.kind} · {event.detail}</p>)}</div></details>
    </>}
  </section>;
}
