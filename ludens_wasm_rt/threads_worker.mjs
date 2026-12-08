// One Worker of host.mjs's pool for a --threads module: one more instance on the shared memory, with its own stack,
// that stays inside rt_worker_run until rt_pool_stop. Runs under node (worker_threads) and in a browser (module
// Worker). host_write lines go back to the main thread; any library import throws: a library's JS (WebGPU, audio)
// lives on the main thread, so a task run on the pool must not reach it.
const isNode = typeof process !== "undefined" && process.versions?.node;
const decoder = new TextDecoder();

function run(init, post) {
  const { module, memory, sp } = init;
  const env = {};
  for (const imp of WebAssembly.Module.imports(module)) {
    if (imp.kind === "memory") { env[imp.name] = memory; continue; }
    if (imp.kind !== "function") continue;
    if (imp.name === "host_write") {
      // the shared buffer cannot be decoded directly (TextDecoder refuses a SharedArrayBuffer view): copy first
      env.host_write = (fd, p, n) => post({ type: "write", fd: Number(fd),
        text: decoder.decode(new Uint8Array(memory.buffer, Number(p), Number(n)).slice()) });
    } else if (imp.name === "host_now_ns") {
      env.host_now_ns = () => BigInt(Math.round((performance.timeOrigin + performance.now()) * 1e6));
    } else {
      env[imp.name] = () => { throw new Error(`${imp.module}.${imp.name} called on a pool Worker`); };
    }
  }
  const x = new WebAssembly.Instance(module, { env }).exports;
  x.__stack_pointer.value = sp;
  post({ type: "ready" });
  x.rt_worker_run();
  post({ type: "done" });
}

if (isNode) {
  const { parentPort, workerData } = await import("node:worker_threads");
  run(workerData, (m) => parentPort.postMessage(m));
} else {
  self.addEventListener("message", (e) => run(e.data, (m) => self.postMessage(m)), { once: true });
}
