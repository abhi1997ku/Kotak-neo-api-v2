import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { AuthProvider, useAuth } from "./contexts/AuthContext";
import { LoginForm } from "./components/LoginForm";
import { Dashboard } from "./components/Dashboard";
import { useEffect, useState, lazy, Suspense } from "react";
import { isResearchWorkspace } from "./services/workspace";
const BankniftyPaperPanel = lazy(() => import("./components/BankniftyPaperPanel"));
const IntradayStocksPanel = lazy(() => import("./components/IntradayStocksPanel"));
const ScreenerPanel = lazy(() => import("./components/ScreenerPanel").then(module => ({ default: module.ScreenerPanel })));

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
});

function AppContent() {
  const { isAuthenticated, isInitializing } = useAuth();

  if (isInitializing) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-slate-950 text-sm text-slate-400">
        Checking Kotak session...
      </div>
    );
  }

  return isAuthenticated ? <Suspense fallback={<p>Loading workspace...</p>}><Dashboard /></Suspense> : <>
    <div className="bg-slate-900 p-3 text-center text-sm text-slate-300">
      Live trading login
    </div>
    <LoginForm />
  </>;
}

function App() {
  const [intradayPaper, setIntradayPaper] = useState(window.location.hash === "#intraday-stocks");
  const [swingPaper, setSwingPaper] = useState(window.location.hash === "#stock-swing");
  useEffect(() => {
    const update = () => { setSwingPaper(window.location.hash === "#stock-swing"); setIntradayPaper(window.location.hash === "#intraday-stocks"); };
    window.addEventListener("hashchange", update);
    return () => window.removeEventListener("hashchange", update);
  }, []);

  return (
    <QueryClientProvider client={queryClient}>
      {isResearchWorkspace ? (
        <main className="min-h-screen bg-slate-950 p-4 md:p-8">
          <div className="mx-auto max-w-7xl">
            <nav aria-label="Strategy navigation" className="mb-4 flex flex-wrap gap-4 text-sm text-slate-400">
              <span>Strategy workspace · Supertrend options</span>
              <a href="#index-strategies" aria-current={!swingPaper && !intradayPaper ? "page" : undefined} className={!swingPaper && !intradayPaper ? "text-emerald-300" : "hover:text-slate-100"}>Index strategies</a>
              <a href="#intraday-stocks" aria-current={intradayPaper ? "page" : undefined} className={intradayPaper ? "text-emerald-300" : "hover:text-slate-100"}>Intraday stock history</a>
              <a href="#stock-swing" aria-current={swingPaper ? "page" : undefined} className={swingPaper ? "text-emerald-300" : "hover:text-slate-100"}>Stock swing history</a>
              <a href="http://localhost:5173/">Live terminal</a>
            </nav>
            <Suspense fallback={<p className="text-slate-300">Loading strategy workspace…</p>}>
              {intradayPaper ? <IntradayStocksPanel /> : swingPaper ? <ScreenerPanel /> : <BankniftyPaperPanel />}
            </Suspense>
          </div>
        </main>
      ) : (
        <AuthProvider><AppContent /></AuthProvider>
      )}
    </QueryClientProvider>
  );
}

export default App;
