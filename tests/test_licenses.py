#!/usr/bin/env python3
"""Every vendored file under ludens_wasm_rt/libc/ has its license file, and the package data ships them (THIRD_PARTY.md).

    python3 tests/test_licenses.py      (part of `pixi run test-unit`)"""
import sys
import tomllib
from fnmatch import fnmatch
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "ludens_wasm_rt"
LIBC = PKG / "libc"
# directory (relative to libc/) -> the license file that covers every file under it
COVER = [
    ("sysroot/include/emscripten", "sysroot/LICENSE.emscripten", "Emscripten"),
    ("sysroot/include/wasi", "sysroot/LICENSE.wasi-libc", "Permission is hereby granted"),
    ("sysroot/include", "musl/COPYRIGHT", "musl as a whole is licensed"),
    ("musl", "musl/COPYRIGHT", "musl as a whole is licensed"),
]


def main() -> int:
    fails = []
    for _, lic, marker in COVER:
        p = LIBC / lic
        if not p.is_file() or marker not in p.read_text(encoding="utf-8"):
            fails.append(f"{lic}: missing or lacks {marker!r}")
    files = [f for f in LIBC.rglob("*") if f.is_file()]
    uncovered = [f for f in files if not any(f.relative_to(LIBC).as_posix().startswith(d + "/") or
                                             f.relative_to(LIBC).as_posix() == lic for d, lic, _ in COVER)
                 and f.name not in ("LICENSE.emscripten", "LICENSE.wasi-libc")]
    fails += [f"{f.relative_to(ROOT)}: no license covers it (add a row to COVER and THIRD_PARTY.md)" for f in uncovered]
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    globs = data["tool"]["setuptools"]["package-data"]["ludens_wasm_rt"]
    for _, lic, _ in COVER:
        rel = f"libc/{lic}"
        if not any(fnmatch(rel, g) for g in globs):
            fails.append(f"package data does not ship {rel}")
    recipe = (ROOT / "conda.recipe/recipe.yaml").read_text(encoding="utf-8")
    for _, lic, _ in COVER:
        if f"ludens_wasm_rt/libc/{lic}" not in recipe:
            fails.append(f"conda.recipe license_file lacks {lic}")
    sys.path.insert(0, str(ROOT))
    import ludens_wasm_rt
    if not ludens_wasm_rt.MUSL_COPYRIGHT.is_file():
        fails.append("ludens_wasm_rt.MUSL_COPYRIGHT does not exist")
    print(f"test_licenses: {len(files)} vendored files,", "; ".join(fails) if fails else "all covered, all shipped")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
