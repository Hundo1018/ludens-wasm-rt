#!/usr/bin/env python3
"""What Chrome's "C/C++ DevTools Support (DWARF)" extension makes of a wasm64 Mojo module (#13), checked without a person.

    LUDENS_DWARF_EXT=/path/to/unpacked/extension pixi run test-devtools-ext

The extension is not in this repo (Chrome Web Store id pdcpmagijalfljmkmjngeonclgbbannb; unpack the .crx, which is a
zip with a header, into a directory of its own). tests/devtools_extension.mjs runs its symbol worker in headless
Chromium through the same RPC DevTools uses, and pauses the module in a second page (another site, so another process)
through the DevTools protocol. Three modules:

* tests/hello_kernel.mojo built with --debug line-tables and --debug full: source files, mapped lines, address -> line,
  line -> addresses, and a breakpoint on line 8 must all work; function names and variables are recorded.
* the --debug full module with its compile unit's DW_AT_language (DW_LANG_Mojo, 0x33) rewritten to DW_LANG_C11:
  shows what the language attribute alone changes.
* the same loop in C, built by clang for wasm32 and for wasm64: the control, so a difference between Mojo and C is not
  read as a wasm64 limit.

Skips (exit 0) without LUDENS_DWARF_EXT, node, Playwright or mojo."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ludens_wasm_rt import build_wasm, wasmbin

TESTS = ROOT / "tests"
DW_LANG_MOJO, DW_LANG_C11 = 0x33, 0x1D
C_KERNEL = """__attribute__((export_name("hello_kernel")))
int hello_kernel(int n) {
    int t = 0;
    for (int i = 0; i < n; i++)
        t += i * i ^ i;
    return t;
}
"""
failures = 0


def check(ok: bool, msg: str) -> None:
    global failures
    print(f"{'PASS' if ok else 'FAIL'} {msg}", flush=True)
    failures += not ok


def custom_section(data: bytes, name: str) -> int:
    """File offset of the body of custom section `name`."""
    r = wasmbin._Reader(data, 8)
    while r.pos < len(data):
        sec, size = r.byte(), r.u32()
        end = r.pos + size
        if sec == 0:
            n = r.u32()
            if data[r.pos:r.pos + n].decode() == name:
                return r.pos + n
        r.pos = end
    raise ValueError(f"no {name} section")


def set_cu_language(src: Path, dst: Path, old: int, new: int) -> None:
    """Copy `src` with the first compile unit's DW_AT_language changed from `old` to `new`. Assumes the abbreviation
    LLVM writes for a DWARF 4 compile unit (producer strp, then language data2), and checks the old value is there."""
    data = bytearray(src.read_bytes())
    at = custom_section(bytes(data), ".debug_info") + 11 + 1 + 4  # unit header, abbrev code, DW_AT_producer
    got = int.from_bytes(data[at:at + 2], "little")
    if got != old:
        raise ValueError(f"DW_AT_language at {at} is 0x{got:x}, not 0x{old:x}")
    data[at:at + 2] = new.to_bytes(2, "little")
    dst.write_bytes(bytes(data))


def line_rows(wasm: Path) -> list[tuple[int, int]]:
    out = subprocess.run([build_wasm.tool("llvm-dwarfdump"), "--debug-line", str(wasm)], capture_output=True,
                         text=True, check=True).stdout
    return [(int(m[1], 16), int(m[2])) for m in re.finditer(r"^0x([0-9a-f]+)\s+(\d+)\s+\d+", out, re.MULTILINE)]


def run_ext(ext: str, wasm: Path, offsets: list[int], line: int, suffix: str) -> dict | None:
    res = subprocess.run(["node", str(TESTS / "devtools_extension.mjs"), ext, str(wasm), "hello_kernel", "[100]",
                          json.dumps(offsets), str(line), suffix], capture_output=True, text=True, timeout=300, check=False)
    if res.returncode == 2:
        return None
    check(res.returncode == 0, f"devtools_extension.mjs on {wasm.name} exits 0"
                               f"{'' if res.returncode == 0 else ': ' + (res.stderr or res.stdout)[-600:]}")
    return json.loads(res.stdout.strip().splitlines()[-1]) if res.returncode == 0 else {}


def lines_of(r: dict) -> list[int]:
    """1-based source lines of a rawLocationToSourceLocation answer (the extension counts from 0)."""
    return [s["lineNumber"] + 1 for s in (r.get("ok") or [])]


def ok(r: dict | None):
    return (r or {}).get("ok")


def summary(name: str, out: dict) -> None:
    raw = out.get("rawToSource") or [{}]
    vals = [(v["name"], ok(v["result"]) and ok(v["result"]).get("value"), (v["result"].get("error") or "")[:60])
            for v in out.get("values") or []]
    print(f"  {name}: sources {len(ok(out.get('addRawModule')) or [])}, mapped lines {ok(out.get('mappedLines'))}, "
          f"function {ok(raw[0].get('func'))}, variables {[(v['name'], v['scope'], v['type']) for v in ok(raw[0].get('vars')) or []]}, "
          f"paused {out.get('paused')} -> lines {lines_of(out.get('pausedSource') or {})}, values {vals}")


def main() -> int:
    ext = os.environ.get("LUDENS_DWARF_EXT")
    if not ext or not (Path(ext) / "DevToolsPluginWorkerMain.bundle.js").is_file():
        print("SKIP test_devtools_extension: set LUDENS_DWARF_EXT to the unpacked extension directory")
        return 0
    if shutil.which("node") is None or shutil.which("mojo") is None:
        print("SKIP test_devtools_extension: node or mojo not on PATH")
        return 0
    version = json.loads((Path(ext) / "manifest.json").read_text()).get("version")
    print(f"  extension version {version}")
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        mods = {}
        for name in ("line-tables", "full"):
            wasm = t / f"hello_{name}.wasm"
            proc = subprocess.run([sys.executable, "-m", "ludens_wasm_rt.build_wasm", str(TESTS / "hello_kernel.mojo"),
                                   "--export", "hello_kernel", "--debug", name, "-o", str(wasm)], cwd=ROOT,
                                  capture_output=True, text=True, check=False)
            check(proc.returncode == 0, f"build hello_kernel --debug {name}")
            mods[name] = wasm
        set_cu_language(mods["full"], t / "hello_full_lang_c.wasm", DW_LANG_MOJO, DW_LANG_C11)
        (t / "k.c").write_text(C_KERNEL)
        for bits in (32, 64):
            proc = subprocess.run([build_wasm.tool("clang"), f"--target=wasm{bits}", "-g", "-O1", "-nostdlib",
                                   "-Wl,--no-entry", "-Wl,--export-memory", "-o", str(t / f"c{bits}.wasm"),
                                   str(t / "k.c")], capture_output=True, text=True, check=False)
            check(proc.returncode == 0, f"build the C control for wasm{bits}{'' if proc.returncode == 0 else ': ' + proc.stderr[-300:]}")

        results = {}
        for name, wasm in (("line-tables", mods["line-tables"]), ("full", mods["full"]),
                           ("full, DW_LANG_C11", t / "hello_full_lang_c.wasm")):
            rows = [a for a, ln in line_rows(wasm) if ln == 8]
            out = run_ext(ext, wasm, rows[:1], 8, ".mojo")
            if out is None:
                print("SKIP test_devtools_extension: Playwright not found (node: require('playwright'))")
                return 0
            summary(name, out)
            results[name] = out
            srcs = ok(out.get("addRawModule")) or []
            check(any(s.endswith("/hello_kernel.mojo") for s in srcs),
                  f"{name}: addRawModule lists hello_kernel.mojo among {len(srcs)} source files")
            check(8 in [x + 1 for x in ok(out.get("mappedLines")) or []], f"{name}: getMappedLines includes line 8")
            check(lines_of(out["rawToSource"][0]["source"]) == [8],
                  f"{name}: the first line-8 address ({rows[0]}) maps back to line 8")
            ranges = ok(out.get("sourceToRaw")) or []
            check(bool(ranges) and ranges[0]["startOffset"] == rows[0],
                  f"{name}: line 8 maps to address ranges {[(r['startOffset'], r['endOffset']) for r in ranges]}")
            check((out.get("paused") or {}).get("name") == "$hello_kernel" and lines_of(out.get("pausedSource") or {}) == [8],
                  f"{name}: a breakpoint on line 8 pauses in $hello_kernel at {out.get('paused')}, which the extension maps to line 8")
            check(out.get("result") == "329520", f"{name}: hello_kernel(100) after the pause: {out.get('result')}")

        def funcs(out):
            return [f["name"] for f in (ok(out["rawToSource"][0]["func"]) or {}).get("frames", [])]

        def var_names(out):
            return sorted(v["name"] for v in ok(out["rawToSource"][0]["vars"]) or [])

        # DW_LANG_Mojo: the extension's LLDB has no type system for the language, so no functions and no variables
        for name in ("line-tables", "full"):
            check(funcs(results[name]) == [] and var_names(results[name]) == [],
                  f"{name}: no function name and no variables (DW_LANG_Mojo): {funcs(results[name])}, {var_names(results[name])}")
        lang_c = results["full, DW_LANG_C11"]
        check(funcs(lang_c) == ["hello_kernel"] and var_names(lang_c) == ["n", "t"],
              f"DW_LANG_C11: function {funcs(lang_c)} and variables {var_names(lang_c)} appear")
        check(all("error" in v["result"] for v in lang_c.get("values") or []),
              "DW_LANG_C11: the values do not evaluate (the Mojo type names, e.g. kgen.dtype.si32[1], are not C types)")

        control = {}
        for bits in (32, 64):
            wasm = t / f"c{bits}.wasm"
            rows = [a for a, ln in line_rows(wasm) if ln == 5]
            out = run_ext(ext, wasm, rows[:1], 5, "k.c")
            summary(f"C wasm{bits}", out)
            control[bits] = out
            check(funcs(out) == ["hello_kernel"] and var_names(out) == ["i", "n", "t"],
                  f"C wasm{bits}: function {funcs(out)}, variables {var_names(out)}")
            n = next((v for v in out.get("values") or [] if v["name"] == "n"), {})
            check((ok(n.get("result")) or {}).get("value") == 100, f"C wasm{bits}: evaluate('n') at the pause = 100")
        scopes = {bits: sorted((v["name"], v["scope"]) for v in ok(control[bits]["rawToSource"][0]["vars"]) or [])
                  for bits in (32, 64)}
        print(f"  variable scopes: wasm32 {scopes[32]}, wasm64 {scopes[64]}")
    print(f"test_devtools_extension: {'FAIL' if failures else 'PASS'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
