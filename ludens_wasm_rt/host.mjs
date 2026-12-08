// Shared JS runtime for ludens-wasm-rt modules (wasm64: memory64 + table64).
//
//   import { instantiate } from "./host.mjs";
//   import * as miniaudio from "./miniaudio_host.mjs";
//   const rt = await instantiate(fetch("app.wasm"), { libs: [miniaudio], host: {} });
//   rt.exports.web_create(48000);
//
// Conventions
//  - Pointers and sizes cross the boundary as BigInt (wasm64). rt.num(p) turns one into a
//    Number for typed-array views (safe below 2^53); rt.big(n) goes the other way.
//  - Memory can grow on any call into wasm, so never keep a view across a call: ask rt.bytes /
//    rt.f32 / rt.str again. rt.memory.buffer is always the current buffer.
//  - Libraries contribute imports as `createImports(rt)`, returning { namespace: { name: fn } }.
//    instantiate() merges them into one importObject and throws on a duplicate name.
//  - Re-entry rule: a host import must not call back into the module (the module may be
//    mid-allocation), and an asynchronous result (Promise callback) must not call into it either.
//    Async results go through rt.defer(fn) and are applied by rt.drain(), which a library's host
//    import calls synchronously when Mojo next enters it. rt.call() / rt.call_fn() enforce the
//    rule in debug mode (the default); rt.exports does not. Promise callbacks the runtime cannot
//    see are not caught: wrap them with rt.when(promise, fn) to have them checked.
//  - A --threads build imports a shared env.memory: instantiate() creates it (memory64, shared) and, with
//    `threads: N`, starts N Workers (threads_worker.mjs), each one more instance on that memory inside rt_worker_run,
//    so the module's rt_parallel_for runs items on N + 1 threads. rt.stopWorkers() ends them. Where a shared memory
//    cannot be made (no SharedArrayBuffer, or a page without cross-origin isolation) and `serial` names a default
//    build, that one is loaded instead and rt.threads is 0: rt_parallel_for then runs its items in order.

const decoder = new TextDecoder();
const encoder = new TextEncoder();

const nowNs = () => BigInt(Math.round(performance.now() * 1e6));

function defaultWrite(fd, text) {
  if (typeof process !== "undefined" && process.stdout) (fd === 2 ? process.stderr : process.stdout).write(text);
  else console[fd === 2 ? "error" : "log"](text);
}

/** Merge importObject fragments; the same namespace.name from two sources is an error. */
export function mergeImports(...fragments) {
  const merged = {};
  for (const fragment of fragments) {
    for (const [ns, table] of Object.entries(fragment ?? {})) {
      const into = (merged[ns] ??= {});
      for (const [name, fn] of Object.entries(table)) {
        if (name in into) throw new Error(`import ${ns}.${name} provided twice`);
        into[name] = fn;
      }
    }
  }
  return merged;
}

async function compileModule(src) {
  if (src instanceof Promise) src = await src;
  if (src instanceof WebAssembly.Module) return src;
  if (typeof Response !== "undefined" && src instanceof Response) {
    if (WebAssembly.compileStreaming && src.headers.get("content-type") === "application/wasm") {
      return WebAssembly.compileStreaming(src);
    }
    src = await src.arrayBuffer();
  }
  return WebAssembly.compile(src);
}

/** The memory import of a module, or null: { module, name } plus `initial` pages read from its binary. */
export function memoryImport(module, bytes = null) {
  const imp = WebAssembly.Module.imports(module).find((i) => i.kind === "memory");
  if (!imp) return null;
  return { module: imp.module, name: imp.name, initial: bytes ? importedMemoryMinimum(bytes) : null };
}

// Minimum pages of the first imported memory, from the import section (id 2) of the binary.
function importedMemoryMinimum(bytes) {
  const b = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
  let p = 8;
  const u = () => { let r = 0n, s = 0n; for (;;) { const x = b[p++]; r |= BigInt(x & 0x7f) << s; s += 7n; if (x < 0x80) return r; } };
  const name = () => { const n = Number(u()); p += n; };
  while (p < b.length) {
    const id = b[p++], size = Number(u()), end = p + size;
    if (id === 2) {
      for (let n = Number(u()); n > 0; n--) {
        name(); name();
        const kind = b[p++];
        if (kind === 2) { u(); return u(); }      // limits flags, then the minimum
        if (kind === 0) u();
        else if (kind === 1) { p++; const f = Number(u()); u(); if (f & 1) u(); }
        else if (kind === 3) p += 2;
        else { p++; u(); }
      }
    }
    p = end;
  }
  return null;
}

/** A shared memory64 of `initial` pages (maximum 65536), or null where shared memory is not available. */
export function sharedMemory64(initial = 64n) {
  if (typeof SharedArrayBuffer === "undefined") return null;
  if (typeof crossOriginIsolated !== "undefined" && !crossOriginIsolated) return null;
  for (const key of ["address", "index"]) {  // the 64-bit key is `address` now; node 24 also took `index`
    try { return new WebAssembly.Memory({ initial: BigInt(initial), maximum: 65536n, shared: true, [key]: "i64" }); } catch {}
  }
  return null;
}

