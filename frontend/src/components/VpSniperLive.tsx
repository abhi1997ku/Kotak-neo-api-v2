import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useAuth } from "../contexts/AuthContext";
import { openPositionBasis, openPositionPnl } from "../services/openPositionPnl";
import { apiClient, API_BASE_URL } from "../services/api";

const indiaTime = (stamp: string) => new Date(stamp).toLocaleString("en-IN", {
  timeZone: "Asia/Kolkata", dateStyle: "medium", timeStyle: "short",
}) + " IST";

interface Strategy {
  feed?: {
    verified: boolean; status: string; verified_at?: string;
    signal?: { at: string; active: boolean; side: string; entry: number; stop: number | null };
  };
  enabled: boolean;
  status: string;
  blocked?: string;
  alert?: string;
  mail?: string;
  lots?: number;
  lots_locked?: boolean;
  roll_lots?: number;
  order?: { contract: { lots?: number } };
  position?: Contract & { lots?: number; entry_price?: number; matched_buy_price?: number; product: string; exchange_segment: string };
  signal?: [string, string, number];
}

type Contract = { symbol: string; instrument_token: string; quantity: number; expiry: string };
type Choices = { account: string; signal: [string, string, number]; positions: Contract[] };

function AttachPosition({ index, refresh }: { index: string; refresh: () => void }) {
  const [choices, setChoices] = useState<Choices | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function request(position?: Contract) {
    setBusy(true);
    setError("");
    try {
      const url = API_BASE_URL + "/vp-sniper/" + index;
      const res = position && choices
        ? await fetch(url + "/attach", { method: "POST",
            headers: { "Content-Type": "application/json", "X-Strategy-Workspace": "vp-live" },
            body: JSON.stringify({ position, account: choices.account, signal: choices.signal }) })
        : await fetch(url + "/attach-options", { cache: "no-store" });
      const data = await res.json();
      if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Request failed");
      if (position) { setChoices(null); refresh(); }
      else setChoices(data);
    } catch (e) {
      setChoices(null);
      setError(e instanceof Error ? e.message : "Could not verify Kotak position");
    } finally { setBusy(false); }
  }
  return <div className="mt-2">
    <button className="text-sky-300" disabled={busy} onClick={() => void request()}>Attach existing Kotak position</button>
    {error && <p role="alert">{error}</p>}
    {choices && <div className="mt-2 space-y-1 rounded border border-slate-700 p-2">
      <p>VP {choices.signal[1]} at {choices.signal[2]} · {choices.signal[0]}</p>
      {!choices.positions.length ? <p>No matching long NRML option position.</p> :
        <p>Attach the entire holding without buying again. VP monitors the exit and expiry rolls at the attached lot count. If automatic entries were off, they stay off for unrelated signals.</p>}
      {choices.positions.map(p => <button className="block text-sky-300" key={p.instrument_token} disabled={busy}
        onClick={() => void request(p)}>Attach {p.symbol} · {p.quantity} units · expiry {p.expiry}</button>)}
      <button disabled={busy} onClick={() => setChoices(null)}>Close</button>
    </div>}
  </div>;
}

function LotSetting({ index, state, refresh }: { index: string; state: Strategy; refresh: () => Promise<unknown> }) {
  const [draft, setDraft] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const saved = state.lots ?? 1;
  const value = draft ?? String(saved);
  async function save() {
    setBusy(true);
    setError("");
    try {
      const response = await fetch(API_BASE_URL + "/vp-sniper/" + index + "/lots", {
        method: "PUT", headers: { "Content-Type": "application/json", "X-Strategy-Workspace": "vp-live" },
        body: JSON.stringify({ lots: Number(value) }),
      });
      if (!response.ok) throw new Error((await response.json()).detail || "Could not save lots.");
      await refresh();
      setDraft(null);
    } catch (e) { setError(e instanceof Error ? e.message : "Could not save lots."); }
    finally { setBusy(false); }
  }
  if (state.lots_locked) {
    const active = state.position?.lots ?? state.order?.contract.lots ?? (state.position || state.order ? undefined : state.roll_lots);
    return <p>Lots locked{active ? ": " + active : ""} · active position, order or expiry roll</p>;
  }
  return <div className="mt-2 flex items-center gap-2">
    <label>{index} lots <input className="w-20 rounded bg-slate-800 px-2" type="number" min="1" step="1"
      value={value} onChange={e => setDraft(e.target.value)} disabled={busy} /></label>
    <button disabled={busy || Number(value) === saved || !Number.isSafeInteger(Number(value)) || Number(value) < 1}
      onClick={save}>Save lots</button>
    {error && <span role="alert">{error}</span>}
  </div>;
}

