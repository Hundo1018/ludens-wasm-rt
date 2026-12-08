// test_threads.py's runner for rt_parallel_for through host.mjs's worker pool.
//   node tests/pool_run.mjs threads.wasm serial.wasm N_ITEMS BLOCK WORKERS,... REPS
// For each worker count: instantiate the --threads module with that many Workers, fill N_ITEMS values with
// threads_parallel_fill (items of BLOCK values), compare the bit patterns with threads_fill on the main instance alone,
// time REPS calls (median ms), and read rt_pool_jobs. Then the same call on the default build (no shared memory:
// rt_parallel_for is a loop). Prints one JSON line.
import { readFileSync } from "node:fs";

const [file, serialFile, nArg, blockArg, workersArg, repsArg] = process.argv.slice(2);
const host = await import(new URL("../ludens_wasm_rt/host.mjs", import.meta.url));
const n = Number(nArg ?? 3000), block = Number(blockArg ?? 16), reps = Number(repsArg ?? 5);
const counts = (workersArg ?? "0,1,2").split(",").map(Number);
const median = (xs) => { const s = [...xs].sort((a, b) => a - b); return s[Math.floor(s.length / 2)]; };

async function run(src, workers) {
  const rt = await host.instantiate(src, { threads: workers });
  const x = rt.exports;
  const ref = x.mw_alloc(BigInt(n * 8), 8n), out = x.mw_alloc(BigInt(n * 8), 8n);
  x.threads_fill(ref, 0n, BigInt(n));
  const live = x.rt_live_bytes();
  const times = [];
  const locks0 = x.rt_lock_count();
  for (let r = 0; r < reps; r++) {
    new Uint8Array(rt.memory.buffer, Number(out), n * 8).fill(0);
    const t = performance.now();
    x.threads_parallel_fill(out, BigInt(n), BigInt(block));
    times.push(performance.now() - t);
  }
  const a = new BigUint64Array(rt.memory.buffer, Number(ref), n), b = new BigUint64Array(rt.memory.buffer, Number(out), n);
  let differing = 0; for (let i = 0; i < n; i++) differing += a[i] !== b[i];
  // per-job cost: JOBS calls with 64 trivial items each (out[i] += i), every item must have run exactly JOBS times
  const JOBS = 2000, ITEMS = 64;
  const locks = Number(x.rt_lock_count() - locks0);  // allocator lock taken during the timed fills
  const liveDrift = Number(x.rt_live_bytes() - live);  // after the filled runs, before this test's own buffer
  const small = x.mw_alloc(BigInt(ITEMS * 8), 8n);
  new Uint8Array(rt.memory.buffer, Number(small), ITEMS * 8).fill(0);
  const t = performance.now();
  x.threads_small_jobs(small, BigInt(JOBS), BigInt(ITEMS));
  const jobUs = (performance.now() - t) * 1000 / JOBS;
  const sv = new BigInt64Array(rt.memory.buffer, Number(small), ITEMS);
  let wrong = 0; for (let i = 0; i < ITEMS; i++) wrong += sv[i] !== BigInt(i * JOBS);
  const res = { workers: rt.threads, ms: median(times), differing, jobs: Number(x.rt_pool_jobs()),
                live_drift: liveDrift, locks, job_us: jobUs, small_wrong: wrong };
  await rt.stopWorkers();
  res.ready_after_stop = x.rt_pool_ready();
  return res;
}

const out = { n, block, reps, threads: [], serial: null };
const bytes = readFileSync(file);
for (const w of counts) out.threads.push(await run(bytes, w));
out.serial = await run(readFileSync(serialFile), 2);  // asks for Workers; a default build has no shared memory

// No SharedArrayBuffer (a page without cross-origin isolation): the threads build cannot be instantiated, `serial`
// is loaded instead, and without `serial` the error says what to pass.
const saved = globalThis.SharedArrayBuffer;
delete globalThis.SharedArrayBuffer;
try {
  const rt = await host.instantiate(bytes, { threads: 2, serial: readFileSync(serialFile) });
  const x = rt.exports, ref = x.mw_alloc(BigInt(n * 8), 8n), o = x.mw_alloc(BigInt(n * 8), 8n);
  x.threads_fill(ref, 0n, BigInt(n));
  x.threads_parallel_fill(o, BigInt(n), BigInt(block));
  const a = new BigUint64Array(rt.memory.buffer, Number(ref), n), b = new BigUint64Array(rt.memory.buffer, Number(o), n);
  let differing = 0; for (let i = 0; i < n; i++) differing += a[i] !== b[i];
  out.no_sab = { workers: rt.threads, shared: rt.sharedMemory !== null, differing };
  try { await host.instantiate(bytes, { threads: 2 }); out.no_sab.error = null; }
  catch (e) { out.no_sab.error = String(e.message).slice(0, 80); }
} finally {
  globalThis.SharedArrayBuffer = saved;
}
console.log(JSON.stringify(out));