/**
 * @param src   bytes (ArrayBuffer / Uint8Array), a Response, or a Promise of either
 * @param opts  { libs: [module | createImports fn], host: { write(fd, text), now() -> BigInt ns },
 *              debug: true, threads: 0 (Workers for a --threads build), stackBytes: 1 MiB (each Worker's stack),
 *              serial: bytes / Response / Promise of a default build to load where shared memory is unavailable,
 *              workerUrl: URL of threads_worker.mjs (default: next to this file) }
 */
export async function instantiate(src, { libs = [], host = {}, debug = true, threads = 0, stackBytes = 1n << 20n,
                                         serial = null, workerUrl = null } = {}) {
  const write = host.write ?? defaultWrite;
  const now = host.now ?? nowNs;
  let inHost = 0;
  let draining = 0;    // >0 while rt.drain() runs: the one place a callback may call into wasm
  let inAsync = null;  // label of the Promise continuation currently running (rt.when)
  const deferred = [];
  const rt = {
    instance: null,
    exports: null,
    module: null,
    sharedMemory: null,
    threads: 0,
    get memory() { return this.sharedMemory ?? this.exports.memory; },
    big: (n) => BigInt(n),
    num: (p) => Number(p),
    bytes(ptr, len) { return new Uint8Array(this.memory.buffer, Number(ptr), Number(len)); },
    f32(ptr, count) { return new Float32Array(this.memory.buffer, Number(ptr), Number(count)); },
    str(ptr, len) {
      const view = this.bytes(ptr, len);
      // TextDecoder refuses a view of a SharedArrayBuffer (a --threads build's memory): decode a copy
      return decoder.decode(this.sharedMemory ? view.slice() : view);
    },
    /** Copy bytes into wasm memory at ptr. */
    put(ptr, data) { this.bytes(ptr, data.length).set(data); },
    encode: (text) => encoder.encode(text),
    /** The current ArrayBuffer of linear memory. Never keep it across a call into wasm. */
    mem() { return this.memory.buffer; },
    /** Copy a JS string into wasm memory (via the module's mw_alloc). Returns [ptr, len] as BigInt;
     *  release with rt.free(ptr). */
    str_in(text) {
      const data = encoder.encode(text);
      const ptr = this.exports.mw_alloc(BigInt(data.length + 1), 1n);
      this.put(ptr, data);
      this.bytes(ptr + BigInt(data.length), 1).fill(0);  // NUL after the text, for C callers
      return [ptr, BigInt(data.length)];
    },
    /** Read a UTF-8 string out of wasm memory. */
    str_out(ptr, len) { return this.str(ptr, len); },
    /** size bytes of wasm memory (the module's mw_alloc); release with rt.free. */
    alloc(size, align = 16) { return this.exports.mw_alloc(BigInt(size), BigInt(align)); },
    free(ptr) { this.exports.mw_free(ptr); },
    /** Throws, naming the entry point, when calling into wasm would violate the re-entry rule. */
    _entry(what) {
      if (inHost && !draining) throw new Error(`re-entry: ${what} called from inside a host import`);
      if (debug && inAsync) {
        throw new Error(`re-entry: ${what} called from the Promise callback '${inAsync}'; ` +
                        `queue it with rt.defer() and apply it with rt.drain()`);
      }
    },
    /** The function behind a table index (table64 wants a BigInt index, table32 a Number). */
    fn(index) {
      const table = this.exports.__indirect_function_table;
      try { return table.get(BigInt(index)); } catch (e) { if (!(e instanceof TypeError)) throw e; }
      return table.get(Number(index));
    },
    /** Call a wasm callback through the indirect table (Mojo / C function pointers: a c_fn_ptr is a
     *  table index under wasm64). Legal only inside rt.drain(); use rt.fn(index)(...) for a raw call
     *  in tests. Arguments and results follow wasm types: i64 / pointers are BigInt. */
    call_fn(index, ...args) {
      // A callback is invoked while Mojo is inside a host import that drains deferred results;
      // from a microtask or top-level JS it would re-enter wasm uninvited.
      if (!draining) {
        throw new Error(`re-entry: call_fn(${index}) outside rt.drain(); table callbacks run only while ` +
                        `Mojo is inside a host import (queue with rt.defer(), apply with rt.drain())`);
      }
      this._entry(`call_fn(${index})`);
      return this.fn(index)(...args);
    },
    /** Call an export; refuses while a host import or a tracked Promise callback is running. */
    call(name, ...args) {
      this._entry(name);
      return this.exports[name](...args);
    },
    /** Queue work that must not touch wasm now (typically an async result to be written into memory). */
    defer(fn) { deferred.push(fn); },
    /** Run queued work in order. A host import calls this when Mojo enters it, the one point where an
     *  async result may be applied synchronously; deferred work may call rt.call / rt.call_fn (a C
     *  callback through the table) here and only here. Returns how many ran. */
    drain() {
      let ran = 0;
      draining++;
      try { while (deferred.length) { deferred.shift()(); ran++; } } finally { draining--; }
      return ran;
    },
    /** promise.then(fn) with fn tracked: calling into wasm from inside it throws (debug mode). */
    when(promise, fn, label = fn.name || "anonymous") {
      return promise.then((value) => {
        const before = inAsync;
        inAsync = label;
        try { return fn(value); } finally { inAsync = before; }
      });
    },
  };
  rt.callIndirect = rt.call_fn;  // earlier name

  const guard = (fn) => (...args) => {
    inHost++;
    try { return fn(...args); } finally { inHost--; }
  };
  const base = {
    env: {
      host_write: (fd, ptr, len) => write(Number(fd), rt.str(ptr, len)),
      host_now_ns: () => BigInt.asUintN(64, BigInt(now())),
      // --math host (experimental): the host's libm instead of the vendored musl one.
      host_sinf: (x) => Math.fround(Math.sin(x)),
      host_cosf: (x) => Math.fround(Math.cos(x)),
    },
  };
  const fragments = [base];
  for (const lib of libs) {
    const create = typeof lib === "function" ? lib : lib.createImports;
    if (typeof create !== "function") throw new Error("lib must be a createImports function or export one");
    fragments.push(create(rt));
  }
  const importObject = mergeImports(...fragments);
  for (const table of Object.values(importObject)) {
    for (const [name, fn] of Object.entries(table)) table[name] = guard(fn);
  }

  if (src instanceof Promise) src = await src;
  if (typeof Response !== "undefined" && src instanceof Response) src = await src.arrayBuffer();
  let module = await compileModule(src);
  const mem = memoryImport(module, src instanceof WebAssembly.Module ? null : src);
  if (mem) {
    const memory = sharedMemory64(mem.initial ?? 64n);
    if (memory) {
      rt.sharedMemory = memory;
      (importObject[mem.module] ??= {})[mem.name] = memory;
    } else if (serial) {
      module = await compileModule(serial);
      if (memoryImport(module)) throw new Error("the `serial` module also imports its memory: give a default build");
    } else {
      throw new Error("this module imports a shared memory (a --threads build) and shared memory is not available " +
                      "here (SharedArrayBuffer, cross-origin isolation); pass `serial` with a default build");
    }
  }
  rt.module = module;
  rt.instance = await WebAssembly.instantiate(module, importObject);
  rt.exports = rt.instance.exports;
  rt.stopWorkers = async () => {};
  if (threads > 0 && rt.sharedMemory) await startWorkers(rt, threads, BigInt(stackBytes), workerUrl, write, now);
  return rt;
}

