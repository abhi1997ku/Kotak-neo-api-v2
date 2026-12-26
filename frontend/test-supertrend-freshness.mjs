import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import ts from "typescript";

const require = createRequire(import.meta.url);
const source = readFileSync(new URL("./src/components/SupertrendPaper.tsx", import.meta.url), "utf8");
const compiled = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
}).outputText;
const exports = {};
let query;
new Function("exports", "require", compiled)(exports, name => {
  if (name === "@tanstack/react-query") return { useQuery: () => query };
  if (name === "../services/api") return { API_BASE_URL: "/api" };
  return require(name);
});

const at = time => `2026-12-07T${time}+05:30`;
function render(time, signal, input, { dataError, running = true, queryError = false, index = "BANKNIFTY" } = {}) {
  const now = at(time);
  query = {
    isError: queryError,
    error: queryError ? new Error("Worker request failed") : null,
    data: {
      running, updated_at: now, client_clock_at: performance.now(), server_clock_upper: Date.parse(now),
      config: { symbols: [index], timeframe_minutes: 1, banknifty_timeframe_minutes: 15, stream_close_grace_seconds: 3 },
      symbols: {
        [index]: {
          status: dataError ?? "WAITING_COLOUR_CHANGE", colour: "green", last_bar: signal,
          last_input_bar: input, data_error: dataError,
          quote_clock: { status: "RECEIPT_ONLY_ESTIMATE", receipt_time_verified: true, received_at: now },
        },
      },
    },
  };
  return renderToStaticMarkup(React.createElement(exports.default));
}

const warning = /Data delayed/;
assert.doesNotMatch(render("09:49:10", at("09:45:00"), at("09:49:00")), warning);
assert.match(render("09:49:10", at("09:45:00"), at("09:45:00")), /overdue 1 minute input/);
assert.match(render("10:00:04", at("09:45:00"), at("10:00:00")), /overdue signal candle/);
assert.doesNotMatch(render("10:00:01", at("09:45:00"), at("09:59:00")), warning);
assert.doesNotMatch(render("10:00:04", at("10:00:00"), at("10:00:00")), warning);

const priorClose = "2026-12-04T15:30:00+05:30";
const openingWait = render("09:20:10", priorClose, at("09:20:00"), { dataError: "STALE_CANDLES" });
assert.match(openingWait, /Waiting for the first completed 15-minute signal candle/);
assert.doesNotMatch(openingWait, warning);
assert.match(render("09:20:10", priorClose, at("09:20:00"), { dataError: "STREAM_GAP_WAITING_REPAIR" }), warning);
assert.match(render("09:20:10", priorClose, at("09:19:00"), { dataError: "STALE_CANDLES" }), warning);
assert.match(render("09:49:10", at("09:45:00"), at("09:49:00"), { running: false }), warning);
assert.match(render("09:49:10", at("09:45:00"), at("09:49:00"), { queryError: true }), warning);

assert.doesNotMatch(render("09:49:10", at("09:49:00"), undefined, { index: "NIFTY" }), warning);
assert.match(render("09:49:10", at("09:48:00"), at("09:49:00"), { index: "NIFTY" }), warning);
console.log("Supertrend signal freshness checks passed");