const rupees = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR" });

function OpenTrade({ position: p }: { position: NonNullable<Strategy["position"]> }) {
  const positions = useQuery({ queryKey: ["positions"], queryFn: () => apiClient.getPositions(), refetchInterval: 5000 });
  const trades = useQuery({ queryKey: ["trade-book"], queryFn: () => apiClient.getTradeBook(), refetchInterval: 10000 });
  const quote = useQuery({ queryKey: ["vp-premium", p.exchange_segment, p.instrument_token],
    queryFn: () => apiClient.getQuotes([p.instrument_token], p.exchange_segment), refetchInterval: 3000 });
  const held = !positions.isError && positions.data?.positions.find(row =>
    row.instrument_token === p.instrument_token && row.product === p.product && row.exchange_segment === p.exchange_segment
    && row.order_quantity === p.quantity);
  const basis = held && openPositionBasis(held, trades.isError ? null : trades.data?.trades ?? null);
  const confirmedEntry = p.entry_price || (basis && basis.averagePrice) || (held && held.avg_price) || 0;
  const entry = confirmedEntry || p.matched_buy_price || 0;
  const estimate = !confirmedEntry && !!p.matched_buy_price;
  const ltp = !quote.isError && quote.data?.quotes.find(row => row.instrument_token === p.instrument_token)?.ltp || 0;
  const pnl = held && entry > 0 && openPositionPnl({ averagePrice: entry, quantity: p.quantity }, ltp);
  return <div className="my-2 rounded border border-slate-700 p-3">
    <p className="font-semibold">{p.symbol}</p>
    <p>{p.product} | {p.quantity} units{p.lots ? " (" + p.lots + " lot" + (p.lots === 1 ? "" : "s") + ")" : ""} | Expires {p.expiry}</p>
    <dl className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-3">
      <div><dt className="text-slate-400">{estimate ? "Matched buy fill" : "Buy price"}</dt><dd>{entry > 0 ? rupees.format(entry) : "Unavailable"}</dd></div>
      <div><dt className="text-slate-400">Current option LTP</dt><dd>{ltp > 0 ? rupees.format(ltp) : "Unavailable"}</dd></div>
      <div><dt className="text-slate-400">{estimate ? "Estimated open MTM" : "Open MTM"}</dt>
        <dd className={pnl ? (pnl.value < 0 ? "text-red-300" : "text-emerald-300") : ""}>{pnl ? rupees.format(pnl.value) + " (" + pnl.pct.toFixed(2) + "%)" : "Unavailable"}</dd></div>
    </dl>
    {estimate && <p className="mt-2 text-xs text-slate-400">Kotak has not supplied the holding average. Estimate uses the recorded buy fill matching this contract and quantity.</p>}
    {!held && !positions.isLoading && <p>Kotak holding or quantity not verified.</p>}
  </div>;
}

interface LedgerTrade {
  id: number; idx: string; symbol: string; source: string; entry_at: string | null; exit_at: string | null;
  quantity: number; remaining: number; entry_price: number | null; exit_price: number | null;
  realized: number | null; entry_order: string | null; exit_order: string | null; exit_reason: string | null;
}

function TradeLedger() {
  const [open, setOpen] = useState(false);
  const query = useQuery<LedgerTrade[]>({
    queryKey: ["vp-trade-ledger"], enabled: open,
    queryFn: async () => {
      const response = await fetch(API_BASE_URL + "/vp-sniper/ledger", { cache: "no-store" });
      if (!response.ok) throw new Error("Ledger unavailable");
      return (await response.json()).trades;
    },
    refetchInterval: open ? 5000 : false,
  });
  const money = (n: number | null) => n == null ? "Unavailable" : rupees.format(n);
  return <details className="border-t border-slate-700 pt-2" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary className="cursor-pointer font-semibold">VP Sniper trade ledger</summary>
    {query.isError ? <p>Ledger unavailable. Check that the updated live backend is running.</p> :
      !query.data ? <p>Loading ledger...</p> : !query.data.length ? <p>No recorded VP trades.</p> :
      <div className="overflow-x-auto"><table className="w-full text-left text-sm">
        <thead><tr>{["Contract / source", "Status", "Entry / attachment (IST)", "Last exit (IST)", "Units", "Buy price", "Avg sell price", "Realized P&L before fees", "Kotak order IDs"].map(t => <th key={t} className="p-2">{t}</th>)}</tr></thead>
        <tbody>{query.data.map(t => <tr key={t.id} className="border-t border-slate-800">
          <td className="p-2">{t.symbol}<br/>{t.source}</td>
          <td>{t.remaining === 0 ? "Closed" : t.remaining < t.quantity ? "Partially closed" : "Open"}<br/>{t.exit_reason}</td>
          <td>{t.entry_at ? indiaTime(t.entry_at) : "Unknown"}</td><td>{t.exit_at ? indiaTime(t.exit_at) : "-"}</td>
          <td>{t.quantity} ({t.remaining} open)</td><td>{money(t.entry_price)}</td>
          <td>{t.remaining < t.quantity ? money(t.exit_price) : "-"}</td>
          <td>{t.remaining < t.quantity ? money(t.realized) : "-"}</td><td>Buy: {t.entry_order || "-"}<br/>Sell: {t.exit_order || "-"}</td>
        </tr>)}</tbody>
      </table></div>}
  </details>;
}

