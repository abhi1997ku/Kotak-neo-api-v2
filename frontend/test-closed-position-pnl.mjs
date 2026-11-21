import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import ts from 'typescript';

const source = readFileSync(new URL('./src/services/closedPositionPnl.ts', import.meta.url), 'utf8');
const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText;
const exports = {};
new Function('exports', compiled)(exports);
const { summarizeClosedTrades } = exports;
const symbol = 'NIFTY26NOV25200PE';
const execution = (id, side, qty, price, timestamp, extra = {}) => ({
  trade_id: id, order_id: `order-${id}`, symbol, product: 'NRML', exchange_segment: 'nse_fo',
  side, qty, price, timestamp: `18-Nov-2026 ${timestamp}`, ...extra,
});
const total = result => result.trades.reduce((sum, row) => sum + row.realized_pnl, 0);
const actual = [
  execution('1', 'BUY', 195, 154.90, '11:00:47'),
  execution('2', 'SELL', 195, 158.65, '11:01:46'),
  execution('3', 'SELL', 65, 134.90, '11:20:54'),
];
const closed = summarizeClosedTrades(actual);
assert.equal(closed.complete, true);
assert.equal(closed.trades.length, 1);
assert.equal(total(closed), 731.25);
assert.equal(closed.trades[0].quantity, 195);
assert.equal(closed.trades[0].average_entry, 154.9);
assert.equal(closed.trades[0].average_exit, 158.65);
assert.equal(closed.trades[0].product, 'NRML');
assert.equal(closed.trades[0].exchange_segment, 'nse_fo');
assert.deepEqual(summarizeClosedTrades([...actual].reverse()), closed);

const shortCycle = [execution('s1', 'SELL', 65, 150, '10:00:00'), execution('s2', 'BUY', 65, 140, '10:01:00'), execution('s3', 'BUY', 65, 130, '10:02:00')];
assert.equal(total(summarizeClosedTrades(shortCycle)), 650);
assert.equal(summarizeClosedTrades(shortCycle).trades[0].direction, 'SHORT');
const partial = [execution('p1', 'BUY', 65, 100, '10:00:00'), execution('p2', 'BUY', 65, 120, '10:01:00'), execution('p3', 'SELL', 65, 130, '10:02:00')];
assert.equal(total(summarizeClosedTrades(partial)), 1950);
const reversal = [execution('r1', 'SELL', 65, 150, '10:00:00'), execution('r2', 'BUY', 130, 140, '10:01:00'), execution('r3', 'SELL', 65, 145, '10:02:00')];
assert.equal(total(summarizeClosedTrades(reversal)), 975);
assert.deepEqual(new Set(summarizeClosedTrades(reversal).trades.map(row => row.direction)), new Set(['LONG', 'SHORT']));

// Opposing fills in different products or exchanges cannot close one another.
for (const separate of [{ product: 'MIS' }, { exchange_segment: 'bse_fo' }]) {
  const isolated = [execution('a', 'BUY', 65, 100, '10:00:00'), execution('b', 'SELL', 65, 120, '10:01:00', separate)];
  assert.deepEqual(summarizeClosedTrades(isolated), { trades: [], complete: true });
  const closedSeparate = [...isolated, execution('c', 'SELL', 65, 110, '10:02:00'), execution('d', 'BUY', 65, 115, '10:03:00', separate)];
  assert.equal(summarizeClosedTrades(closedSeparate).trades.length, 2);
  assert.equal(total(summarizeClosedTrades(closedSeparate)), 975);
}
const equity = [execution('e1', 'BUY', 2, 100, '10:00:00', { symbol: 'tcs-eq', exchange_segment: 'nse_cm', product: 'CNC' }), execution('e2', 'SELL', 2, 110, '10:01:00', { symbol: 'TCS', exchange_segment: 'nse_cm', product: 'CNC' })];
assert.equal(total(summarizeClosedTrades(equity)), 20);
assert.equal(summarizeClosedTrades(equity).trades[0].symbol, 'TCS');

assert.deepEqual(summarizeClosedTrades([...actual, { ...actual[0] }, { ...actual[1] }]), closed, 'identical executions must not count twice');
assert.deepEqual(summarizeClosedTrades([...actual, { ...actual[0], price: 155 }]), { trades: [], complete: false });
const otherProductIds = actual.map(row => ({ ...row, product: 'MIS' }));
assert.equal(total(summarizeClosedTrades([...actual, ...otherProductIds])), 1462.5, 'execution ids are scoped to instrument identity');

for (const invalid of [{ product: '' }, { exchange_segment: '' }, { symbol: '' }, { trade_id: '' }, { timestamp: 'bad' }, { qty: 0 }, { qty: 1.5 }, { qty: Number.MAX_SAFE_INTEGER + 1 }, { price: NaN }, { price: Infinity }, { price: -1 }, { side: 'UNKNOWN' }]) {
  assert.deepEqual(summarizeClosedTrades([...actual, { ...actual[2], trade_id: 'invalid', ...invalid }]), { trades: [], complete: false });
}
assert.deepEqual(summarizeClosedTrades([execution('t1', 'BUY', 65, 100, '10:00:00'), execution('t2', 'SELL', 65, 110, '10:00:00')]), { trades: [], complete: false });
assert.deepEqual(summarizeClosedTrades([execution('t1', 'BUY', 65, 100, '10:00:00'), execution('t2', 'SELL', 65, 110, '10:00:00', { product: 'MIS' })]), { trades: [], complete: true });
assert.deepEqual(summarizeClosedTrades([]), { trades: [], complete: true });
console.log('Closed P&L checks passed: actual repeated cycle, shorts/reversals, FIFO partial exits, isolated products/exchanges, duplicates and invalid histories.');
