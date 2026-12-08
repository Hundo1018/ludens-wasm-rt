"""Measure Binaryen `wasm-opt` levels on a built module: size, speed, and whether results stay bit-identical (#12).

    python -m ludens_wasm_rt.wasm_opt_eval in.wasm --run 'python3 runs.py bench {wasm}' [--levels O1,O2,O3,O4,Os,Oz]
        [--reps 3] [--out build/wasm_opt] [--wasm-opt CMD]

For the unoptimized module and each level, `wasm-opt -<level>` writes <out>/<stem>.<level>.wasm, then the --run command
(split like a shell command, `{wasm}` replaced by the module's path) runs --reps times. Its last stdout line must be
JSON `{"check": {...}, "time": {...}}`: `check` holds results that must be equal to the unoptimized module's (world
hashes, PCM hashes), `time` holds numbers to compare (lower is better). Prints one markdown table: bytes, code-section
bytes, check equal or not (and which keys differ), each time as the median of the runs and its ratio to the base.
Exit status 1 when any level changes a check value.

`wasm-opt` is `--wasm-opt CMD`, else LUDENS_WASM_OPT, else `wasm-opt` on PATH; e.g. `--wasm-opt 'pixi exec -s binaryen
wasm-opt'` without adding binaryen to an environment.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import statistics
import subprocess
import sys
from pathlib import Path

from ludens_wasm_rt import wasmbin


def code_bytes(data: bytes) -> int:
    return next((len(p) for sec, _, p in wasmbin.sections(data) if sec == 10), 0)


def optimize(wasm_opt: list[str], src: Path, dst: Path, level: str, extra: list[str]) -> None:
    proc = subprocess.run([*wasm_opt, f"-{level}", *extra, str(src), "-o", str(dst)], capture_output=True, text=True,
                          check=False)
    if proc.returncode:
        sys.exit(f"wasm_opt_eval: wasm-opt -{level} failed:\n{(proc.stdout + proc.stderr)[-3000:]}")


def run_once(cmd: str, wasm: Path) -> dict:
    argv = [a.replace("{wasm}", str(wasm)) for a in shlex.split(cmd)]
    proc = subprocess.run(argv, capture_output=True, text=True, check=False)
    lines = proc.stdout.strip().splitlines()
    if proc.returncode or not lines:
        sys.exit(f"wasm_opt_eval: run failed on {wasm} (exit {proc.returncode}):\n{(proc.stdout + proc.stderr)[-3000:]}")
    return json.loads(lines[-1])


def measure(cmd: str, wasm: Path, reps: int) -> tuple[dict, dict, bool]:
    """(check of the first run, median of each time, whether every run gave the same check)."""
    runs = [run_once(cmd, wasm) for _ in range(reps)]
    stable = all(r["check"] == runs[0]["check"] for r in runs)
    times = {k: statistics.median(r["time"][k] for r in runs) for k in runs[0].get("time", {})}
    return runs[0]["check"], times, stable


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("wasm")
    ap.add_argument("--run", required=True, help="command whose last stdout line is the JSON result; {wasm} = module")
    ap.add_argument("--levels", default="O1,O2,O3,O4,Os,Oz")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--out", default=None, help="directory for the optimized modules (default: next to the input)")
    ap.add_argument("--wasm-opt", default=os.environ.get("LUDENS_WASM_OPT", "wasm-opt"), metavar="CMD")
    ap.add_argument("--keep-names", action="store_true", help="pass -g so the name section survives")
    args = ap.parse_args(argv)

    src = Path(args.wasm).resolve()
    out = Path(args.out).resolve() if args.out else src.parent
    out.mkdir(parents=True, exist_ok=True)
    wasm_opt = shlex.split(args.wasm_opt)
    extra = ["-g"] if args.keep_names else []
    version = subprocess.run([*wasm_opt, "--version"], capture_output=True, text=True, check=False).stdout.strip()

    base_check, base_time, base_stable = measure(args.run, src, args.reps)
    rows = [("none", src.stat().st_size, code_bytes(src.read_bytes()), "base" + ("" if base_stable else " (unstable)"),
             base_time)]
    changed = False
    for level in [lv.strip() for lv in args.levels.split(",") if lv.strip()]:
        dst = out / f"{src.stem}.{level}.wasm"
        optimize(wasm_opt, src, dst, level, extra)
        check, times, stable = measure(args.run, dst, args.reps)
        diff = sorted(k for k in set(base_check) | set(check) if base_check.get(k) != check.get(k))
        changed |= bool(diff)
        verdict = "yes" if not diff else "NO: " + ", ".join(diff)
        if not stable:
            verdict += " (unstable)"
        rows.append((level, dst.stat().st_size, code_bytes(dst.read_bytes()), verdict, times))

    keys = list(base_time)
    print(f"{src.name}, {version or ' '.join(wasm_opt)}, median of {args.reps} runs")
    print("| level | bytes | code bytes | check equal |" + "".join(f" {k} |" for k in keys))
    print("|---|---:|---:|---|" + "---:|" * len(keys))
    for level, size, code, verdict, times in rows:
        cells = []
        for k in keys:
            t = times.get(k)
            cells.append("" if t is None else f"{t:.3f}" + ("" if level == "none" or not base_time[k] else
                                                             f" ({t / base_time[k]:.2f}x)"))
        print(f"| {level} | {size:,} | {code:,} | {verdict} |" + "".join(f" {c} |" for c in cells))
    return 1 if changed else 0


if __name__ == "__main__":
    sys.exit(main())
