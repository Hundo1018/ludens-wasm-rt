# ludens-wasm-rt

Mojo 1.3.0 has no WebAssembly target. This repo supplies the missing piece so a Mojo package can be built to a
**wasm64** module: Modular's x86 host IR is retargeted, a minimal libc and Mojo runtime stubs are linked in,
several libraries' manifests are merged into one module, and a JS host composes imports and enforces the
re-entry rule. LLVM (`opt` / `llc` / `wasm-ld`) does the compiling.

It does not import or know any consumer (ludens-core, wgpu-mojo, miniaudio-mojo). The `ludens-` in the name
names the maintainer, not a dependency. Consumers depend on *it*, and only from a wasm-only pixi feature.

Agents: [AGENTS.md](AGENTS.md) maps each task to the section below and lists the rules a change must keep.

## Build

```
python3 -m ludens_wasm_rt.build_wasm [--lib path/to/lib]... entry.mojo [-I dir] -o out.wasm --export 'web_*'
    [--math musl|host] [--host js|wasi] [--target wasm64|native] [--debug none|line-tables|full] [--threads] [--wasm-opt LEVEL]
```

Pipeline: `mojo build --emit llvm --target-cpu x86-64` → `retarget.py` (wasm64 triple/datalayout, x86 attrs
removed, MXCSR intrinsics stubbed) → `opt -O3` → `llc` → `clang` for every C source, the vendored musl subset and
`runtime.c` → `wasm-ld -mwasm64 --export-table`. Only `wasm64` is supported: Mojo can lower 32-bit pointers, but
`opt -O3` output then traps (measured).

Toolchain (pinned in `pixi.toml`): LLVM 23.1.7 (`clang`, `llc`, `opt`, `wasm-ld`, `llvm-nm` must share a major
version, or `call_indirect` types disagree), Node ≥ 24 (memory64 / table64), wasmtime ≥ 50 (optional).
Feature set: `+tail-call,+simd128,+bulk-memory,+nontrapping-fptoint,+sign-ext,+mutable-globals`, given to both `opt`
and `llc` (`-mattr`; retarget.py strips the IR's own target-features, so `opt` vectorizes only with it), and
`-msimd128` plus the matching `-m` flags to every C object. relaxed-simd is
off because FMA contraction breaks bit-identity. Mojo flag: `--target-cpu x86-64` (host IR without FMA).

The compiler is `mojo` on `PATH`, or `--mojo CMD` / `LUDENS_MOJO` (split like a shell command), e.g.
`--mojo 'pixi run --manifest-path ../ludens-core/pixi.toml mojo'` to build with the library's pinned compiler, the one
its precompiled packages were made with.

## Debug info

`--debug line-tables` puts DWARF in the module (`.debug_info`, `.debug_line`, `.debug_str`, ...), so an address maps back
to a `.mojo` file and line (`llvm-dwarfdump --debug-line`, `llvm-symbolizer`). The cost is size: the `hello_kernel` module
grows from 1,346 to 94,517 bytes, nearly all of it `.debug_str`; strip the sections for a shipped module
(`llvm-strip --strip-debug`).

The code is **not guaranteed** to be the same as a build without it. Mojo's own frontend (before `opt`) can keep a few
more functions out of line when it emits debug info: `mojo build --emit llvm --debug-level line-tables` of the same
source gives more `define`s, with `opt -strip-debug` removing the debug metadata. Measured with this driver (main, Mojo
1.2.0, LLVM 23.1.4):

| module | code section without / with | functions without / with | identical |
|---|---:|---:|---|
| `tests/hello_kernel.mojo` | 777 / 777 | same | yes |
| `tests/math_kernel.mojo` | 9,190 / 9,190 | same | yes |
| `tests/parity_kernel.mojo` | 541 / 541 | same | yes |
| `tests/host_probe.mojo` | 1,536 / 1,536 | same | yes |
| ludens-engine `app/crash_probe.mojo` | 54,220 / 54,721 | 73 / 74 | no: one more `List[List[UInt8]]._realloc` |

The frontend IR of `crash_probe` has 102 `define`s without debug info and 107 with it (`List._realloc` and four
`alloc` instances). So a module whose crash stacks are mapped with its line tables must ship that build, stripped (the
stripped module keeps the same code section); its hashes are those of the line-tables build, which may differ from the
release build's. Compare two builds with `python -m ludens_wasm_rt.moddiff a.wasm b.wasm` (section sizes, which
functions exist in only one; exit status 1 when the code or type section differs). `tests/selftest.py` checks that
`hello_kernel` stays identical, which only shows the small case.

