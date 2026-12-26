// A full navigation between workspaces gives each backend its own auth/query state.
const url = new URL(window.location.href);
const workspace = url.searchParams.get("workspace");
export const isResearchWorkspace = (workspace === "strategy" || workspace === "paper")
  || window.location.port === "5174";

if (isResearchWorkspace) {
  url.searchParams.set("workspace", "strategy");
  if (url.searchParams.get("strategy") === "trendikaterr") url.searchParams.set("strategy", "trend-following");
  if (url.hash === "#banknifty-paper") url.hash = "index-strategies";
  if (url.hash === "#stock-paper") url.hash = "stock-swing";
  if (url.href !== window.location.href) window.history.replaceState(window.history.state, "", url);
  document.title = "Strategy Workspace";
}
