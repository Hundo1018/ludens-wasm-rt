# AGENTS.md

Instructions for an agent (or a person) working on ludens-wasm-rt: the build driver and runtime that turn a Mojo
package into one wasm64 module. `CLAUDE.md` only imports this file. `README.md` is the full reference (one file, every
section is an interface); this page says where to look.

## Where things are

| Need | README section | Code |
|---|---|---|
| Build a module, compiler flags, the LLVM pipeline | "Build" | `ludens_wasm_rt/build_wasm.py`, `ludens_wasm_rt/retarget.py` |
| A library's manifest (imports, C sources, exports) | "wasm.toml" | `ludens_wasm_rt/wasm_toml.py` |
| libc subset and Mojo runtime stubs | "Runtime and libc" | `ludens_wasm_rt/runtime.c`, `ludens_wasm_rt/libc/` |
| Checks every build runs (declares, signatures) | "Gates" | `ludens_wasm_rt/audit.py` |
| Run a module in JS / Python | "JS host", "Python host" | `ludens_wasm_rt/host.mjs`, `ludens_wasm_rt/wasmtime_host.py` |
| Native against wasm64 numbers | "Native-vs-wasm64 parity" | `ludens_wasm_rt/parity.py` |
| Binaryen wasm-opt: flag and how to measure it | "wasm-opt" | `--wasm-opt` in `build_wasm.py`, `ludens_wasm_rt/wasm_opt_eval.py` |
| Shared memory and threads, the worker pool | "Threads", "Worker pool" | `--threads` in `build_wasm.py`, `rt_parallel_for` in `runtime.c`, `host.mjs`, `threads_worker.mjs` |
| DWARF line tables, comparing two builds, what Chromium and the DWARF extension see | "Debug info" | `--debug` in `build_wasm.py`, `ludens_wasm_rt/moddiff.py`, `tests/test_devtools_dwarf.py`, `tests/test_devtools_extension.py` |

## Rules

- This repo imports and knows no consumer (ludens-core, ludens-engine, wgpu-mojo, miniaudio-mojo). A change a consumer
  needs is a general option here, named for what it does.
- Only wasm64. Bit-identity with the native x86-64 build matters more than speed: relaxed-simd stays off (FMA
  contraction changes results), the Mojo flag is `--target-cpu x86-64` (no FMA).
- The toolchain is pinned in `pixi.toml` (LLVM 23.1.7: `clang`, `llc`, `opt`, `wasm-ld`, `llvm-nm` share one major
  version). A pin change reruns every test.
- Every Sunday `.github/workflows/mojo-dev.yml` runs the tests on Mojo's development version and keeps the result in the
  issue labelled `mojo-dev`; it blocks nothing.
- Tests: `pixi run test-unit`, `pixi run selftest`, `pixi run test-threads` (CI runs the three). Report measured sizes
  and hashes, not "works".
- Commits: Conventional Commits (`feat(build): ...`, `fix(host): ...`). Branches: `feature/<issue>-<topic>`.

Game developers do not start here: ludens-engine's `AGENTS.md` covers making a game; this repo is its build tool.