`--debug full` adds variable locations (`.debug_loc`) but changes the generated code (`hello_kernel`: code-section hash
`114d7d0b…` without, `a9f89a3e…` with), so do not compare its hashes with a release build. The driver says so when it is used.

The `name` section (function names for profilers and traces) is always present; `--debug` is not needed for it.

In the browser (`pixi run test-devtools`: headless Chromium 158 through the DevTools protocol, Playwright; skipped
without it), checked on `hello_kernel` built with `--debug line-tables`:

| what | result |
|---|---|
| V8's `Debugger.scriptParsed` for the wasm64 module | `debugSymbols: [{type: "EmbeddedDWARF"}]`; a release build reports none |
| `codeOffset` it reports | 303, the file offset of the code section body, where DWARF addresses start |
| breakpoint by module byte offset (411, the first row of line 8) | pauses in `$hello_kernel` (name section) at 413, the next instruction |
| single steps | 413, 415, 417, 420, 422, 424: one wasm instruction each, not one source line |
| those offsets through `llvm-symbolizer --obj=module.wasm OFFSET` | `hello_kernel.mojo:8:23`, `8:23`, `8:23`, `8:34`, `8:34`, `8:11` |

So V8 finds the DWARF of a memory64 module, and the offsets Chromium prints (`wasm-function[i]:0x19d`, which are
module byte offsets) map to `.mojo` file:line with `llvm-symbolizer --obj` directly, with no arithmetic. Without
an extension DevTools shows the disassembly and steps by instruction.

With Chrome's "C/C++ DevTools Support (DWARF)" extension (`pixi run test-devtools-ext`, given
`LUDENS_DWARF_EXT=<unpacked extension dir>`; the extension is not in this repo and the test skips without it).
The test runs the extension's symbol worker through the RPC DevTools uses and pauses the module, which runs in a
second page through the DevTools protocol. It does not drive the DevTools UI. Measured with extension
0.2.5854.1, Chromium 158:

| query | `--debug line-tables` / `full` (DW_LANG_Mojo) | `full` with DW_AT_language set to C11 | C control, wasm32 and wasm64 |
|---|---|---|---|
| source files | 19 (`hello_kernel.mojo` and 18 stdlib files) | same | 1 |
| lines with code in `hello_kernel.mojo` | 4, 6, 7, 8 | same | – |
| address of line 8's first row -> source | line 8 | line 8 | line 5 of `k.c` |
| line 8 -> addresses | line-tables 108–157, 245–264; full 113–162, 250–269 | same as full | 35–54 |
| breakpoint on line 8 | pauses in `$hello_kernel` at 110 / 115, mapped to line 8 | same | pauses, line 5 |
| function name at that address | none | `hello_kernel` | `hello_kernel` |
| variables in scope | none | `n`, `t`, with an empty type | `i`, `n`, `t` (`int`) |
| evaluate `n` while paused | – | error: undeclared identifier | 100 on both |

