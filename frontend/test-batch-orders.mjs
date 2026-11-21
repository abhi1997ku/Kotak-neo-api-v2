import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { webcrypto } from 'node:crypto';
import ts from 'typescript';

const require = createRequire(import.meta.url);
function compile(path, imports = require) {
  const compiled = ts.transpileModule(readFileSync(new URL(path, import.meta.url), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
  }).outputText;
  const exports = {};
  new Function('exports', 'require', compiled)(exports, imports);
  return exports;
}
const service = compile('./src/services/batchOrders.ts', name => name === './api' ? { API_BASE_URL: 'http://test.invalid/api' } : require(name));
const { prepareBatch, batchOrders, sortedBatchLegs } = service;
const buy = { exchange_segment: 'nse_fo', product: 'NRML', order_type: 'MKT', transaction_type: 'BUY',
  quantity: 130, price: 99, trading_symbol: 'NIFTY26NOV25000CE', scrip_token: '123', lot_size: 65 };
const buy2 = { ...buy, trading_symbol: 'BUY2', scrip_token: '124' };
const sell = { ...buy, transaction_type: 'SELL', trading_symbol: 'SELL1', scrip_token: '125' };
const sell2 = { ...sell, trading_symbol: 'SELL2', scrip_token: '126' };
const unsorted = [sell, buy2, sell2, buy];
assert.deepEqual(sortedBatchLegs('basket', unsorted), [buy2, buy, sell, sell2], 'basket groups BUY first and preserves each side sequence');
assert.deepEqual(unsorted, [sell, buy2, sell2, buy], 'ordering must not mutate source draft');
assert.deepEqual(sortedBatchLegs('exit', unsorted), unsorted, 'exit order must remain unchanged');
assert.deepEqual(sortedBatchLegs('basket', [buy2, buy, sell, sell2].map(leg => leg === buy2 ? { ...leg, transaction_type: 'SELL' } : leg)).map(leg => leg.trading_symbol), [buy.trading_symbol, buy2.trading_symbol, sell.trading_symbol, sell2.trading_symbol], 'editing a side restores BUY-first order');
assert.deepEqual(prepareBatch('basket', unsorted).map(leg => leg.trading_symbol), [buy2.trading_symbol, buy.trading_symbol, sell.trading_symbol, sell2.trading_symbol], 'wire payload enforces reviewed BUY-first order');
const result = { request_id: 'test-id', mode: 'basket', state: 'ACKNOWLEDGED', legs: [{ ...buy, status: 'ACKNOWLEDGED', order_id: '12345' }] };
const payload = prepareBatch('basket', [buy])[0];
assert.equal(payload.quantity, 130, 'quantity stays in contract units');
assert.equal(payload.lot_size, undefined, 'UI lot size is never sent as broker metadata');
assert.equal(payload.price, undefined, 'market order has no stale limit price');
assert.equal(prepareBatch('basket', [{ ...buy, order_type: 'L', price: 100 }])[0].price, 100);
assert.throws(() => prepareBatch('basket', [{ ...buy, quantity: 66 }]), /multiple of 65/);
assert.throws(() => prepareBatch('basket', [{ ...buy, quantity: 65.5 }]), /whole number/);
assert.throws(() => prepareBatch('basket', [{ ...buy, lot_size: undefined }]), /lot size/);
assert.throws(() => prepareBatch('basket', [{ ...buy, order_type: 'L', price: Infinity }]), /positive limit/);
assert.throws(() => prepareBatch('basket', [{ ...buy, scrip_token: '' }]), /instrument token/);
assert.throws(() => prepareBatch('basket', [buy, { ...buy, transaction_type: 'SELL' }]), /appears twice/);
assert.equal(prepareBatch('basket', [buy, { ...buy, product: 'MIS' }]).length, 2);
assert.throws(() => prepareBatch('basket', []), /between 1 and 20/);
assert.throws(() => prepareBatch('basket', Array(21).fill(buy)), /between 1 and 20/);
assert.equal(prepareBatch('exit', [{ ...buy, lot_size: undefined, expected_quantity: -130 }])[0].transaction_type, 'BUY');
assert.equal(prepareBatch('exit', [{ ...buy, transaction_type: 'SELL', expected_quantity: 130 }])[0].transaction_type, 'SELL');
assert.throws(() => prepareBatch('exit', [{ ...buy, expected_quantity: 130 }]), /exit side/);
assert.throws(() => prepareBatch('exit', [{ ...buy, expected_quantity: -65 }]), /exit quantity/);
assert.throws(() => prepareBatch('exit', [{ ...buy, expected_quantity: 0 }]), /signed open quantity/);

