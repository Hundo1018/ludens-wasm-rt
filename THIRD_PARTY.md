# Third-party code in ludens-wasm-rt

This repository's own code is Apache-2.0 (`LICENSE`). It vendors the files below; each keeps its own license, and the
license file travels with the files in the repository, the Python package and the conda package.

| Files | From | License | License file |
|---|---|---|---|
| `ludens_wasm_rt/libc/musl/` (math, string, ctype sources and headers) | musl 1.2 as vendored by Emscripten 4.0.9 | MIT, with the Sun / FreeBSD notices listed in the file | `ludens_wasm_rt/libc/musl/COPYRIGHT` |
| `ludens_wasm_rt/libc/sysroot/include/` (libc headers) | Emscripten 4.0.9's generated sysroot (musl headers) | MIT | `ludens_wasm_rt/libc/musl/COPYRIGHT` |
| `ludens_wasm_rt/libc/sysroot/include/emscripten/` | Emscripten 4.0.9 | MIT or University of Illinois/NCSA | `ludens_wasm_rt/libc/sysroot/LICENSE.emscripten` |
| `ludens_wasm_rt/libc/sysroot/include/wasi/api.h` | wasi-libc (generated from the WASI witx files), shipped by Emscripten | Apache-2.0 WITH LLVM-exception, Apache-2.0 or MIT (used under MIT) | `ludens_wasm_rt/libc/sysroot/LICENSE.wasi-libc` |

## What a built module contains

Every module the driver builds has the musl sources in `MUSL` (`build_wasm.py`) compiled in, so a program or site
that ships a module must carry musl's notice: `ludens_wasm_rt.MUSL_COPYRIGHT` is the path of that file. `runtime.c`
is this repository's code (Apache-2.0); the Emscripten and WASI headers declare types and macros only.

ludens-engine's `scripts/third_party.py` writes these notices, with those of the other components, into
`THIRD_PARTY_NOTICES.txt` of every web and Android build.

`tests/test_licenses.py` (part of `pixi run test-unit`) fails when a vendored directory has no license file or the
package data leaves one out.