So the extension handles wasm64: source files, line tables and breakpoints by source line all work on a Mojo
module, and on the C control wasm64 gives the same function name and variable value as wasm32. One wasm64
difference: locals are listed with scope `GLOBAL`, not `LOCAL`. Function names and variables of a Mojo module do not
show, because of the compile unit's language, `DW_LANG_Mojo` (0x33). With the language rewritten to C11 the names
appear, but the values still do not evaluate, because the types are Mojo's (`kgen.dtype.si32[1]`), not C types. In
the DevTools UI this means a source view with line breakpoints and the wasm locals (`$var0`, ...), but no Mojo
variables. Firefox is not checked. For crash stacks, map the printed offsets with `llvm-symbolizer`, or ship a source
map (ludens-engine `scripts/wasm_sourcemap.py`).

## wasm-opt (`--wasm-opt LEVEL`, Binaryen)

`--wasm-opt O1|O2|O3|O4|Os|Oz` runs Binaryen's `wasm-opt -LEVEL -g` on the linked module before the audits (`-g` keeps
the `name` section). Off by default. The tool is `wasm-opt` on `PATH` (`binaryen` is in this repo's `pixi.toml`; a
consumer adds it to its wasm feature) or `LUDENS_WASM_OPT`. It is refused with `--debug`, because Binaryen does not keep
the line tables exact.

Bit identity was measured, not assumed (Binaryen 121, ludens-engine `d3a110e` built with this driver; node 24, 4-core
container, median of 5 runs; `python -m ludens_wasm_rt.wasm_opt_eval`). Every level left every result equal:

| module | checked values | none: bytes / code | best size: level, bytes / code | time, base -> each level |
|---|---|---|---|---|
| `app/parity.mojo` | world hash, PCM hash, contacts (240 frames) | 1,258,180 / 1,099,348 | Os: 1,045,755 / 997,967 | (no timing) |
| `app/bench.mojo` (B3) | pose hash, 1e3 and 1e4 bodies | 803,919 / 710,267 | O1: 677,380 / 673,240 | 1e3: 15.55 ms, 1.00–1.03x; 1e4: 162.2 ms, 0.99–1.02x |
| `app/main.mojo` (the game, `scripts/game_node.mjs`) | mesh hash, game hash, audio RMS | 4,138,019 / 2,683,031 | Os: 2,685,204 / 2,417,321 | frame avg 24.3 us, 0.94x (O4) – 1.04x (Oz) |

The total drops more than the code because the base module also carries the `name` section, which the evaluation
runs did not keep (`--keep-names` keeps it; the driver flag always does). Code shrinks 3–10 %; speed under node moves by at most
7 % either way (game segments) and stays within 3 % for B3, so the flag is for size, not speed. `tests/selftest.py` builds
`hello_kernel` with `O3` and `math_kernel` with `O3` and `Os`, and checks the 1e6-sample `sinf` / `cosf` / `fmaf` / `fma`
outputs equal the unoptimized module's byte for byte; a `--threads` build with `O3` passes `tests/threads_run.mjs`.

To measure a module of your own:

```
python -m ludens_wasm_rt.wasm_opt_eval build/app.wasm --run 'python3 my_runs.py {wasm}' --levels O2,O3,Os --reps 5
```

The run command's last stdout line is `{"check": {...}, "time": {...}}`; `check` values must stay equal (exit 1 otherwise).

## Threads (`--threads`, shared memory)

`--threads` builds a module that several instances can run at once on one shared memory, one instance per Worker
(the same module, one memory, N instances; there is no `pthread_create` and the module starts no threads itself).
`host.mjs` starts the Workers and `rt_parallel_for` hands them work (see Worker pool below).
It is opt-in; a build without it is byte-identical to one made before the flag existed. What changes:

* `llc` gets `+atomics`, every C object (libraries, musl, `runtime.c`) `-matomics`; the flag is part of the object
  cache key, so threads and default objects never mix.
* `wasm-ld --import-memory --shared-memory --max-memory=4294967296 --export=__stack_pointer --export=__heap_base`
  instead of `--export-memory`: the module **imports** `env.memory` (shared, memory64, at most 65536 pages) and exports
  no memory.
