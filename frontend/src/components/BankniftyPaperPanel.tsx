import { useEffect, useState } from "react";
import { API_BASE_URL } from "../services/api";
import IndstocksIndexQuotes from "./IndstocksIndexQuotes";
import OptionPaper from "./OptionPaper";
import SupertrendPaper from "./SupertrendPaper";
import TrendikaterrPaper from "./TrendikaterrPaper";
import VpSniperPaper from "./VpSniperPaper";

const strategies = { supertrend: "Supertrend", "trend-following": "Trend Following", "vp-sniper": "VP Sniper" } as const;
type Strategy = keyof typeof strategies;

const tokenUrl = `${API_BASE_URL}/paper-data/indstocks/token`;

function IndstocksToken() {
  const [prompt, setPrompt] = useState(false);
  const [editing, setEditing] = useState(false);
  const [token, setToken] = useState("");
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    async function refresh() {
      try {
        const response = await fetch(tokenUrl, { signal: controller.signal, cache: "no-store" });
        if (response.ok) setPrompt((await response.json()).prompt === true);
      } catch {
        // The manual form remains available while the backend reconnects.
      }
    }
    void refresh();
    const timer = setInterval(refresh, 60_000);
    return () => { clearInterval(timer); controller.abort(); };
  }, []);

  return <div className="rounded-lg border border-slate-700 p-4">
    {prompt || editing ? <form className="space-y-2" onSubmit={async (event) => {
      event.preventDefault();
      setSaving(true);
      setMessage("");
      try {
        const response = await fetch(tokenUrl, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ token }),
        });
        if (!response.ok) {
          setMessage(response.status === 422
            ? "INDstocks could not verify this token. Check it and retry."
            : "Could not save the INDstocks token.");
          return;
        }
        setToken("");
        setPrompt(false);
        setEditing(false);
        setMessage("INDstocks token verified and saved.");
      } catch {
        setMessage("Could not reach the strategy backend. Try again when it is running.");
      } finally {
        setSaving(false);
      }
    }}>
      <label htmlFor="paper-indstocks-token" className="block font-medium">INDstocks access token</label>
      <input id="paper-indstocks-token" type="password" autoComplete="off" spellCheck={false}
        className="rounded border border-slate-600 bg-slate-950 px-3 py-2"
        required maxLength={8192} value={token} onChange={(event) => setToken(event.target.value)} />
      <button className="ml-2 rounded bg-blue-700 px-3 py-2 disabled:opacity-50"
        disabled={saving || !token.trim()}>{saving ? "Verifying…" : "Verify and save"}</button>
    </form> : <button className="text-sm text-blue-300" onClick={() => setEditing(true)}>Update INDstocks token</button>}
    {message && <p role="status" className="mt-2 text-sm text-slate-300">{message}</p>}
  </div>;
}

export default function BankniftyPaperPanel() {
  const [strategy, setStrategy] = useState<Strategy>(() => {
    const requested = new URLSearchParams(window.location.search).get("strategy");
    return requested === "trend-following" || requested === "vp-sniper" ? requested : "supertrend";
  });
  function selectStrategy(name: Strategy) {
    const url = new URL(window.location.href);
    url.searchParams.set("strategy", name);
    window.history.replaceState(window.history.state, "", url);
    setStrategy(name);
  }
  return <section className="space-y-5 rounded-xl border border-slate-700 bg-slate-900 p-5 text-slate-100">
    <header className="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Index Strategy Lab</h1>
        <p className="text-sm text-slate-400">NIFTY 50 &amp; BANK NIFTY</p>
      </div>
      <span className="rounded-full border border-sky-800 bg-sky-950 px-3 py-1 text-xs font-medium text-sky-200">Simulated fills</span>
    </header>
    <IndstocksToken />
    <IndstocksIndexQuotes />
    <nav aria-label="Index strategies" className="flex gap-2">
      {(Object.keys(strategies) as Strategy[]).map((name) => (
        <button key={name} type="button" aria-pressed={strategy === name}
          className={`rounded border border-slate-600 px-3 py-2 ${strategy === name ? "bg-blue-700" : "bg-slate-800"}`}
          onClick={() => selectStrategy(name)}>{strategies[name]}</button>
      ))}
    </nav>
    {strategy === "supertrend" ? <>
      <SupertrendPaper />
      <details><summary>Archived strategy history</summary><OptionPaper /></details>
    </> : strategy === "vp-sniper" ? <VpSniperPaper /> : <section aria-labelledby="trend-following-title" className="space-y-3 rounded-lg border border-slate-700 p-4">
      <h2 id="trend-following-title" className="text-lg font-semibold">Trend Following</h2>
      <p className="text-slate-300">The chart reader opens INDstocks next to this dashboard. Keep the chart tab open and its Chrome window unminimized.</p>
      <a href="https://indmoney.com/indstocks/app/tv?theme=light" target="_blank" rel="noopener noreferrer"
        className="inline-block rounded bg-blue-700 px-3 py-2">Open INDstocks charts</a>
      <p className="text-sm text-slate-300">Carry the latest signal into 09:16 IST. Reverse on a confirmed flip and square off at 15:15 IST.</p>
      <TrendikaterrPaper />
    </section>}
  </section>;
}
