// Each instance belongs to one agent. Timers and HTTP promises share the VU event loop.
export function batchProcessor(exportBatch, onDrop, {
  delay = 5000, batchSize = 512, capacity = 2048,
} = {}) {
  if (![delay, batchSize, capacity].every(n => Number.isInteger(n) && n > 0) || batchSize > capacity) {
    throw new Error('Invalid span processor delay, batch size or queue capacity');
  }
  const queue = [];
  let timer = null;
  let active = null;
  let draining = false;
  let error = null;

  function pump() {
    if (active || error || !queue.length) return;
    const wait = queue[0].deadline - Date.now();
    if (!draining && queue.length < batchSize && wait > 0) {
      if (timer === null) timer = setTimeout(() => {
        timer = null;
        pump();
      }, wait);
      return;
    }
    if (timer !== null) clearTimeout(timer);
    timer = null;
    const batch = queue.splice(0, batchSize).map(entry => entry.span);
    active = exportBatch(batch).then(() => {
      active = null;
      pump();
    }, reason => {
      active = null;
      error = reason;
    });
  }

  return {
    enqueue(span) {
      if (error) throw error;
      if (queue.length >= capacity) {
        onDrop(span);
        return;
      }
      queue.push({ span, deadline: Date.now() + delay });
      pump();
    },
    async drain() {
      draining = true;
      pump();
      while (active) await active;
      if (error) throw error;
    },
  };
}

export async function waitUntil(due) {
  const ms = due - Date.now();
  if (ms > 0) await new Promise(resolve => setTimeout(resolve, ms));
}