* The audit requires exactly that import (shared and 64-bit flags set), `__stack_pointer` among the exports, and no
  exported memory; a default build still fails on any imported memory.
* `runtime.c`'s allocator (`malloc` / `free` / `mw_alloc` / `mw_free` and the Mojo runtime's aligned alloc): an
  instance in the worker pool (and the instance that called `rt_pool_start`) allocates from its own bins and its own
  1 MiB chunks of the heap, found through a per-instance wasm global, and takes the lock only to cut a chunk; any other
  instance shares one set of bins behind a spin lock. Compiled only under `__wasm_atomics__`. Nothing else in the runtime is made
  thread-safe (`errno` and stdio are shared), so `--threads --host wasi` is refused, as is `--target native`.

The host creates the memory and passes it to every instance; `initial` must be at least the module's declared
minimum (17 pages for `tests/threads_kernel.mojo`; it grows with the module's stack and data) and `maximum` at most
65536:

```js
const memory = new WebAssembly.Memory({ initial: 64n, maximum: 65536n, shared: true, address: 'i64' });
// node 24 also accepts `index: 'i64'` for the 64-bit key; try `address` first, then `index`
const env = { memory, host_write, host_now_ns };
const main = new WebAssembly.Instance(module, { env }).exports;   // the first instance initializes the data segments
const STACK = 1n << 20n;
const sp = main.mw_alloc(STACK, 16n) + STACK;                      // a stack grows down: pass its top
// in a Worker (module and memory are sent with postMessage / workerData):
const x = new WebAssembly.Instance(module, { env }).exports;
x.__stack_pointer.value = sp;                                      // before the first call into this instance
```

Every instance after the first must set `exports.__stack_pointer.value` to the top of its own stack region
(allocated with `mw_alloc`, 16-byte aligned) before calling anything, or it runs on the first instance's stack. The
modules built so far have no thread-local storage (`tests/test_threads.py` checks there is no `__wasm_init_tls`); a C
library that uses `_Thread_local` would also need `__wasm_init_tls` called per instance, which this build does not
support yet.

In a browser, `SharedArrayBuffer` (and so a shared `WebAssembly.Memory`) needs cross-origin isolation: serve the page
with `Cross-Origin-Opener-Policy: same-origin` and `Cross-Origin-Embedder-Policy: require-corp` (check
`crossOriginIsolated`). The main thread may not `Atomics.wait`, so it must spin (or poll) for the Workers, or run its
share of the work loop itself. `wasmtime_host.py` reads `exports.memory` and does not instantiate threads builds; `host.mjs` does (next section).

### Worker pool (`rt_parallel_for`)

`runtime.c` exports `rt_parallel_for(n, task, data)`: it calls the C function `task(data, i)` once for every `i` in
`[0, n)`. In a `--threads` build the items run on the calling instance and on a pool of other instances, one per
Worker; in a default build it is a plain loop. This is the shape of ludens-core's `DISPATCH_HOST` (`scheduler/dispatch.mojo`:
`host(ctx, n, task, data)`), so a Mojo app passes a 3-line wrapper that calls it:

```mojo
def wasm_parallel_for(ctx: Optional[Opaque], n: Int64, task: TaskFn, data: Opaque) abi("C"):
    external_call["rt_parallel_for", NoneType](n, task, data)
# Dispatch.from_host(wasm_parallel_for, None)
```

`tests/threads_kernel.mojo` (`threads_parallel_fill`) calls it directly. Keep the task value alive across the call:
Mojo ends a local's lifetime at its last use, and taking its address is not a use that lasts (the fixture reads a
field after the call; `dispatch_for` takes the task as `mut`, which keeps the caller's value).

Host side, `host.mjs`:

```js
const rt = await instantiate(bytes, { threads: 3, serial: defaultBuildBytes });  // 3 Workers + the calling thread
rt.exports.app_step(...);       // rt_parallel_for inside runs on 4 threads
await rt.stopWorkers();
```

