#!/usr/bin/env python3
"""`build_wasm --threads`: one module, one shared memory64, several instances (node Workers), bit-identical results.

    pixi run test-threads

Builds tests/threads_kernel.mojo with --threads, checks the module's memory import and exports, then runs
tests/threads_run.mjs: the same items on the main instance alone, on 1 Worker and on 2 Workers sharing the memory,
and tests/pool_run.mjs: rt_parallel_for through host.mjs's worker pool with 0, 1 and 2 Workers, the default build's
serial rt_parallel_for, and the fallback when SharedArrayBuffer is missing.
Every value must have the same bit pattern as the single-instance run, and the allocator's live bytes (each item
allocates and frees a List, so two Workers meet in the allocator's lock) must come back to where they were. Also checks
that the audit rejects a threads module audited as a default build. Skips (exit 0) when mojo, node or an LLVM tool is
not on PATH."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from ludens_wasm_rt import audit, build_wasm, wasmbin  # noqa: E402

TESTS = ROOT / "tests"
ITEMS = 3000
failures = 0


def check(ok: bool, msg: str) -> None:
    global failures
    print(f"{'PASS' if ok else 'FAIL'} {msg}", flush=True)
    failures += not ok


def main() -> int:
    missing = [t for t in ("mojo", "node", "clang", "opt", "llc", "wasm-ld", "llvm-nm") if shutil.which(t) is None]
    if missing:
        print(f"SKIP test_threads: not on PATH: {', '.join(missing)}")
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        wasm = Path(tmp) / "threads.wasm"
        proc = subprocess.run([sys.executable, "-m", "ludens_wasm_rt.build_wasm", str(TESTS / "threads_kernel.mojo"),
                               "--threads", "--export", "threads_*", "-o", str(wasm)],
                              cwd=ROOT, capture_output=True, text=True)
        out = (proc.stdout + proc.stderr).strip()
        check(proc.returncode == 0, f"build threads_kernel --threads: {out.splitlines()[-1] if out else ''}")
        if proc.returncode != 0:
            print(out[-2000:])
            return 1
        data = wasm.read_bytes()
        mod = wasmbin.parse(data)
        exports = {n for n, _ in mod["exports"]}
        flags = mod["memory_imports"].get(("env", "memory"))
        check(flags is not None and flags & audit.MEMORY_SHARED and flags & audit.MEMORY_64,
              f"imports env.memory, shared and 64-bit (limits flags {flags})")
        check("memory" not in exports, "exports no memory")
        check({"__stack_pointer", "__heap_base", "mw_alloc", "mw_free"} <= exports,
              "exports __stack_pointer, __heap_base, mw_alloc, mw_free")
        check(b"__wasm_init_tls" not in data, "no thread-local storage (setting __stack_pointer is all a Worker needs)")
        check(audit.memory_audit(mod["memory_imports"], threads=True) == [], "memory audit (threads) passes")
        check(len(audit.memory_audit(mod["memory_imports"], threads=False)) == 1,
              "memory audit (default build) rejects the imported memory")

        res = subprocess.run(["node", str(TESTS / "threads_run.mjs"), str(wasm), str(ITEMS)],
                             cwd=ROOT, capture_output=True, text=True, timeout=300)
        check(res.returncode == 0, f"node threads_run.mjs exits 0{'' if res.returncode == 0 else ': ' + res.stderr[-800:]}")
        if res.returncode != 0:
            return 1
        r = json.loads(res.stdout.strip().splitlines()[-1])
        print(f"  {json.dumps(r)}")
        check(r["n"] == ITEMS and r["zeros"] == 0, f"single instance filled {ITEMS} values")
        check(r["differing_1_worker"] == 0, "1 Worker on the shared memory: bit-identical to the single instance")
        check(r["differing_2_workers"] == 0, "2 Workers on the shared memory: bit-identical to the single instance")
        check(r["live_after"] == r["live_before"] == r["live_after_serial"],
              f"allocator live bytes unchanged after concurrent alloc / free ({r['live_before']} -> {r['live_after']})")
        check(r["peak"] > r["live_before"], "the kernel allocated (peak above the starting live bytes)")

        # ---- rt_parallel_for on host.mjs's worker pool (#10) ----
        serial = Path(tmp) / "serial.wasm"
        proc = subprocess.run([sys.executable, "-m", "ludens_wasm_rt.build_wasm", str(TESTS / "threads_kernel.mojo"),
                               "--export", "threads_*", "-o", str(serial)], cwd=ROOT, capture_output=True, text=True)
        check(proc.returncode == 0, "build threads_kernel without --threads (the fallback module)")
        res = subprocess.run(["node", str(TESTS / "pool_run.mjs"), str(wasm), str(serial), str(ITEMS), "16", "0,1,2", "3"],
                             cwd=ROOT, capture_output=True, text=True, timeout=300)
        check(res.returncode == 0, f"node pool_run.mjs exits 0{'' if res.returncode == 0 else ': ' + res.stderr[-800:]}")
        if res.returncode != 0:
            return 1
        r = json.loads(res.stdout.strip().splitlines()[-1])
        for t in r["threads"]:
            w = t["workers"]
            print(f"  pool {w} Worker(s): {t['ms']:.2f} ms for {ITEMS} values, {t['job_us']:.2f} us per 64-item job")
            check(t["differing"] == 0, f"rt_parallel_for with {w} Worker(s): bit-identical to threads_fill on one instance")
            check(t["jobs"] == (0 if w == 0 else 3 + 2000), f"{w} Worker(s): jobs on the pool {t['jobs']}")
            check(t["small_wrong"] == 0, f"{w} Worker(s): every item of 2000 small jobs ran exactly once per job")
            check(t["live_drift"] == 0, f"{w} Worker(s): allocator live bytes back to the start")
            if w == 0:
                check(t["locks"] >= 3 * ITEMS, f"no pool: every List allocation takes the allocator lock ({t['locks']})")
            else:
                check(t["locks"] < 100, f"{w} Worker(s): pool instances allocate from their own bins "
                                        f"(lock taken {t['locks']} times for {3 * ITEMS} allocations)")
            check(t["ready_after_stop"] == 0, f"{w} Worker(s): rt.stopWorkers() leaves no Worker in the pool")
        s_ = r["serial"]
        check(s_["workers"] == 0 and s_["differing"] == 0 and s_["jobs"] == 0,
              "default build: rt_parallel_for is a loop, same bits, no pool")
        nsab = r["no_sab"]
        check(nsab["workers"] == 0 and not nsab["shared"] and nsab["differing"] == 0,
              "no SharedArrayBuffer: `serial` module loaded, same bits")
        check(bool(nsab["error"]) and "shared memory" in nsab["error"],
              "no SharedArrayBuffer and no `serial`: instantiate() says why")

        # ---- the same in headless Chromium: module Workers, a cross-origin-isolated page and a plain one ----
        shutil.copy(serial, Path(tmp) / "threads.serial.wasm")
        res = subprocess.run(["node", str(TESTS / "threads_browser.mjs"), str(wasm), str(ITEMS), "2"],
                             cwd=ROOT, capture_output=True, text=True, timeout=300)
        if res.returncode == 2:
            print("SKIP browser: Playwright not found (node: require('playwright'))")
        else:
            check(res.returncode == 0, f"node threads_browser.mjs exits 0{'' if res.returncode == 0 else ': ' + res.stderr[-800:]}")
            b = json.loads(res.stdout.strip().splitlines()[-1])
            iso, plain = b["isolated"], b["plain"]
            print(f"  Chromium {iso.get('version')}: isolated {iso.get('ms', 0):.2f} ms on 2 Workers, plain {plain.get('ms', 0):.2f} ms")
            check(iso.get("isolated") and iso.get("shared") and iso.get("threads") == 2 and iso.get("jobs") == 1
                  and iso.get("differing") == 0, f"Chromium, cross-origin isolated: 2 module Workers, same bits {iso}")
            check(not plain.get("isolated") and not plain.get("shared") and plain.get("threads") == 0
                  and plain.get("differing") == 0, f"Chromium without COOP / COEP: the serial module, same bits {plain}")
    print(f"test_threads: {'FAIL' if failures else 'PASS'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
