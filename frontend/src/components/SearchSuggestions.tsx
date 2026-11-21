import { useState, useEffect } from "react";
import { Search } from "lucide-react";
import { apiClient } from "../services/api";

export interface SearchInstrument {
  symbol: string;
  name: string;
  exchange: string;
  trading_symbol?: string;
  exchange_segment?: string;
  instrument_token?: string;
  lot_size?: number;
}

interface SearchSuggestionsProps {
  onSelectSymbol: (symbol: SearchInstrument) => void;
  onOrderRequest: (symbol: SearchInstrument, side: "BUY" | "SELL") => void;
  onBasketRequest?: (symbol: SearchInstrument) => void;
}

export function SearchSuggestions({ onSelectSymbol, onOrderRequest, onBasketRequest }: SearchSuggestionsProps) {
  const [query, setQuery] = useState("");
  const [exchange, setExchange] = useState("NSE");
  const [message, setMessage] = useState("");
  const [suggestions, setSuggestions] = useState<SearchInstrument[]>([]);
  const [isOpen, setIsOpen] = useState(false);
  const [isLoading, setIsLoading] = useState(false);

  useEffect(() => {
    let active = true;
    setSuggestions([]);
    setMessage("");
    if (!query.trim()) {
      setSuggestions([]);
      setIsOpen(false);
      return;
    }

    const fetchSuggestions = async () => {
      setIsLoading(true);
      try {
        const response = await apiClient.searchSymbol(query, exchange);
        if (!active) return;
        setSuggestions(response.results ?? []);
        setMessage(response.message || "");
        setIsOpen(true);
      } catch (err) {
        if (!active) return;
        console.error("Search error:", err);
        setSuggestions([]);
        setMessage("Search unavailable. Please retry.");
        setIsOpen(true);
      } finally {
        if (active) setIsLoading(false);
      }
    };

    const timer = setTimeout(fetchSuggestions, 300); // Debounce
    return () => { active = false; clearTimeout(timer); };
  }, [query, exchange]);

  const handleSelectSymbol = (symbol: SearchInstrument) => {
    onSelectSymbol(symbol);
    setQuery("");
    setSuggestions([]);
    setIsOpen(false);
  };

  const handleOrderRequest = (symbol: SearchInstrument, side: "BUY" | "SELL") => {
    onOrderRequest(symbol, side);
    setQuery("");
    setSuggestions([]);
    setIsOpen(false);
  };

  const handleBasketRequest = (symbol: SearchInstrument) => {
    onBasketRequest?.(symbol);
    setQuery("");
    setSuggestions([]);
    setIsOpen(false);
  };

  return (
    <div className="relative w-full">
      <div className="mb-2 flex gap-2" aria-label="Search instrument type">
        {[["NSE", "Equities"], ["OPTIONS", "Options"]].map(([value, label]) => (
          <button key={value} type="button" aria-pressed={exchange === value} onClick={() => setExchange(value)} className={`rounded px-3 py-1 text-xs ${exchange === value ? "bg-blue-600 text-white" : "bg-slate-800 text-slate-300"}`}>{label}</button>
        ))}
      </div>
      <div className="relative">
        <Search className="absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
        <input
          type="text"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onFocus={() => suggestions.length > 0 && setIsOpen(true)}
          placeholder={exchange === "OPTIONS" ? "TCS, TCS 3000 CE..." : "Search symbol, equity, index..."}
          className="w-full rounded-md border border-slate-700 bg-slate-800 pl-10 pr-3 py-2 text-sm text-slate-100 placeholder-slate-500 outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-500/20"
        />
      </div>

      {/* Suggestions Dropdown */}
      {isOpen && (
        <div className="absolute top-full left-0 right-0 mt-1 max-h-64 overflow-y-auto rounded-md border border-slate-700 bg-slate-800 shadow-lg z-50">
          {isLoading ? (
            <div className="px-3 py-2 text-sm text-slate-400">Loading...</div>
          ) : suggestions.length === 0 ? (
            <div className="px-3 py-2 text-sm text-slate-400">{message || "No results found"}</div>
          ) : (
            <div className="divide-y divide-slate-700">
              {message && <p className="px-3 py-2 text-xs text-slate-400">{message}</p>}
              {suggestions.map((symbol) => (
                <div key={`${symbol.exchange}-${symbol.symbol}`} className="space-y-2 px-3 py-2 hover:bg-slate-700/70">
                  <button type="button" onClick={() => handleSelectSymbol(symbol)} className="block w-full min-w-0 text-left">
                    <div className="truncate font-semibold text-slate-100">{symbol.symbol}</div>
                    <div className="truncate text-xs text-slate-400">{symbol.name}</div>
                  </button>
                  <div className="flex flex-wrap gap-2">
                    <button type="button" onClick={() => handleOrderRequest(symbol, "BUY")} className="rounded bg-emerald-700/80 px-3 py-1 text-xs font-semibold text-white hover:bg-emerald-600">Buy</button>
                    <button type="button" onClick={() => handleOrderRequest(symbol, "SELL")} className="rounded bg-red-700/80 px-3 py-1 text-xs font-semibold text-white hover:bg-red-600">Sell</button>
                    {onBasketRequest && <button type="button" aria-label={`Add ${symbol.symbol} to basket`} onClick={() => handleBasketRequest(symbol)} className="rounded border border-sky-600 bg-sky-900/50 px-3 py-1 text-xs font-semibold text-sky-100 hover:bg-sky-800">+ Basket</button>}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