`instantiate` sees the memory import, creates the shared memory64 (initial pages from the module's import), calls
`rt_pool_start(N)`, starts N Workers (`ludens_wasm_rt/threads_worker.mjs`, node `worker_threads` or a browser module
Worker), gives each a 1 MiB stack from `mw_alloc` (`stackBytes`), and waits until `rt_pool_ready()` is N. Each Worker
sits in `rt_worker_run()`: it spins, then waits with `memory.atomic.wait32` for the next job. Without shared memory
(no `SharedArrayBuffer`, or a page that is not cross-origin isolated), `serial` (a default build of the same app) is
loaded instead and `rt.threads` is 0; without `serial` it throws and says so. A Worker has the runtime's imports only:
`host_write` lines go to the main thread, any library import (WebGPU, audio) throws, so a task must not reach them.

Rules of `rt_parallel_for`: one job at a time; items must write disjoint memory (the order and the thread of each item
vary); the call returns after every Worker has left the job. A call from inside a task, from a Worker, or while
another instance runs a job runs serially on its own thread. With fewer than N Workers joined it runs serially too.

Measured (`pixi run test-threads`, node 24, 4-core container, `threads_parallel_fill` of 3000 values in items of 16,
median of 5; `threads_small_jobs`: 2000 jobs of 64 trivial items):

| Workers (+ caller) | 3000 values | one 64-item job |
|---:|---:|---:|
| none (default build) | 10.36 ms | 0.28 us |
| 0 (threads build, pool not used) | 10.38 ms | 0.28 us |
| 1 | 5.42 ms (1.92x) | 8.6–9.0 us |
| 2 | 3.73–3.81 ms (2.7x) | 7.6–8.2 us |
| 3 | 3.00–3.13 ms (3.4x) | 8.1–8.8 us |
| 4 (5 threads on 4 cores) | 3.01–3.05 ms | 26.1–26.5 us |

Every run gave the same bits as one instance. A job costs about 8 us more than a loop when the threads have their own
cores, so hand the pool work in pieces of tens of microseconds or more, and start at most one Worker fewer than the
cores (`navigator.hardwareConcurrency - 1`).

ludens-core's parallel solver on the pool (ludens-engine `app/bench_pool.mojo`: n boxes on a floor, `cfg.parallel` and
`cfg.parallel_collision` on, `Dispatch.from_host` over `rt_parallel_for`; median physics ms per frame, 3 runs, node 24
against the native build with `Dispatch.parallel()`, same 4-core container). Every row, wasm and native, gives the same
pose hash (1e3: `5769713881174860646`, 1e4: `14657788280046406089`):

| threads | wasm64, 1e3 boxes | native, 1e3 | wasm64, 1e4 boxes | native, 1e4 |
|---:|---:|---:|---:|---:|
| 1 (serial dispatcher) | 18.1–19.2 | 16.7–16.8 | 185–197 | 170–174 |
| 2 (1 Worker) | 17.9–18.6 | 12.2–14.7 | 177–183 | 100–109 |
| 3 (2 Workers) | 13.7–15.1 | | 137–154 | |
| 4 (3 Workers) | 10.7–11.2 | 8.1–8.8 | 108–113 | 68–84 |

