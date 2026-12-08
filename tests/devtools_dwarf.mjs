// What Chromium's debugger sees of a wasm64 module built with --debug line-tables (#13), through the DevTools
// protocol in headless Chromium (Playwright). No DevTools UI and no extension: it records what V8 reports for the
// module (scriptParsed: language, debug symbols type, length), pauses at a breakpoint set by module byte offset inside
// an export, and records the paused call stack (function names and module byte offsets) and a few single steps.
// tests/devtools_dwarf.py maps those offsets to .mojo file:line with llvm-symbolizer and checks them.
//   node tests/devtools_dwarf.mjs module.wasm EXPORT BREAK_OFFSET ARGS_JSON
import { createServer } from "node:http";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const [wasmFile, exportName, breakArg, argsJson] = process.argv.slice(2);
let chromium;
try { ({ chromium } = createRequire(import.meta.url)("playwright")); } catch {
  console.log(JSON.stringify({ skip: "playwright not found" }));
  process.exit(2);
}
const page = `<!doctype html><script type="module">
const bytes = await (await fetch("/m.wasm")).arrayBuffer();
const env = { host_write: () => {}, host_now_ns: () => 0n };
const { instance } = await WebAssembly.instantiate(bytes, { env });
window.x = instance.exports;
window.ready = true;
</script>`;
const server = createServer((req, res) => {
  if (req.url === "/") { res.writeHead(200, { "Content-Type": "text/html" }); res.end(page); return; }
  if (req.url === "/m.wasm") { res.writeHead(200, { "Content-Type": "application/wasm" }); res.end(readFileSync(wasmFile)); return; }
  res.writeHead(404); res.end();
});
await new Promise((r) => server.listen(0, "127.0.0.1", r));
const browser = await chromium.launch();
const out = { chromium: browser.version(), scripts: [], pauses: [] };
try {
  const p = await browser.newPage();
  const cdp = await p.context().newCDPSession(p);
  const wasmScripts = [];
  cdp.on("Debugger.scriptParsed", (e) => {
    if (e.scriptLanguage === "WebAssembly") {
      wasmScripts.push(e);
      out.scripts.push({ url: e.url, language: e.scriptLanguage, debugSymbols: e.debugSymbols ?? null,
                         codeOffset: e.codeOffset, length: e.length, embedderName: e.embedderName });
    }
  });
  await cdp.send("Debugger.enable");
  await p.goto(`http://127.0.0.1:${server.address().port}/`);
  await p.waitForFunction(() => window.ready === true);
  const script = wasmScripts[0];
  const bp = await cdp.send("Debugger.setBreakpoint", {
    location: { scriptId: script.scriptId, lineNumber: 0, columnNumber: Number(breakArg) } });
  out.breakpoint = bp.actualLocation;
  let steps = 0;
  const done = new Promise((resolve) => {
    cdp.on("Debugger.paused", async (e) => {
      out.pauses.push(e.callFrames.map((f) => ({ name: f.functionName, offset: f.location.columnNumber,
                                                  url: f.url === "" ? null : f.url })));
      if (steps++ < 5) await cdp.send("Debugger.stepOver");
      else { await cdp.send("Debugger.removeBreakpoint", { breakpointId: bp.breakpointId }); await cdp.send("Debugger.resume"); resolve(); }
    });
  });
  const args = JSON.parse(argsJson).map((a) => (typeof a === "string" ? `${a}n` : String(a))).join(", ");
  const call = p.evaluate(`window.x.${exportName}(${args})`);
  await Promise.race([done, new Promise((_, rej) => setTimeout(() => rej(new Error("no pause within 30 s")), 30000))]);
  out.result = String(await call);
  // a disassembly of the paused function, as DevTools shows without symbols (lines are wasm instructions)
  const dis = await cdp.send("Debugger.disassembleWasmModule", { scriptId: script.scriptId }).catch((e) => ({ error: String(e) }));
  out.disassembly_lines = dis.totalNumberOfLines ?? null;
} finally {
  await browser.close();
  server.close();
}
console.log(JSON.stringify(out));