const originalFetch = globalThis.fetch;
const calls = [];
try {
  globalThis.fetch = async (url, options) => {
    calls.push({ url, ...options });
    return { ok: true, json: async () => result };
  };
  await batchOrders.submit('test-id', 'basket', [buy]);
  await batchOrders.status('test-id');
  assert.equal(calls.length, 2);
  assert.equal(calls[0].method, 'POST');
  assert.deepEqual(JSON.parse(calls[0].body), { request_id: 'test-id', mode: 'basket', legs: [payload] });
  assert.equal(calls[1].method, 'GET');
  assert.ok(calls[1].url.endsWith('/orders/batch/test-id'));
  globalThis.fetch = async () => { calls.push('network-failure'); throw new Error('Disconnected'); };
  await assert.rejects(batchOrders.submit('uncertain', 'basket', [buy]), /Disconnected/);
  assert.equal(calls.length, 3, 'network failure must never auto-retry');
} finally { globalThis.fetch = originalFetch; }

// Exercise the actual modal submit handler twice before its promise resolves,
// then again after uncertainty. Refs must block every duplicate dispatch.
if (!globalThis.crypto) globalThis.crypto = webcrypto;
let dispatches = 0;
let attempts = 0;
let rejectRequest;
const pending = new Promise((_, reject) => { rejectRequest = reject; });
const { BatchOrderModal } = compile('./src/components/BatchOrderModal.tsx', name => {
  if (name === 'react') return {
    useState: initial => [typeof initial === 'function' ? initial() : initial, () => {}],
    useRef: current => ({ current }),
    useEffect() {},
  };
  if (name === '@tanstack/react-query') return { useQueryClient: () => ({ invalidateQueries: async () => {} }) };
  if (name === '../services/batchOrders') return { ...service, batchOrders: { submit: () => { dispatches++; return pending; } } };
  return require(name);
});
const modal = BatchOrderModal({ mode: 'basket', legs: [buy], onClose() {}, onAttempt() { attempts++; } });
const submit = modal.props.children.props.onSubmit;
const first = submit({ preventDefault() {} });
await submit({ preventDefault() {} });
assert.equal(dispatches, 1);
assert.equal(attempts, 1);
rejectRequest(new Error('Broker response lost'));
await first;
await submit({ preventDefault() {} });
assert.equal(dispatches, 1, 'uncertain submission must remain locked against retry');
assert.equal(attempts, 1);

// Run the actual progress effect with fake timers: tolerate an initial missing
// request, show later fills, and ignore an in-flight GET after cleanup.
const effects = [];
const stateUpdates = [];
let stateIndex = 0;
let refIndex = 0;
let statusReads = 0;
let pollingSignal;
let finishLateRead;
const progress = { ...result, state: 'WAITING_BUY_FILLS', legs: [{ ...buy, status: 'FILLED', filled_quantity: 130 }] };
const pollingModal = compile('./src/components/BatchOrderModal.tsx', name => {
  if (name === 'react') return {
    useState(initial) {
      const index = stateIndex++;
      const value = index === 3 ? true : typeof initial === 'function' ? initial() : initial;
      return [value, next => stateUpdates.push({ index, next })];
    },
    useRef: current => ({ current: refIndex++ === 3 ? true : current }),
    useEffect: effect => effects.push(effect),
  };
  if (name === '@tanstack/react-query') return { useQueryClient: () => ({ invalidateQueries: async () => {} }) };
  if (name === '../services/batchOrders') return { ...service, batchOrders: {
    status: async (_id, signal) => {
      pollingSignal = signal;
      statusReads++;
      if (statusReads === 1) throw new Error('HTTP 404');
      if (statusReads === 2) return progress;
      return new Promise(resolve => { finishLateRead = resolve; });
    },
    submit: () => { throw new Error('Polling must never submit orders'); },
  } };
  return require(name);
}).BatchOrderModal;
pollingModal({ mode: 'basket', legs: [buy], onClose() {} });
const timers = [];
const clearedTimers = [];
const nativeSetTimeout = globalThis.setTimeout;
const nativeClearTimeout = globalThis.clearTimeout;
try {
  globalThis.setTimeout = (callback, milliseconds) => {
    assert.equal(milliseconds, 1000);
    timers.push(callback);
    return timers.length;
  };
  globalThis.clearTimeout = id => clearedTimers.push(id);
  const cleanup = effects[0]();
  await timers[0]();
  assert.deepEqual(stateUpdates, [], 'early404 must not create a misleading error or retry submission');
  await timers[1]();
  assert.equal(stateUpdates.length, 1);
  assert.equal(stateUpdates[0].next, progress);
  const lateRead = timers[2]();
  cleanup();
  assert.equal(pollingSignal.aborted, true);
  finishLateRead(progress);
  await lateRead;
  assert.equal(stateUpdates.length, 1, 'unmounted/finalized poll must not overwrite the final response');
  assert.equal(timers.length, 3, 'cleanup stops further progress reads');
  assert.equal(clearedTimers.length, 1);
} finally {
  globalThis.setTimeout = nativeSetTimeout;
  globalThis.clearTimeout = nativeClearTimeout;
}
console.log('Batch checks passed: BUY-first ordering, unchanged exit order, signed exits, whole lots, request shape, no retries, duplicate locks, progress polling and cleanup.');