ludens-core's parallel narrowphase on the pool (ludens-engine `app/bench_collide_pool.mojo`, `pixi run -e wasm
bench-collide-pool`; issue #10): core's `bench_collide_par` scenes (box piles; hulls, spheres and boxes on a 33 x 33
heightfield), BVH broadphase, only `cfg.parallel_collision` handed to the dispatcher, the solver serial. The "stage"
columns are the solver's `narrowphase` + `contact_prep` trace spans, the two stages the dispatcher fans out (built with
`-D LUDENS_TRACE`); "step" is the whole step with the serial broadphase and solver. Milliseconds, median of 30 timed
steps after 30, then the median of 3 runs, node 24 against the native build with `Dispatch.parallel()` capped at the
same thread count, 4-core container (2026-12-14). Every row gives the same pose hash per scene (box piles 1024
`14355733954350074575`, 4096 `4466027158620609693`; heightfield 1024 `15311930360597200047`, 4096
`11746752898231652046`):

| scene | N | contacts | threads | wasm64 stage | native stage | wasm / native | wasm64 step | native step |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| box piles | 1024 | 1024 | serial | 0.75 | 0.62 | 1.21 | 18.6 | 17.3 |
| box piles | 1024 | 1024 | 1 (0 Workers) | 0.93 | 0.69 | 1.34 | 19.7 | 17.0 |
| box piles | 1024 | 1024 | 2 (1 Worker) | 0.86 | 0.76 | 1.13 | 18.8 | 16.7 |
| box piles | 1024 | 1024 | 4 (3 Workers) | 0.84 | 1.21 | 0.70 | 19.0 | 17.9 |
| box piles | 1024 | 1024 | 8 (7 Workers, over 4 cores) | 0.87 | 1.29 | 0.67 | 19.3 | 18.7 |
| box piles | 4096 | 4096 | serial | 3.21 | 2.73 | 1.18 | 77.1 | 71.3 |
| box piles | 4096 | 4096 | 1 (0 Workers) | 4.25 | 3.14 | 1.35 | 80.2 | 69.4 |
| box piles | 4096 | 4096 | 2 (1 Worker) | 3.94 | 2.79 | 1.41 | 80.6 | 70.9 |
| box piles | 4096 | 4096 | 4 (3 Workers) | 2.86 | 3.16 | 0.90 | 79.2 | 72.2 |
| box piles | 4096 | 4096 | 8 (7 Workers, over 4 cores) | 3.07 | 2.73 | 1.13 | 79.0 | 69.9 |
| heightfield | 1024 | 2893 | serial | 13.02 | 8.87 | 1.47 | 33.6 | 26.9 |
| heightfield | 1024 | 2893 | 1 (0 Workers) | 16.80 | 9.56 | 1.76 | 41.4 | 27.3 |
| heightfield | 1024 | 2893 | 2 (1 Worker) | 7.13 | 7.33 | 0.97 | 27.6 | 25.6 |
| heightfield | 1024 | 2893 | 4 (3 Workers) | 4.57 | 5.42 | 0.84 | 25.4 | 27.0 |
| heightfield | 1024 | 2893 | 8 (7 Workers, over 4 cores) | 5.11 | 5.83 | 0.88 | 25.9 | 24.8 |
| heightfield | 4096 | 15251 | serial | 89.75 | 71.26 | 1.26 | 207.4 | 181.5 |
| heightfield | 4096 | 15251 | 1 (0 Workers) | 106.85 | 72.45 | 1.47 | 226.9 | 183.8 |
| heightfield | 4096 | 15251 | 2 (1 Worker) | 49.33 | 54.21 | 0.91 | 173.6 | 169.3 |
| heightfield | 4096 | 15251 | 4 (3 Workers) | 27.99 | 37.05 | 0.76 | 151.5 | 141.9 |
| heightfield | 4096 | 15251 | 8 (7 Workers, over 4 cores) | 32.51 | 33.25 | 0.98 | 175.2 | 139.2 |

The heightfield at 4096 bodies has 15,251 contacts of uneven cost: the wasm stage goes from 89.8 ms with the serial
dispatcher to 28.0 ms on four threads (3.2x), native from 71.3 to 37.0 ms (1.9x), so with 3 Workers the wasm stage is
faster than native's.
Box piles are one cheap box-box pair per body: the stage is 0.6-4 ms of a 17-80 ms step, and the pool's hand-off costs
about what it saves (native with 4 threads is slower than serial at 1024 boxes, 1.21 against 0.62 ms). One thread
through the pool (a `--threads` build with no Worker) is 19-32 % slower than the serial dispatcher on the same build.
The 8-thread rows run 8 threads on 4 cores, so they measure oversubscription, not 8 Workers; they need a machine with
at least 8 cores.

In headless Chromium 158 (`tests/threads_browser.mjs`, part of `pixi run test-threads` where Playwright is installed),
a cross-origin-isolated page runs the 3000-value fill on 2 module Workers in 4.9 ms with the same bits, and a page
without COOP / COEP loads the `serial` module (11.9 ms, same bits).

With one shared lock around the allocator the same runs got slower with every Worker (1e4: 196 ms alone, 216 / 328 /
496 ms with 1 / 2 / 3 Workers): the solver allocates about 100,000 blocks per frame. Per-Worker bins fixed that.

`pixi run test-threads` builds `tests/threads_kernel.mojo` with `--threads` and runs it (`tests/threads_run.mjs`) on
the main instance alone, on 1 Worker and on 2 Workers sharing the memory: every value is bit-identical to the
single-instance run, and the allocator's live bytes come back to where they were (each item allocates and frees a
`List`). With the lock removed the 2-Worker run differs and the live bytes drift (checked by hand).

## wasm.toml

Each consumer library keeps a passive manifest at its root; the driver collects every `--lib`.

```toml
[lib]
name = "miniaudio"
mojo_defines = ["MINIAUDIO_LINK=static"]
include = ["src"]
c_sources = ["vendor/miniaudio/miniaudio.c", "src/native/ma_shim*.c"]
c_exclude = ["ma_shim_context.c"]
c_defines = ["MA_NO_DEVICE_IO"]
js = "web/miniaudio_host.mjs"      # optional; exports createImports(rt) -> { env: {...} }
host_imports = []                  # import names this library's JS provides (wgpu: ["wgpu*"])

