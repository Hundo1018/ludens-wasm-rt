"""One-pointer structs (`Optional[Pointer]`) past the sixth integer argument (README "Retarget"): a direct C call, a call
through a function pointer and an exported function that C calls. Native and wasm64 must print the same lines."""
from std.ffi import external_call

comptime P = Ptr[NoneType]
comptime Ptr[T: AnyType] = Optional[Pointer[T, MutUnsafeUntrackedOrigin]]

comptime FillFn = def(P, P, P, P, P, P, P, P, P, P) thin abi("C") -> Int32


def _at[T: AnyType, o: MutOrigin, //](ref[o] v: T) -> Ptr[NoneType]:
    return Pointer[NoneType, MutUnsafeUntrackedOrigin](unsafe_from_address=Int(Pointer(to=v)))


@export
def byval_exported(
    a: Int64, b: Int64, c: Int64, d: Int64, e: Int64, f: Int64, x: Ptr[Int32], y: Ptr[Int32], z: Ptr[Float32]
) abi("C") -> Int32:
    var r = Int32(a + b + c + d + e + f)
    if x:
        r += x.value()[]
    if y:
        r += y.value()[]
    if z:
        r += 1000
    return r


@export
def byval_probe() abi("C") -> Int32:
    var v = List[Int32](length=8, fill=-1)
    var w = Int64(-1)
    var j = Int32(-1)
    for skip in range(-1, 10):  # -1: no NULL; k: argument k is NULL
        for i in range(8):
            v[i] = -1
        w = -1
        j = -1
        var p = List[Ptr[NoneType]]()
        for i in range(8):
            p.append(_at(v[i]))
        p.append(_at(w))
        p.append(_at(j))
        if skip >= 0:
            p[skip] = None
        var nulls = external_call["byval_fill", Int32](p[0], p[1], p[2], p[3], p[4], p[5], p[6], p[7], p[8], p[9])
        var again = external_call["byval_fill_ptr", FillFn]()(p[0], p[1], p[2], p[3], p[4], p[5], p[6], p[7], p[8], p[9])
        if again != nulls:
            print("through a function pointer:", again, "NULL arguments instead of", nulls)
        print("fill", skip, nulls, v[0], v[5], v[6], v[7], w, j)
    print("exported", external_call["byval_call_exported", Int32]())
    return 0


def main():
    _ = byval_probe()
