import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import React from 'react';
import ts from 'typescript';

const require = createRequire(import.meta.url);
const load = (path, imports = require) => {
  const code = ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const exports = {};
  new Function('exports', 'require', code)(exports, imports);
  return exports;
};
const display = load('./src/services/positionDisplay.ts');
const { positionExitLegs } = load('./src/services/positionExits.ts', () => display);
const short = { symbol: 'NIFTY26NOV25000CE', product: 'NRML', exchange_segment: 'nse_fo',
  instrument_token: '100', qty: -2, order_quantity: -130, avg_price: 150, current_price: 140, pnl: 1300, pnl_pct: 6.67 };
const long = { ...short, symbol: 'NIFTY26NOV24900PE', instrument_token: '101', qty: 1, order_quantity: 65 };
const legs = positionExitLegs([long, short]);
assert.deepEqual(legs.map(leg => [leg.transaction_type, leg.quantity, leg.expected_quantity]), [['BUY', 130, -130], ['SELL', 65, 65]]);
assert.equal(legs[0].scrip_token, short.instrument_token);
assert.equal(legs[0].product, short.product);
assert.equal(positionExitLegs([{ ...short, qty: -0.5, order_quantity: -32 }])[0].quantity, 32);
assert.equal(positionExitLegs([short, { ...short, product: 'MIS' }]).length, 2);
for (const patch of [{ order_quantity: undefined }, { order_quantity: 0 }, { order_quantity: NaN }, { instrument_token: '' }, { product: '' }]) {
  assert.throws(() => positionExitLegs([{ ...short, ...patch }]));
}
assert.throws(() => positionExitLegs([short, short]), /Duplicate position/);
assert.throws(() => positionExitLegs([]));
assert.throws(() => positionExitLegs(Array(21).fill(short)), /between 1 and 20/);

// Drive the real Positions panel's selection and review callbacks. No broker
// submission occurs until a separate batch review form is explicitly submitted.
let state = [], cursor = 0, received = null;
const imports = name => {
  if (name === 'react') return { ...React,
    useState(initial) {
      const slot = cursor++;
      if (!(slot in state)) state[slot] = typeof initial === 'function' ? initial() : initial;
      return [state[slot], value => { state[slot] = typeof value === 'function' ? value(state[slot]) : value; }];
    }, useRef: () => ({ current: null }), useEffect() {}, useLayoutEffect() {}, useMemo: fn => fn(),
  };
  if (name === '@tanstack/react-query') return { useQuery: ({ queryKey }) => ({ data: queryKey[0] === 'positions' ? { positions: [long, short] } : { trades: [] } }) };
  if (name === '../services/api') return { apiClient: {} };
  if (name === '../services/positionDisplay') return display;
  if (name === '../services/openPositionPnl') return load('./src/services/openPositionPnl.ts', () => load('./src/services/openScalpFills.ts'));
  if (name === '../services/closedPositionPnl') return load('./src/services/closedPositionPnl.ts');
  return require(name);
};
const { PositionsPanel } = load('./src/components/PositionsPanel.tsx', imports);
const render = () => { cursor = 0; return PositionsPanel({ onExitPosition() {}, onExitPositions: rows => { received = rows; } }); };
function nodes(node) {
  if (!node || typeof node !== 'object') return [];
  if (Array.isArray(node)) return node.flatMap(nodes);
  return [node, ...nodes(node.props?.children)];
}
const label = node => (Array.isArray(node) ? node.map(label).join('') : typeof node === 'string' || typeof node === 'number' ? String(node) : label(node?.props?.children || []));
let tree = nodes(render());
assert.equal(tree.find(node => node.type === 'button' && label(node) === 'Exit selected (0)').props.disabled, true);
tree.find(node => node.type === 'input' && node.props['aria-label'] === `Select ${short.symbol} NRML nse_fo`).props.onChange({ target: { checked: true } });
tree = nodes(render());
tree.find(node => node.type === 'button' && label(node) === 'Exit selected (1)').props.onClick();
assert.deepEqual(received, [short]);
tree.find(node => node.type === 'button' && label(node) === 'Exit all (2)').props.onClick();
assert.equal(received.length, 2);
tree.find(node => node.type === 'input' && node.props['aria-label'] === 'Select all open positions').props.onChange({ target: { checked: true } });
assert.ok(nodes(render()).find(node => node.type === 'button' && label(node) === 'Exit selected (2)'));
console.log('Position exit checks passed: short/long sides, exact units, stale/missing metadata, selection and Exit All review.');