[native]                           # used only by --target native
static_libs = ["build/libwgpu_native.a"]
link_flags = []
mojo_defines = ["WGPU_LINK=static"]
```

Imports all live in `env`. `host_*` belongs to the runtime; a library may only provide names it declares in
`host_imports`. The module exports `memory`, `__indirect_function_table`, `mw_alloc`, `mw_free` and the app's
`--export`s. For users who never build wasm the manifest does nothing.

`--target native` builds the same entry with `mojo build`, applying each lib's `[native]` section instead, so
a native reference build and the wasm64 build come from one manifest.

## Runtime and libc (`runtime.c`, `libc/`)

* vendored musl subset (MIT, `libc/musl/COPYRIGHT`): math, string, ctype. No emsdk needed. A shipped module needs
  musl's notice beside it (`ludens_wasm_rt.MUSL_COPYRIGHT`); every vendored file and its license is in `THIRD_PARTY.md`.
* `write` → `host_write(fd, ptr, len)`, `clock_gettime` → `host_now_ns()`, `abort` → `host_write` + trap.
* `mw_alloc(size, align)` / `mw_free(ptr)` exported (wrap `KGEN_CompilerRT_AlignedAlloc`).
* Every block is 64-byte aligned. A larger power-of-two alignment (a Mojo `SIMD[DType.float64, 16]` field asks for
  128) takes a block of `size + align` and returns an aligned address inside it; `KGEN_CompilerRT_AlignedFree`
  frees that block. An alignment that is not a power of two traps.
* Math is always compiled into the module from musl, including `fma` / `fmaf` (software, correctly rounded). `--math
  host` imports `host_sinf` / `host_cosf` instead and is experimental.
* `libwasmrt_math.a` (`python3 -m ludens_wasm_rt.native_math -o libwasmrt_math.a [--target …]`): the same musl
  `sinf` / `cosf` as native objects, symbols `wrt_sinf` / `wrt_cosf`, for native builds that must match wasm bit for
  bit.
* `--host wasi` implements `host_write` / `host_now_ns` on WASI preview 1 (`fd_write`, `clock_time_get`), so one
  module also runs under wasmtime.

## Gates (run on every build, `audit.py`)

1. **declare audit**: every import of the linked module is the runtime's or matches a library's `host_imports`;
   anything else fails and is named.
2. **signature audit**: each library import in the Mojo IR takes only `i32 / i64 / f32 / f64 / ptr` and returns at
   most one scalar. `v128`, `sret` and by-value aggregates fail (JS cannot receive v128, and Mojo lowers a ≤16-byte
   by-value struct containing a float to vector registers; `ptr + len` as two `i64` and >16-byte `byval` pointers
   are fine).
   A struct holding exactly one scalar (`Optional[Pointer]`) is passed as that scalar, at any argument position:
   `retarget.py` rewrites the `ptr byval({ ptr })` form Mojo emits once x86-64's six integer registers are used up.
3. **memory audit**: a default build imports no memory; a `--threads` build imports exactly `env.memory`, shared and
   64-bit.
4. required exports present (`memory` for a default build; `__stack_pointer`, no `memory`, for `--threads`).

## JS host (`host.mjs`)

```js
import { instantiate } from "ludens_wasm_rt/host.mjs";
const rt = await instantiate(fetch("app.wasm"), { libs: [createImports], host: { write, now } });
```

`rt.mem()`, `rt.str_in(s) → [ptr, len]`, `rt.str_out(ptr, len)`, `rt.call_fn(idx, …)` (table call; `c_fn_ptr` is a
table index under wasm64), `rt.call(name, …)`. wasm64 pointers and `i64` are always `BigInt`. **Re-entry rule**: JS
must not call into wasm from inside a host import or from a Promise callback. Async results go through `rt.defer(fn)`
and are applied by `rt.drain()` when Mojo next enters a host import. In debug mode (default) `rt.call` / `rt.call_fn`
throw, naming the offender; wrap Promise callbacks with `rt.when(promise, fn)` to have them checked.

## Python host (`wasmtime_host.py`)

The same modules under wasmtime-py (memory64), for gates and tools that run wasm from Python:

```python
from ludens_wasm_rt.wasmtime_host import Rt
rt = Rt(Path("build/x.wasm"))              # host="js": env.host_* defined in Python; host="wasi": WASI preview 1
p = rt.alloc(16); rt.write(p, data); rt.call("my_export", p, 16); rt.read(p, 16)
```

Needs the `wasmtime` package (only importing this module does). `tests/wasmtime_host.py` re-exports it for consumers
that still put `tests/` on `sys.path`.

## Native-vs-wasm64 parity (`parity.py`)

A parity export writes N u64 results through a pointer and returns 0; `parity.wasm_u64s(wasm, export, n, args,
host="node"|"wasmtime")` runs it and `parity.compare(names, native, wasm)` prints the comparison. The scenes stay in
the consumer. `python -m ludens_wasm_rt.parity build/x.wasm export N [args...]` prints the values.

## Test

```
pixi run selftest
```

Builds the fixtures in `tests/` with the real driver and checks them under node, wasmtime and natively: hello kernel,
1e6-sample bit parity of `sinf` / `cosf` / `fmaf` / `fma` between wasm (node, wasmtime) and native, host.mjs and
re-entry, fnptr probe, both audits, the WASI host, and `--target native`. `pixi run test-devtools` checks what
Chromium's debugger sees of a line-tables build, `pixi run test-devtools-ext` what the DWARF extension sees (Debug info). `pixi run test-threads` checks the
`--threads` build on node Workers (see Threads); `pixi run test-unit` the checks that need no Mojo.

## Packaging

`pixi add --git https://github.com/Hundo1018/ludens-wasm-rt --rev <commit> --pypi ludens-wasm-rt` inside a wasm-only
feature. `conda.recipe/` builds a noarch package (`pixi run check-recipe`).
