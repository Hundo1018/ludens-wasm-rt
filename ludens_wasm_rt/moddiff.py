"""Compare two wasm modules section by section and by function name.

    python -m ludens_wasm_rt.moddiff a.wasm b.wasm [--names N]

Prints each section's size in both modules and whether the bytes are equal (custom sections by name; `.debug_*`
sections are listed once as a total), then the functions present in only one of them (by the `name` section, counted
with multiplicity). Exit status 0 when the code (10) and type (1) sections are byte-identical, 1 otherwise.

Written to check what `build_wasm --debug line-tables` changes against a build without it (README "Debug info").
"""

from __future__ import annotations

import argparse
import collections
import sys
from pathlib import Path

from ludens_wasm_rt import wasmbin

SECTION_NAMES = {1: "type", 2: "import", 3: "function", 4: "table", 5: "memory", 6: "global", 7: "export",
                 8: "start", 9: "element", 10: "code", 11: "data", 12: "datacount", 13: "tag"}


def _by_key(data: bytes) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for sec, name, payload in wasmbin.sections(data):
        key = name if sec == 0 else SECTION_NAMES.get(sec, str(sec))
        if key.startswith(".debug_"):
            out[".debug_*"] = out.get(".debug_*", b"") + payload
        else:
            out[key] = payload
    return out


def compare(a: bytes, b: bytes) -> dict:
    """{"sections": [(key, len_a, len_b, equal)], "only_a": Counter, "only_b": Counter, "functions": (n_a, n_b),
    "code_identical": bool}."""
    sa, sb = _by_key(a), _by_key(b)
    order = list(sa) + [k for k in sb if k not in sa]
    rows = [(k, len(sa.get(k, b"")), len(sb.get(k, b"")), sa.get(k) == sb.get(k)) for k in order]
    na, nb = wasmbin.function_names(a), wasmbin.function_names(b)
    ca, cb = collections.Counter(na.values()), collections.Counter(nb.values())
    return {"sections": rows, "only_a": ca - cb, "only_b": cb - ca, "functions": (len(na), len(nb)),
            "code_identical": sa.get("code") == sb.get("code") and sa.get("type") == sb.get("type")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--names", type=int, default=20, metavar="N", help="list at most N differing functions per side")
    args = ap.parse_args(argv)
    r = compare(Path(args.a).read_bytes(), Path(args.b).read_bytes())
    print(f"{'section':<20} {'a':>10} {'b':>10}  equal")
    for key, la, lb, eq in r["sections"]:
        print(f"{key:<20} {la:>10,} {lb:>10,}  {'yes' if eq else 'no'}")
    print(f"named functions: a {r['functions'][0]:,}, b {r['functions'][1]:,}")
    for side in ("only_a", "only_b"):
        items = sorted(r[side].elements())
        for name in items[:args.names]:
            print(f"  {side}: {name[:200]}")
        if len(items) > args.names:
            print(f"  {side}: ... {len(items) - args.names} more")
    print("code and type sections: " + ("byte-identical" if r["code_identical"] else "differ"))
    return 0 if r["code_identical"] else 1


if __name__ == "__main__":
    sys.exit(main())