export function VpSniperLive() {
  const { sessionHealth } = useAuth();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const query = useQuery<Record<string, Strategy>>({
    queryKey: ["vp-sniper-live"],
    queryFn: async () => {
      const response = await fetch(API_BASE_URL + "/vp-sniper", { cache: "no-store" });
      if (!response.ok) throw new Error("Unavailable");
      return response.json();
    },
    refetchInterval: 3000,
  });
  async function change(index: string, action: string) {
    setBusy(true);
    setError("");
    try {
      const response = await fetch(API_BASE_URL + "/vp-sniper/" + index + "/" + action, {
        method: "POST", headers: { "X-Strategy-Workspace": "vp-live" },
      });
      if (!response.ok) throw new Error();
      await query.refetch();
    } catch { setError("Control request failed. Check strategy status before retrying."); }
    finally { setBusy(false); }
  }
  return <section className="space-y-2 rounded-lg border border-slate-700 p-4">
    <h2 className="font-semibold">VP Financials Sniper Â· Automatic live trading</h2>
    <p>Kotak session: {sessionHealth === "active" ? "Active" : sessionHealth.replace("_", " ")}</p>
    <button className="text-sky-300" disabled={busy} onClick={() => change("feed", "show-browser")}>Open live VP sign-in</button>
    <p className="text-sm text-slate-400">Pause stops entries and exits, not the VP signal reader.</p>
    {(query.isError || error) && <p role="alert">{error || "Live strategy status unavailable."}</p>}
    {Object.entries(query.data ?? {}).map(([index, s]) => <div key={index} className="border-t border-slate-800 pt-2 text-sm">
      <h3 className="font-semibold">{index} | {query.isError ? "Trade status unavailable" : s.position ? "Active VP trade" : s.order ? "Order pending" : "No active VP trade"}</h3>
      <p>Automation: {s.enabled ? "Enabled" : "Paused"}{s.order && s.position ? " | Order pending" : ""}</p>
      {s.position && <OpenTrade position={s.position} />}
      <p className="text-slate-400">{s.status}</p>
      <div className="my-2">
        <p className={!query.isError && s.feed?.verified ? "text-emerald-300" : "text-amber-300"}>
          VP feed: {query.isError ? "VP feed status unavailable" : s.feed?.status ?? "VP feed status unavailable"}
        </p>
        <p>Last verified: {s.feed?.verified_at ? indiaTime(s.feed.verified_at) : "Not yet verified"}</p>
        {s.feed?.signal && <p>{(!s.feed.verified || query.isError) && "Last known: "}{s.feed.signal.side} · {s.feed.signal.active ? "Active since" : "Exited"} {indiaTime(s.feed.signal.at)}
           · Futures entry {s.feed.signal.entry}
          {s.feed.signal.stop != null && <> · Futures SL {s.feed.signal.stop}</>}</p>}
      </div>
      <button className="ml-3 text-sky-300" disabled={busy || query.isError} onClick={() => change(index, s.enabled ? "pause" : "enable")}>
        {s.enabled ? "Pause strategy" : "Enable real orders"}
      </button>
      {s.position && s.signal && <p>Linked VP signal: {s.signal[1]} at {s.signal[2]} | {indiaTime(s.signal[0])}</p>}
      <LotSetting key={String(s.lots_locked)} index={index} state={s} refresh={query.refetch} />
      {!s.position && !s.order && !s.blocked && !query.isError && <AttachPosition index={index} refresh={() => void query.refetch()} />}
      {s.blocked && <p role="alert">{s.blocked}</p>}
      {s.alert && <p>Last alert: {s.alert} {s.mail}</p>}
      {s.enabled && s.blocked && s.blocked === s.alert && s.position &&
        <button disabled={busy} onClick={() => change(index, "retry-exit")}>Recheck exit spread</button>}
    </div>)}
    <TradeLedger />
  </section>;
}
