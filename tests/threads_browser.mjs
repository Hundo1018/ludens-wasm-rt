// rt_parallel_for in a browser: host.mjs and threads_worker.mjs as module Workers on a cross-origin-isolated page.
//   node tests/threads_browser.mjs threads.wasm N_ITEMS WORKERS
// Serves this repo's ludens_wasm_rt/ and the module from a local server with COOP / COEP, opens the page in headless
// Chromium (Playwright), fills N_ITEMS values with threads_parallel_fill on WORKERS Workers and with threads_fill on
// the page's own instance, and prints one JSON line. A second page without the headers checks the fallback: no
// shared memory, the `serial` module (the same file name with .serial.wasm) is loaded. Exit 2 if Playwright is missing.
import { createServer } from "node:http";
import { readFileSync, existsSync } from "node:fs";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import path from "node:path";

const [wasmFile, nArg, wArg] = process.argv.slice(2);
const n = Number(nArg ?? 3000), workers = Number(wArg ?? 2);
let chromium;
try { ({ chromium } = createRequire(import.meta.url)("playwright")); } catch {
  console.log(JSON.stringify({ skip: "playwright not found" }));
  process.exit(2);
}
const rtDir = path.join(path.dirname(fileURLToPath(import.meta.url)), "..", "ludens_wasm_rt");
const serialFile = wasmFile.replace(/\.wasm$/, ".serial.wasm");
const page = (isolated) => `<!doctype html><script type="module">
import { instantiate } from "/rt/host.mjs";
const n = ${n};
try {
  const rt = await instantiate(fetch("/t.wasm"), { threads: ${workers}, serial: fetch("/serial.wasm") });
  const x = rt.exports, ref = x.mw_alloc(BigInt(n * 8), 8n), out = x.mw_alloc(BigInt(n * 8), 8n);
  x.threads_fill(ref, 0n, BigInt(n));
  const t = performance.now();
  x.threads_parallel_fill(out, BigInt(n), 16n);
  const ms = performance.now() - t;
  const a = new BigUint64Array(rt.memory.buffer, Number(ref), n), b = new BigUint64Array(rt.memory.buffer, Number(out), n);
  let differing = 0; for (let i = 0; i < n; i++) differing += a[i] !== b[i];
  const jobs = Number(x.rt_pool_jobs()), threads = rt.threads;
  await rt.stopWorkers();
  window.result = { isolated: crossOriginIsolated, threads, shared: rt.sharedMemory !== null,
                    differing, jobs, ms };
} catch (e) { window.result = { error: String(e) }; }
</script>`;

const server = createServer((req, res) => {
  const isolated = !req.url.startsWith("/plain");
  const url = req.url.replace(/^\/plain/, "");
  const headers = isolated ? { "Cross-Origin-Opener-Policy": "same-origin", "Cross-Origin-Embedder-Policy": "require-corp" } : {};
  let body = null, type = "text/plain";
  if (url === "/" || url === "/index.html") { body = page(isolated); type = "text/html"; }
  else if (url === "/t.wasm") { body = readFileSync(wasmFile); type = "application/wasm"; }
  else if (url === "/serial.wasm" && existsSync(serialFile)) { body = readFileSync(serialFile); type = "application/wasm"; }
  else if (url.startsWith("/rt/") && /^[\w.]+\.mjs$/.test(url.slice(4))) { body = readFileSync(path.join(rtDir, url.slice(4))); type = "text/javascript"; }
  if (body === null) { res.writeHead(404, headers); res.end(); return; }
  res.writeHead(200, { ...headers, "Content-Type": type });
  res.end(body);
});
await new Promise((r) => server.listen(0, "127.0.0.1", r));
const base = `http://127.0.0.1:${server.address().port}`;
const browser = await chromium.launch();
const out = {};
try {
  for (const [key, prefix] of [["isolated", ""], ["plain", "/plain"]]) {
    const p = await browser.newPage();
    // a plain page fetches /t.wasm etc. from the same paths: route them under /plain so they stay without the headers
    if (prefix) await p.route("**/*", (route) => {
      const u = new URL(route.request().url());
      if (!u.pathname.startsWith("/plain")) u.pathname = "/plain" + u.pathname;
      return route.continue({ url: u.toString() });
    });
    await p.goto(base + prefix + "/");
    await p.waitForFunction(() => window.result !== undefined, null, { timeout: 60000 });
    out[key] = await p.evaluate(() => window.result);
    out[key].version = browser.version();
  }
} finally {
  await browser.close();
  server.close();
}
console.log(JSON.stringify(out));
