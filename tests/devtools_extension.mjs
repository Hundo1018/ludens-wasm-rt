// Runs the symbol worker of Chrome's "C/C++ DevTools Support (DWARF)" extension (an unpacked copy, not committed
// here) on a wasm64 module in headless Chromium, the way the extension's DevTools page drives it, and records its
// answers: the source files, the mapped lines, source -> raw and raw -> source locations, function names, variables,
// and, while paused in the module, the values it evaluates. DevTools' own UI is not involved: this calls the same
// worker RPC (DevToolsPluginHost.bundle.js `WorkerPlugin`) that DevTools calls through the extension.
//   node tests/devtools_extension.mjs EXT_DIR module.wasm EXPORT ARGS_JSON CODE_OFFSETS_JSON SOURCE_LINE [SOURCE_SUFFIX]
// CODE_OFFSETS_JSON: offsets from the start of the code section body (DWARF addresses) to query raw -> source at.
// SOURCE_SUFFIX (default .mojo) picks the source file. SOURCE_LINE: a line of that source to map back to code offsets and to break at.
import { createServer } from "node:http";
import { readFileSync, existsSync } from "node:fs";
import { join, normalize } from "node:path";
import { createRequire } from "node:module";

const [extDir, wasmFile, exportName, argsJson, offsetsJson, lineArg, sourceSuffix = ".mojo"] = process.argv.slice(2);
let chromium;
try { ({ chromium } = createRequire(import.meta.url)("playwright")); } catch {
  console.log(JSON.stringify({ skip: "playwright not found" }));
  process.exit(2);
}
const types = { ".js": "text/javascript", ".wasm": "application/wasm", ".html": "text/html" };
const page = `<!doctype html><script type="module">
// The worker RPC of DevToolsPluginHost.bundle.js, without chrome.devtools: memory, locals and globals come from the
// paused frame through window.__frame (filled by the test over the DevTools protocol).
class Rpc {
  constructor(w, local) { this.w = w; this.local = local; this.n = 0; this.req = new Map(); w.onmessage = (e) => this.on(e); }
  send(method, ...params) {
    const requestId = this.n++;
    const p = new Promise((resolve, reject) => this.req.set(requestId, { resolve, reject }));
    this.w.postMessage({ requestId, request: { method, params } });
    return p;
  }
  async on(e) {
    const d = e.data;
    if ("request" in d) {
      try { this.w.postMessage({ requestId: d.requestId, response: await this.local[d.request.method](...d.request.params) }); }
      catch (err) { this.w.postMessage({ requestId: d.requestId, error: String(err) }); }
      return;
    }
    if ("sync_request" in d) {
      const { request, io_buffer } = d.sync_request;
      let signal = -1;
      try {
        const v = await this.local[request.method](...request.params);
        if (v instanceof ArrayBuffer) { new Uint8Array(io_buffer.data).set(new Uint8Array(v)); signal = v.byteLength || -1; }
        else {
          const view = new DataView(io_buffer.data);
          if (v.type === "i32") { view.setInt32(0, v.value, true); signal = 1; }
          else if (v.type === "i64") { view.setBigInt64(0, BigInt(v.value), true); signal = 2; }
          else if (v.type === "f32") { view.setFloat32(0, v.value, true); signal = 3; }
          else if (v.type === "f64") { view.setFloat64(0, v.value, true); signal = 4; }
        }
      } catch (err) { console.log("sync " + request.method + " failed: " + err); }
      const sem = new Int32Array(io_buffer.semaphore);
      Atomics.store(sem, 0, signal); Atomics.notify(sem, 0);
      return;
    }
    const cb = this.req.get(d.requestId);
    if (cb) { this.req.delete(d.requestId); "error" in d ? cb.reject(new Error(d.error)) : cb.resolve(d.response); }
  }
}
const calls = [];
const local = {
  getWasmLinearMemory: (offset, length) => { calls.push(["memory", String(offset), length]);
    const o = Number(offset); return window.__frame.memory.buffer.slice(o, o + length); },
  getWasmLocal: (i) => { calls.push(["local", i]); return window.__frame.locals[i]; },
  getWasmGlobal: (i) => { calls.push(["global", i]); return window.__frame.globals[i]; },
  getWasmOp: (i) => { calls.push(["op", i]); return window.__frame.stack[i]; },
};
const w = new Worker("/ext/DevToolsPluginWorkerMain.bundle.js", { type: "module" });
const rpc = new Rpc(w, local);
window.plugin = { rpc, calls };
await rpc.send("hello", [{ pathSubstitutions: [] }], false);
window.ready = true;
</script>`;
// the inspected page: a different site (127.0.0.1, the plugin page is on localhost), so its own renderer process,
// as with DevTools, where the extension runs in DevTools' process and the inspected page can sit paused
const runPage = `<!doctype html><script type="module">
const bytes = await (await fetch("/m.wasm")).arrayBuffer();
const env = { host_write: () => {}, host_now_ns: () => 0n };
const { instance } = await WebAssembly.instantiate(bytes, { env });
window.x = instance.exports;
window.ready = true;
</script>`;
const server = createServer((req, res) => {
  const url = req.url.split("?")[0];
  const h = { "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Embedder-Policy": "require-corp" };
  if (url === "/") { res.writeHead(200, { ...h, "Content-Type": "text/html" }); res.end(page); return; }
  if (url === "/run") { res.writeHead(200, { ...h, "Content-Type": "text/html" }); res.end(runPage); return; }
  if (url === "/m.wasm") { res.writeHead(200, { ...h, "Content-Type": "application/wasm" }); res.end(readFileSync(wasmFile)); return; }
  if (url.startsWith("/ext/")) {
    const f = normalize(join(extDir, url.slice(5)));
    if (f.startsWith(normalize(extDir)) && existsSync(f)) {
      res.writeHead(200, { ...h, "Content-Type": types[f.slice(f.lastIndexOf("."))] ?? "application/octet-stream" });
      res.end(readFileSync(f)); return;
    }
  }
  res.writeHead(404, h); res.end();
});
await new Promise((r) => server.listen(0, "127.0.0.1", r));
const base = `http://localhost:${server.address().port}`;
const runBase = `http://127.0.0.1:${server.address().port}`;
const browser = await chromium.launch();
const out = { chromium: browser.version(), console: [] };
const settle = (p) => p.then((v) => ({ ok: v }), (e) => ({ error: String(e.message ?? e) }));
try {
  const p = await browser.newPage();
  const q = await (await browser.newContext()).newPage();
  p.on("console", (m) => { out.console.push(m.text().slice(0, 300)); if (process.env.LOG) console.error("console:", m.text().slice(0, 300)); });
  p.on("pageerror", (e) => out.console.push("pageerror: " + String(e).slice(0, 300)));
  const cdp = await q.context().newCDPSession(q);
  let script = null;
  cdp.on("Debugger.scriptParsed", (e) => { if (e.scriptLanguage === "WebAssembly") script = e; });
  await cdp.send("Debugger.enable");
  await p.goto(`${base}/`);
  await p.waitForFunction(() => window.ready === true, null, { timeout: 60000 });
  await q.goto(`${runBase}/run`);
  await q.waitForFunction(() => window.ready === true, null, { timeout: 60000 });
  const call = (method, ...params) => p.evaluate(([m, ps]) => window.plugin.rpc.send(m, ...ps), [method, params]);
  const id = "m0";
  out.addRawModule = await settle(Promise.race([call("addRawModule", id, "", { url: `${base}/m.wasm` }),
    new Promise((_, rej) => setTimeout(() => rej(new Error("addRawModule: no answer in 60 s")), 60000))]));
  const sources = out.addRawModule.ok ?? [];
  const mojo = (Array.isArray(sources) ? sources : []).find((s) => s.endsWith(sourceSuffix)) ?? null;
  out.mojoSource = mojo;
  if (mojo) out.mappedLines = await settle(call("getMappedLines", id, mojo));
  out.rawToSource = [];
  for (const off of JSON.parse(offsetsJson)) {
    const raw = { rawModuleId: id, codeOffset: off, inlineFrameIndex: 0 };
    out.rawToSource.push({ offset: off, source: await settle(call("rawLocationToSourceLocation", raw)),
                           func: await settle(call("getFunctionInfo", raw)),
                           vars: await settle(call("listVariablesInScope", raw)) });
  }
  const line = Number(lineArg);
  if (mojo) {
    // the extension's line numbers count from 0, as DevTools' do
    out.sourceToRaw = await settle(call("sourceLocationToRawLocation",
      { rawModuleId: id, sourceFileURL: mojo, lineNumber: line - 1, columnNumber: -1 }));
  }
  // pause at the first raw location of SOURCE_LINE and ask the extension for its variables' values
  const ranges = out.sourceToRaw?.ok ?? [];
  if (script && ranges.length) {
    const codeStart = script.codeOffset;
    const bp = await cdp.send("Debugger.setBreakpoint", {
      location: { scriptId: script.scriptId, lineNumber: 0, columnNumber: codeStart + ranges[0].startOffset } });
    out.breakpoint = bp.actualLocation;
    const paused = new Promise((resolve) => cdp.once("Debugger.paused", resolve));
    const args = JSON.parse(argsJson).map((a) => (typeof a === "string" ? `${a}n` : String(a))).join(", ");
    const run = q.evaluate(`window.x.${exportName}(${args})`).catch((e) => "error: " + e.message);
    const ev = await Promise.race([paused, new Promise((_, rej) => setTimeout(() => rej(new Error("no pause in 30 s")), 30000))]);
    const top = ev.callFrames[0];
    const off = top.location.columnNumber - codeStart;
    out.paused = { name: top.functionName, codeOffset: off };
    // the frame's locals, globals and operand stack as DevTools gives them to the extension
    const frame = { locals: [], globals: [], stack: [] };
    // V8 hands wasm values over as objects of subtype "wasmvalue" ({type, value}); containers (the operand stack, the
    // module's globals) are objects whose own properties are those values
    const props = async (objectId) => (await cdp.send("Runtime.getProperties", { objectId, ownProperties: true })).result;
    const wasmValue = async (v) => {
      if (v?.subtype !== "wasmvalue") return v;
      const ps = await props(v.objectId);
      const val = ps.find((x) => x.name === "value")?.value;
      return { wasmType: v.description, ...val };
    };
    const scopeNames = [];
    for (const sc of top.scopeChain) {
      if (!sc.object.objectId) continue;
      const ps = await props(sc.object.objectId);
      scopeNames.push([sc.type, ps.map((x) => x.name).slice(0, 12)]);
      if (sc.type === "local") for (const pr of ps) frame.locals.push(await wasmValue(pr.value));
      if (sc.type === "wasm-expression-stack") for (const pr of ps) {
        if (pr.value?.className === "Stack") for (const e of await props(pr.value.objectId)) frame.stack.push(await wasmValue(e.value));
        else frame.stack.push(await wasmValue(pr.value));
      }
      if (sc.type === "module") for (const pr of ps) if (pr.name === "globals" && pr.value?.objectId)
        for (const g of await props(pr.value.objectId)) frame.globals.push(await wasmValue(g.value));
    }
    out.scopes = scopeNames;
    const conv = (v) => {
      if (!v || !v.wasmType) return null;
      const value = v.type === "bigint" ? (v.unserializableValue ?? v.description).replace(/n$/, "") : v.value;
      return { type: v.wasmType, value };
    };
    const frameJs = { locals: frame.locals.map(conv), globals: frame.globals.map(conv), stack: frame.stack.map(conv) };
    out.frame = frameJs;
    // linear memory as DevTools would read it: base64 of the paused instance's memory
    const mem = await cdp.send("Debugger.evaluateOnCallFrame", { callFrameId: top.callFrameId, returnByValue: true,
      expression: `(() => { const u = new Uint8Array(window.x.memory.buffer); let s = ""; for (let i = 0; i < u.length; i += 0x8000) s += String.fromCharCode(...u.subarray(i, i + 0x8000)); return btoa(s); })()` });
    out.memoryBytes = mem.result.value ? Buffer.from(mem.result.value, "base64").length : String(JSON.stringify(mem.exceptionDetails ?? mem.result).slice(0, 300));
    const raw = { rawModuleId: id, codeOffset: off, inlineFrameIndex: 0 };
    out.pausedSource = await settle(call("rawLocationToSourceLocation", raw));
    out.pausedVars = await settle(call("listVariablesInScope", raw));
    // evaluate runs while the page's main thread is free: the RPC answers memory and local reads from window.__frame
    // (the instance stays paused on the debugger, so the page evaluates through the protocol, not p.evaluate)
    await p.evaluate(([f, m]) => { const b = atob(m); const u = new Uint8Array(b.length); for (let i = 0; i < b.length; i++) u[i] = b.charCodeAt(i);
      window.__frame = { ...f, memory: u }; }, [frameJs, mem.result.value ?? ""]);
    out.values = [];
    for (const v of (out.pausedVars.ok ?? []).slice(0, 8)) {
      const r = await settle(Promise.race([call("evaluate", v.name, raw, 0),
        new Promise((_, rej) => setTimeout(() => rej(new Error("evaluate: no answer in 20 s")), 20000))]));
      out.values.push({ name: v.name, result: r });
    }
    await cdp.send("Debugger.removeBreakpoint", { breakpointId: bp.breakpointId });
    await cdp.send("Debugger.resume");
    out.result = String(await run);
    out.hostCalls = await p.evaluate(() => window.plugin.calls.slice(0, 40));
  }
} finally {
  await browser.close();
  server.close();
}
console.log(JSON.stringify(out));
