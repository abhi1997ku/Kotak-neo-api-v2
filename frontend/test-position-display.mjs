import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ts from 'typescript';

const require = createRequire(import.meta.url);
function compile(path, imports = require) {
  const source = readFileSync(new URL(path, import.meta.url), 'utf8');
  const compiled = ts.transpileModule(source, { compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX,
  } }).outputText;
  const exports = {};
  new Function('exports', 'require', compiled)(exports, imports);
  return exports;
}

const display = compile('./src/services/positionDisplay.ts');
const { positionKey, positionQuantity, positionQuantityLabel, positionStreamKey, sortPositions } = display;
const short = { symbol: 'NIFTY26NOV25000CE', product: 'NRML', exchange_segment: 'nse_fo',
  instrument_token: '100', qty: -2, order_quantity: -130, avg_price: 150, current_price: 140, pnl: 1300, pnl_pct: 6.67 };
const long = { ...short, symbol: 'NIFTY26NOV24900PE', instrument_token: '101', qty: 1, order_quantity: 65 };
const third = { ...long, symbol: 'NIFTY26NOV25100CE', instrument_token: '102' };
const sameContractMis = { ...short, product: 'MIS' };
assert.equal(positionQuantity(short), -130);
assert.equal(positionQuantityLabel(short), '-2 lots (-130 units)');
assert.equal(positionQuantityLabel(long), '1 lots (65 units)');
assert.equal(positionQuantityLabel({ ...short, qty: -130 }), '-130 units');
assert.equal(positionQuantityLabel({ ...short, exchange_segment: 'nse_cm', qty: -10, order_quantity: undefined }), '-10 units');
assert.equal(positionQuantity({ ...short, order_quantity: 0 }), 0);
assert.notEqual(positionKey(short), positionKey(sameContractMis));
assert.notEqual(positionKey(short), positionKey({ ...short, exchange_segment: 'bse_fo' }));

const snapshots = [
  [short, long, third], [third, long, short], [long, short, third],
  [short, third, long], [third, short, long], [long, third, short],
];
const expectedKeys = sortPositions(snapshots[0]).map(positionKey);
const streamKey = positionStreamKey(snapshots[0]);
for (const snapshot of snapshots) {
  const original = [...snapshot];
  assert.deepEqual(sortPositions(snapshot).map(positionKey), expectedKeys);
  assert.deepEqual(snapshot, original, 'sorting must not mutate the shared query cache');
  assert.equal(positionStreamKey(snapshot), streamKey);
}
assert.equal(positionStreamKey([...snapshots[0], sameContractMis]), streamKey);
assert.equal(positionStreamKey(snapshots[0].map(row => ({ ...row, current_price: 160, pnl: -300, order_quantity: row.order_quantity * 2 }))), streamKey);
assert.notEqual(positionStreamKey([short, long]), streamKey);
assert.equal(positionStreamKey([{ ...short, qty: 0, order_quantity: 0 }]), '[]');

// Render the actual panels against changing broker snapshots; no API or socket
// calls run in these tests. This catches accidental abs() or unsorted rendering.
let snapshot = snapshots[0];
const imports = name => {
  if (name === 'react') return { ...React, useLayoutEffect() {}, useState(initial) {
    // Track the three fixture contracts in the scalp panel as recent orders.
    return React.useState(Array.isArray(initial) ? snapshots[0].map(row => ({ symbol: row.symbol })) : initial);
  } };
  if (name === '@tanstack/react-query') return {
    useQuery: ({ queryKey }) => ({ data: queryKey[0] === 'positions' ? { positions: snapshot } : { trades: [] }, isLoading: false, isError: false }),
    useQueryClient: () => ({}),
  };
  if (name === '../services/api') return { apiClient: {} };
  if (name === '../services/positionDisplay') return display;
  if (name === '../services/openScalpFills') return compile('./src/services/openScalpFills.ts');
  if (name === '../services/openPositionPnl') return compile('./src/services/openPositionPnl.ts', () => compile('./src/services/openScalpFills.ts'));
  if (name === '../services/closedPositionPnl') return compile('./src/services/closedPositionPnl.ts');
  return require(name);
};
const { PositionsPanel } = compile('./src/components/PositionsPanel.tsx', imports);
const { QuickScalpPanel } = compile('./src/components/QuickScalpPanel.tsx', imports);
for (const Component of [PositionsPanel, QuickScalpPanel]) {
  let expectedHtml;
  for (snapshot of snapshots) {
    const html = renderToStaticMarkup(React.createElement(Component, { onExitPosition() {}, chains: [], symbol: 'NIFTY', expiry: '26NOV2026', ready: true }));
    assert.ok(html.includes('SHORT'));
    assert.ok(html.includes(Component === PositionsPanel ? '-2 lots (-130 units)' : 'Open quantity: -130'));
    if (expectedHtml) assert.equal(html, expectedHtml, 'permuted broker rows must render identically');
    expectedHtml = html;
  }
}
console.log('Position display checks passed: signed shorts, stable rows, stable subscriptions, both rendered panels.');
