#!/usr/bin/env python3
"""Retarget Mojo's host LLVM IR to wasm64 for an external LLVM (>= 23).

    python3 -I tools/wasm/retarget.py in.ll out.ll

Mojo 1.3.0 cannot emit WebAssembly itself, but `mojo build --emit llvm` IR built
for a baseline x86-64 CPU is close to target-neutral. This swaps the triple and
datalayout, strips the x86 target-cpu / target-features attributes, and stubs
the two x86 MXCSR intrinsics (an FTZ/DAZ guard in the stdlib). Method and
findings: ludens-core tools/wasm/poc (retarget.py, FINDINGS.md), 2026-11-01.

It also rewrites one argument form whose meaning differs between the two C ABIs. Mojo lowers a struct with a single
scalar in it (`Optional[Pointer[T, o]]`) as x86-64 SysV does: in a register, and once the six integer registers are
used up as `ptr byval({ ptr })`, 8 bytes on the stack. On wasm64 `byval` passes the address of a copy, while the C
function expects the scalar (the wasm C ABI passes a one-scalar struct as that scalar), so the seventh and later
such arguments arrived as wild pointers. `ScalarByval` passes the scalar.
"""

import re
import sys

DATALAYOUT = "e-m:e-p:64:64-p10:8:8-p20:8:8-i64:64-i128:128-n32:64-S128-ni:1:10:20"


ATTRS = r"(?: (?:noundef|nonnull|noalias|nocapture|readonly|captures\([^)]*\)|align \d+))*"
BYVAL = re.compile(rf"\bptr{ATTRS} byval\(")
OPERAND = re.compile(rf"{ATTRS}( [%@][\w.$-]+| [%@]\"[^\"]*\")?")
SCALAR = re.compile(r"ptr|i\d+|half|float|double")


def single_scalar(ty: str) -> str | None:
    """The scalar type an LLVM literal struct holds when it holds exactly one, else None (`{ { ptr } }` -> `ptr`)."""
    ty = ty.strip()
    while True:
        m = re.fullmatch(r"\{(.*)\}|\[1 x (.*)\]", ty)
        if not m:
            return ty if SCALAR.fullmatch(ty) else None
        ty = (m.group(1) or m.group(2) or "").strip()


class ScalarByval:
    """Rewrites `ptr byval(T)` to T's scalar, line by line, where T holds one scalar: declarations, calls (through a
    function pointer too) and definitions."""

    def __init__(self) -> None:
        self.count = 0
        self.renamed: list[str] = []  # in the current definition: parameters that now hold the scalar
        self.entry: list[str] = []  # stores to emit at the top of its first block

    def _split(self, line: str) -> tuple[str, list[tuple[str, str]]]:
        """`line` with the arguments rewritten, and (scalar type, operand) of each."""
        out, found, at = [], [], 0
        while start := BYVAL.search(line, at):
            i, j = start.span()
            depth, k = 1, j
            while depth:
                depth += {"(": 1, ")": -1}.get(line[k], 0)
                k += 1
            scalar = single_scalar(line[j:k - 1])
            if scalar is None:  # a real by-value struct: both ABIs pass a copy
                out.append(line[at:k])
                at = k
                continue
            m = OPERAND.match(line, k)
            op = (m.group(1) or "").strip()
            out.append(line[at:i] + scalar + (f" \0{len(found)}\0" if op else ""))
            found.append((scalar, op))
            at = m.end()
        out.append(line[at:])
        return "".join(out), found

    def feed(self, line: str) -> str:
        if line.startswith("}"):
            self.renamed = []
        for name in self.renamed:
            line = re.sub(re.escape(name) + r"(?![\w.$-])", f"%byval.{name[1:]}", line)
        if self.entry and line.startswith("  "):  # the first instruction of the entry block
            line, self.entry = "".join(self.entry) + self.feed_args(line), []
            return line
        return self.feed_args(line)

    def feed_args(self, line: str) -> str:
        if " byval(" not in line or line.startswith("@"):  # a string constant may hold the text
            return line
        if len(BYVAL.findall(line)) != line.count(" byval("):
            sys.exit(f"retarget: a byval argument this script does not read: {line.strip()[:300]}")
        new, found = self._split(line)
        self.count += len(found)
        if line.startswith("define"):
            for i, (ty, op) in enumerate(found):  # the parameter keeps its name; the body reads a copy in memory
                new = new.replace(f"\0{i}\0", op)
                self.entry.append(f"  %byval.{op[1:]} = alloca {ty}, align 8\n  store {ty} {op}, ptr %byval.{op[1:]}, align 8\n")
                self.renamed.append(op)
            return new
        loads = ""
        for i, (ty, op) in enumerate(found):
            if op:
                name = f"%byval.arg.{self.count}.{i}"
                loads += f"  {name} = load {ty}, ptr {op}, align 1\n"
                new = new.replace(f"\0{i}\0", name)
        return loads + new


def main() -> int:
    src, dst = sys.argv[1], sys.argv[2]
    stubbed = 0
    byval = ScalarByval()
    with open(src) as fi, open(dst, "w") as fo:
        for line in fi:
            if line.startswith("target datalayout"):
                line = f'target datalayout = "{DATALAYOUT}"\n'
            elif line.startswith("target triple"):
                line = 'target triple = "wasm64-unknown-unknown"\n'
            elif line.startswith("attributes #"):
                line = re.sub(r'"target-(cpu|features)"="[^"]*"', "", line)
                line = re.sub(r"\{\s*\}", '{ "wasm-retargeted" }', line)
            m = re.match(r"\s*call void @llvm\.x86\.sse\.stmxcsr\(ptr (%\S+)\)", line)
            if m:
                line = f"  store i32 8064, ptr {m.group(1)}, align 4\n"  # default MXCSR
                stubbed += 1
            if "@llvm.x86.sse.ldmxcsr" in line or line.startswith("declare void @llvm.x86.sse.stmxcsr"):
                stubbed += 1
                continue
            fo.write(byval.feed(line))
    print(f"retarget: wasm64, {stubbed} x86 MXCSR sites stubbed, {byval.count} one-scalar byval arguments passed as the scalar",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
