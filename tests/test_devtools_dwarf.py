#!/usr/bin/env python3
"""What Chromium's debugger sees of a wasm64 module with DWARF line tables (#13), checked without a person.

    pixi run test-devtools

Builds tests/hello_kernel.mojo with --debug line-tables and without, runs tests/devtools_dwarf.mjs (headless Chromium
through Playwright, DevTools protocol) on each: V8 must report the module's debug symbols as EmbeddedDWARF (None for
the release build) and the same code offset as the module's code section; a breakpoint set on the module byte offset of
the first line-8 row of the line table must pause in `$hello_kernel`; every paused offset (the number DevTools and a
stack trace print, `wasm-function[i]:0x...`) is mapped with `llvm-symbolizer --obj` to hello_kernel.mojo line 8.
Skips (exit 0) without node, Playwright or mojo. The DWARF extension's own UI is not driven here (README "Debug info")."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ludens_wasm_rt import build_wasm, wasmbin  # noqa: E402

TESTS = ROOT / "tests"
failures = 0


def check(ok: bool, msg: str) -> None:
    global failures
    print(f"{'PASS' if ok else 'FAIL'} {msg}", flush=True)
    failures += not ok


def code_body_offset(data: bytes) -> int:
    """File offset of the code section's body (after its id and size), where DWARF addresses start."""
    r = wasmbin._Reader(data, 8)
    while r.pos < len(data):
        sec, size = r.byte(), r.u32()
        if sec == 10:
            return r.pos
        r.pos += size
    raise ValueError("no code section")


def line_rows(wasm: Path) -> list[tuple[int, int, int]]:
    """(address, line, column) of every line-table row."""
    out = subprocess.run([build_wasm.tool("llvm-dwarfdump"), "--debug-line", str(wasm)], capture_output=True,
                         text=True, check=True).stdout
    return [(int(m[1], 16), int(m[2]), int(m[3])) for m in re.finditer(r"^0x([0-9a-f]+)\s+(\d+)\s+(\d+)", out, re.M)]


def symbolize(wasm: Path, offsets: list[int]) -> list[str]:
    out = subprocess.run([build_wasm.tool("llvm-symbolizer"), f"--obj={wasm}", *map(str, offsets)],
                         capture_output=True, text=True, check=True).stdout
    blocks = [b.splitlines() for b in out.strip().split("\n\n")]
    return [b[1] if len(b) > 1 else "??" for b in blocks]


def devtools(wasm: Path, offset: int) -> dict | None:
    res = subprocess.run(["node", str(TESTS / "devtools_dwarf.mjs"), str(wasm), "hello_kernel", str(offset), "[100]"],
                         capture_output=True, text=True, timeout=180)
    if res.returncode == 2:
        return None
    check(res.returncode == 0, f"devtools_dwarf.mjs on {wasm.name} exits 0{'' if res.returncode == 0 else ': ' + res.stderr[-600:]}")
    return json.loads(res.stdout.strip().splitlines()[-1]) if res.returncode == 0 else {}


def main() -> int:
    if shutil.which("node") is None or shutil.which("mojo") is None:
        print("SKIP test_devtools_dwarf: node or mojo not on PATH")
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        mods = {}
        for name, extra in (("release", []), ("line-tables", ["--debug", "line-tables"])):
            wasm = Path(tmp) / f"hello_{name}.wasm"
            proc = subprocess.run([sys.executable, "-m", "ludens_wasm_rt.build_wasm", str(TESTS / "hello_kernel.mojo"),
                                   "--export", "hello_kernel", *extra, "-o", str(wasm)], cwd=ROOT,
                                  capture_output=True, text=True)
            check(proc.returncode == 0, f"build hello_kernel ({name})")
            mods[name] = wasm
        dbg = mods["line-tables"]
        body = code_body_offset(dbg.read_bytes())
        rows = [r for r in line_rows(dbg) if r[1] == 8]
        check(bool(rows), "the line table has rows for hello_kernel.mojo line 8")
        target = body + rows[0][0]
        rel = devtools(mods["release"], code_body_offset(mods["release"].read_bytes()) + rows[0][0])
        if rel is None:
            print("SKIP test_devtools_dwarf: Playwright not found (node: require('playwright'))")
            return 0
        out = devtools(dbg, target)
        print(f"  Chromium {out.get('chromium')}: {json.dumps(out.get('scripts'))}")
        s = (out.get("scripts") or [{}])[0]
        check(s.get("language") == "WebAssembly" and s.get("debugSymbols") == [{"type": "EmbeddedDWARF"}],
              f"V8 reports the wasm64 module's DWARF: debugSymbols {s.get('debugSymbols')}")
        check(s.get("codeOffset") == body, f"V8's codeOffset {s.get('codeOffset')} is the code section body ({body}), "
                                           "where DWARF addresses start")
        rs = (rel.get("scripts") or [{}])[0]
        check(not rs.get("debugSymbols") or rs.get("debugSymbols") == [{"type": "None"}],
              f"release build: no debug symbols reported ({rs.get('debugSymbols')})")
        pauses = out.get("pauses") or []
        check(len(pauses) == 6 and all(p[0]["name"] == "$hello_kernel" for p in pauses),
              f"breakpoint at module offset {target} pauses in $hello_kernel; 5 single steps stay there")
        offsets = [p[0]["offset"] for p in pauses]
        lines = symbolize(dbg, offsets)
        for off, line in zip(offsets, lines):
            print(f"  paused at module offset {off} (0x{off:x}) -> {line}")
        check(all(re.search(r"hello_kernel\.mojo:8:\d+$", ln) for ln in lines),
              "llvm-symbolizer --obj maps every paused offset (DevTools' own numbers) to hello_kernel.mojo:8")
        steps = sorted(set(offsets))
        check(len(steps) == 6, f"a DevTools single step moves one wasm instruction, not one source line: {offsets}")
        check(out.get("result") == "329520", f"hello_kernel(100) under the debugger: {out.get('result')}")
    print(f"test_devtools_dwarf: {'FAIL' if failures else 'PASS'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
