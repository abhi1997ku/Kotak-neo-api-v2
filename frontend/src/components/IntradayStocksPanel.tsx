import { useQuery } from "@tanstack/react-query";
import { API_BASE_URL } from "../services/api";

type Trade = { id: string; symbol: string; side: string; entry: number; quantity: number; status: string; net_pnl: number | null; entry_at: string; exit_at?: string; exit_reason?: string };
type Report = { account?: { trades: Trade[] }; state: string; message: string };
const number = (value?: number | null) => value == null ? "—" : value.toLocaleString("en-IN", { maximumFractionDigits: 2 });

export default function IntradayStocksPanel() {
  const query = useQuery<Report>({ queryKey: ["intraday-stock-archive"], queryFn: async () => {
    const response = await fetch(`${API_BASE_URL}/paper/intraday-stocks`);
    if (!response.ok) throw new Error("Archived stock history unavailable");
    return response.json();
  } });
  const trades = query.data?.account?.trades ?? [];
  return <section className="space-y-4 rounded-xl border border-slate-700 bg-slate-900 p-5 text-slate-100">
    <h1 className="text-2xl font-semibold">Intraday stock paper history</h1>
    <p className="text-amber-200">No strategy configured. Paper entries and automatic trade management are disabled.</p>
    <p className="text-sm text-slate-400">Saved records are read-only. Records marked OPEN show their last recorded state; they are not being managed or marked with live prices.</p>
    {query.isLoading && <p>Loading saved history…</p>}
    {query.isError && <p role="alert" className="text-red-300">{query.error.message}</p>}
    <div className="overflow-auto"><table className="w-full text-left text-sm"><thead><tr>{["Stock", "Side", "Recorded status", "Entry time", "Entry", "Quantity", "Net P&L", "Exit reason"].map(label => <th key={label} className="p-2">{label}</th>)}</tr></thead><tbody>{trades.slice().reverse().map(trade => <tr key={trade.id} className="border-t border-slate-700">
      <td className="p-2">{trade.symbol}</td><td>{trade.side}</td><td>{trade.status}</td><td>{trade.entry_at}</td><td>{number(trade.entry)}</td><td>{trade.quantity}</td><td>{number(trade.net_pnl)}</td><td>{trade.exit_reason ?? "—"}</td>
    </tr>)}</tbody></table></div>
    {query.isSuccess && !trades.length && <p>No paper fills recorded.</p>}
  </section>;
}
