// Minimal OTLP/HTTP protobuf assembly. No k6 imports, so it can be unit-tested outside k6.
// The static part of each span (name, kind, attributes, status) is pre-serialized by
// dataset.py; here we only add ids and timestamps and wrap the message.

function varint(n) {                       // unsigned, n < 2^53
  const out = [];
  while (n >= 128) { out.push((n % 128) | 128); n = Math.floor(n / 128); }
  out.push(n);
  return out;
}

function lenField(fieldNo, bytes) {        // wire type 2: tag, length, payload
  const head = varint(fieldNo * 8 + 2).concat(varint(bytes.length));
  const out = new Uint8Array(head.length + bytes.length);
  out.set(head, 0);
  out.set(bytes, head.length);
  return out;
}

function fixed64Nanos(fieldNo, ms) {       // wire type 1: epoch milliseconds -> 64-bit nanoseconds, little endian
  const sec = Math.floor(ms / 1000);
  const rem = Math.round((ms - sec * 1000) * 1e6);
  // sec * 1e9 + rem without BigInt: split sec into 16-bit halves so every product stays below 2^53
  const A = Math.floor(sec / 65536) * 1e9;
  const B = (sec % 65536) * 1e9 + rem;
  const loSum = (A % 65536) * 65536 + (B % 4294967296);
  const lo = loSum % 4294967296;
  const hi = Math.floor(A / 65536) + Math.floor(B / 4294967296) + Math.floor(loSum / 4294967296);
  const out = new Uint8Array(9);
  out[0] = fieldNo * 8 + 1;
  for (let i = 0; i < 4; i++) {
    out[1 + i] = Math.floor(lo / Math.pow(256, i)) % 256;
    out[5 + i] = Math.floor(hi / Math.pow(256, i)) % 256;
  }
  return out;
}

function concat(parts) {
  let n = 0;
  for (const p of parts) n += p.length;
  const out = new Uint8Array(n);
  let o = 0;
  for (const p of parts) { out.set(p, o); o += p.length; }
  return out;
}

// Encode a finished span without modifying its recorded timestamps.
//   spanStatic: Uint8Array from the data file (already protobuf-encoded)
//   traceId (16 bytes), spanId (8 bytes), parentId (8 bytes or null): Uint8Array
//   startMs, endMs: epoch milliseconds
export function buildSpan(spanStatic, traceId, spanId, parentId, startMs, endMs, events, begin) {
  const parts = [lenField(1, traceId), lenField(2, spanId)];           // Span.trace_id, Span.span_id
  if (parentId) parts.push(lenField(4, parentId));                     // Span.parent_span_id
  parts.push(fixed64Nanos(7, startMs), fixed64Nanos(8, endMs));        // start/end_time_unix_nano
  for (const [offset, payload] of events) {
    parts.push(lenField(11, concat([fixed64Nanos(1, begin + offset), payload])));
  }
  parts.push(spanStatic);                                              // name, kind, attributes, status
  return lenField(2, concat(parts)); // ScopeSpans.spans
}

export function buildExport(batch) {
  // Session resources can differ even when they share an agent queue.
  const resources = new Map();
  for (const { resource, span } of batch) {
    if (!resources.has(resource)) resources.set(resource, []);
    resources.get(resource).push(span);
  }
  const parts = [];
  for (const [resource, spans] of resources) {
    const scope = lenField(2, concat(spans));
    parts.push(lenField(1, concat([lenField(1, resource), scope])));
  }
  return concat(parts);
}
