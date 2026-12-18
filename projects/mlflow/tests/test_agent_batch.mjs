// Run with node --test tests/test_agent_batch.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { batchProcessor } from '../toolbox/run_k6_workload/scripts/batch.js';

test('each agent flushes independently five seconds after its first finished span', async t => {
  t.mock.timers.enable({ apis: ['Date', 'setTimeout'] });
  const sent = [];
  const agent = () => batchProcessor(async batch => sent.push(batch), assert.fail);
  const a = agent();
  const b = agent();
  a.enqueue(1);
  t.mock.timers.tick(1000);
  a.enqueue(2);
  b.enqueue(3);
  t.mock.timers.tick(3999);
  assert.deepEqual(sent, []);
  t.mock.timers.tick(1);
  assert.deepEqual(sent, [[1, 2]]);
  await a.drain();
  await b.drain();
  t.mock.timers.tick(5000);
  assert.deepEqual(sent, [[1, 2], [3]]);
});

test('size trigger, overflow and ordered drain with a slow exporter', async () => {
  const batches = [];
  const drops = [];
  let release;
  const blocked = new Promise(resolve => { release = resolve; });
  const processor = batchProcessor(async batch => {
    batches.push(batch);
    await blocked;
  }, span => drops.push(span), { batchSize: 2, capacity: 3 });
  for (let i = 0; i < 6; i++) processor.enqueue(i);
  assert.deepEqual(batches, [[0, 1]]);
  assert.deepEqual(drops, [5]);
  const done = processor.drain();
  release();
  await done;
  assert.deepEqual(batches, [[0, 1], [2, 3], [4]]);
});

test('invalid sizing and exporter exceptions are visible', async () => {
  assert.throws(() => batchProcessor(assert.fail, assert.fail, { capacity: 1 }));
  const processor = batchProcessor(async () => { throw new Error('failed export'); }, assert.fail);
  processor.enqueue(1);
  await assert.rejects(processor.drain(), /failed export/);
});
