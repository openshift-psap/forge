import http from 'k6/http';
import { SharedArray } from 'k6/data';
import { Counter, Trend } from 'k6/metrics';
import { b64decode } from 'k6/encoding';
import { randomBytes } from 'k6/crypto';
import exec from 'k6/execution';
import { batchProcessor, waitUntil } from './batch.js';
import { buildExport, buildSpan } from './otlp.js';

// Access one span at a time. Copying entire sessions per VU costs megabytes per agent.
const spans = new SharedArray('spans', () => JSON.parse(open('/replay/sessions.json')).flat());
const lengths = JSON.parse(__ENV.SESSION_LENGTHS);
const tokenPath = __ENV.MLFLOW_AUTH_TOKEN_PATH;
const headers = {};
if (tokenPath) headers.Authorization = 'Bearer ' + open(tokenPath).trim();
if (__ENV.MLFLOW_WORKSPACE_HEADER) {
  headers['x-mlflow-workspace'] = __ENV.MLFLOW_WORKSPACE_HEADER;
}
const batches = new Counter('batches');
const sent = new Counter('spans_sent');
const errors = new Counter('span_errors');
const dropped = new Counter('spans_dropped');
const batchSize = new Trend('spans_per_batch');
const latency = new Trend('batch_latency_ms', true);
// Maxima mark the last scheduled agent start and the end of agent traffic.
const agentStart = new Trend('agent_start_unix_ms');
const agentFinish = new Trend('agent_finish_unix_ms');
const lag = new Trend('replay_lag_ms', true);

export const options = {
  scenarios: { agents: { executor: 'per-vu-iterations', vus: Number(__ENV.AGENTS),
    iterations: 1, maxDuration: '20m', gracefulStop: '30s' } },
  discardResponseBodies: true,
  summaryTrendStats: ['avg', 'max', 'p(95)', 'p(99)'],
};

export function setup() {
  const response = http.post(__ENV.MLFLOW_URL + '/api/2.0/mlflow/experiments/create',
    JSON.stringify({ name: 'replay-' + Date.now() }), {
      headers: { ...headers, 'Content-Type': 'application/json' },
      responseType: 'text', redirects: 0,
    });
  if (response.status !== 200 || !response.json('experiment_id')) {
    throw new Error('Experiment creation failed: HTTP ' + response.status);
  }
  return String(response.json('experiment_id'));
}

const decode = data => new Uint8Array(b64decode(data, 'std'));
const id = n => new Uint8Array(randomBytes(n));

export default async function (experiment) {
  const params = { headers: { ...headers, 'x-mlflow-experiment-id': experiment,
    'Content-Type': 'application/x-protobuf' }, redirects: 0, timeout: '30s' };
  const processor = batchProcessor(async batch => {
    const body = buildExport(batch);
    sent.add(batch.length);
    batches.add(1);
    batchSize.add(batch.length);
    const result = await http.asyncRequest('POST', __ENV.OTLP_URL, body.buffer, params);
    latency.add(result.timings.duration);
    errors.add(result.status === 200 ? 0 : batch.length);
  }, () => dropped.add(1));

  const agent = exec.vu.idInTest - 1;
  const session = agent % lengths.length;
  const offset = lengths.slice(0, session).reduce((a, b) => a + b, 0);
  const trace = id(16);
  const ids = Array.from({ length: lengths[session] }, () => id(8));
  const resources = new Map();
  // Spread session starts evenly over one minute, preserving each trace's timing.
  const rampOffset = Math.round(60000 * agent / Math.max(1, Number(__ENV.AGENTS) - 1));
  const begin = Date.now() + rampOffset;
  agentStart.add(begin);
  for (let i = 0; i < ids.length; i++) {
    const record = spans[offset + i];
    const due = begin + record.end;
    await waitUntil(due);
    lag.add(Math.max(0, Date.now() - due));
    if (!resources.has(record.resource)) resources.set(record.resource, decode(record.resource));
    const parent = record.parent === null ? null : ids[record.parent];
    const events = record.events.map(([time, data]) => [time, decode(data)]);
    const span = buildSpan(decode(record.span), trace, ids[i], parent,
      begin + record.start, due, events, begin);
    processor.enqueue({ resource: resources.get(record.resource), span });
  }
  await processor.drain();
  agentFinish.add(Date.now());
}

export function handleSummary(data) {
  return { stdout: 'K6_SUMMARY=' + JSON.stringify(data.metrics) + '\n' };
}