// Start n Workers on rt's shared memory, each inside rt_worker_run, and wait until the pool counts all of them.
async function startWorkers(rt, n, stack, workerUrl, write, now) {
  const url = workerUrl ?? new URL("./threads_worker.mjs", import.meta.url);
  const isNode = typeof process !== "undefined" && process.versions?.node;
  const NodeWorker = isNode ? (await import("node:worker_threads")).Worker : null;
  rt.exports.rt_pool_start(n);
  const workers = [];
  const ready = [];
  const done = [];
  for (let w = 0; w < n; w++) {
    const sp = rt.exports.mw_alloc(stack, 16n) + stack;  // a stack grows down: the top of its region
    const init = { module: rt.module, memory: rt.sharedMemory, sp, id: w };
    const worker = isNode ? new NodeWorker(url, { workerData: init }) : new Worker(url, { type: "module" });
    if (!isNode) worker.postMessage(init);
    const on = (fn) => isNode ? worker.on("message", fn) : worker.addEventListener("message", (e) => fn(e.data));
    ready.push(new Promise((resolve, reject) => {
      on((m) => { if (m.type === "ready") resolve(); if (m.type === "write") write(m.fd, m.text); });
      isNode ? worker.once("error", reject) : worker.addEventListener("error", reject);
    }));
    done.push(new Promise((resolve) => on((m) => { if (m.type === "done") resolve(); })));
    workers.push(worker);
  }
  await Promise.all(ready);
  const t0 = Date.now();
  while (rt.exports.rt_pool_ready() !== n) {  // a Worker posts "ready" just before it calls rt_worker_run
    if (Date.now() - t0 > 10000) throw new Error(`worker pool: ${rt.exports.rt_pool_ready()} of ${n} Workers joined`);
    await new Promise((r) => setTimeout(r, 1));
  }
  rt.threads = n;
  rt.stopWorkers = async () => {
    rt.exports.rt_pool_stop();
    await Promise.all(done);
    for (const worker of workers) await worker.terminate();
    rt.threads = 0;
  };
}
