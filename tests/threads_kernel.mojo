"""Fixture for test_threads.py: a --threads module run from several instances on one shared memory.

Each item allocates and frees a List (so concurrent instances meet in the runtime's allocator) and writes one
deterministic Float64; the result must not depend on how the items are split across instances."""
from std.ffi import external_call
from std.math import sin
from std.memory import alloc, Layout


@export
def threads_fill(base: UInt64, lo: Int64, hi: Int64) abi("C") -> Int64:
    """out[i] for i in [lo, hi), out at address base."""
    var out = Pointer[Float64, MutUnsafeUntrackedOrigin](unsafe_from_address=Int(base))
    for i in range(Int(lo), Int(hi)):
        var n = 16 + i % 48
        var xs = List[Float64](capacity=n)
        for k in range(n):
            xs.append(sin(Float64(i * 64 + k) * 0.001))
        var s = Float64(0)
        for r in range(50):
            for k in range(len(xs)):
                s = s * 0.999 + xs[k] * Float64(r)
        out.unsafe_offset(i)[] = s
    return 0


# ---- rt_parallel_for (the worker pool): the shape ludens-core's DISPATCH_HOST hands to a host parallel-for ----

comptime Opaque = type_of(alloc[NoneType](Layout[NoneType](length=1)).unsafe_leak())
comptime TaskFn = def(Opaque, Int64) thin abi("C") -> None


def _fill_one(base: UInt64, i: Int):
    var out = Pointer[Float64, MutUnsafeUntrackedOrigin](unsafe_from_address=Int(base))
    var n = 16 + i % 48
    var xs = List[Float64](capacity=n)
    for k in range(n):
        xs.append(sin(Float64(i * 64 + k) * 0.001))
    var s = Float64(0)
    for r in range(50):
        for k in range(len(xs)):
            s = s * 0.999 + xs[k] * Float64(r)
    out.unsafe_offset(i)[] = s


struct FillTask(Movable):
    var base: UInt64
    var block: Int
    var count: Int

    def __init__(out self, base: UInt64, block: Int, count: Int):
        self.base = base
        self.block = block
        self.count = count

    def run(self, j: Int):
        var lo = j * self.block
        var hi = min(lo + self.block, self.count)
        for i in range(lo, hi):
            _fill_one(self.base, i)


def _fill_trampoline(data: Opaque, j: Int64) abi("C"):
    data.unsafe_bitcast[FillTask]()[].run(Int(j))


@export
def threads_parallel_fill(base: UInt64, count: Int64, block: Int64) abi("C") -> Int64:
    """out[i] for i in [0, count), out at address base, in ceil(count / block) items handed to rt_parallel_for."""
    var task = FillTask(base, Int(block), Int(count))
    var items = (Int(count) + Int(block) - 1) // Int(block)
    var p = Pointer(to=task)
    external_call["rt_parallel_for", NoneType](
        Int64(items), _fill_trampoline, p.unsafe_bitcast[NoneType]().unsafe_origin_cast[MutUnsafeUntrackedOrigin]())
    # Mojo ends `task`'s lifetime at its last use, which is taking its address: without a use after the call its
    # stack slot is dead while the items read it (ludens-core's dispatch_for takes the task as `mut`, which keeps it).
    _ = task.count
    return 0


struct IotaTask(Movable):
    var base: UInt64

    def __init__(out self, base: UInt64):
        self.base = base

    def run(self, i: Int):
        var out = Pointer[Int64, MutUnsafeUntrackedOrigin](unsafe_from_address=Int(self.base))
        out.unsafe_offset(i)[] += Int64(i)


def _iota_trampoline(data: Opaque, i: Int64) abi("C"):
    data.unsafe_bitcast[IotaTask]()[].run(Int(i))


@export
def threads_small_jobs(base: UInt64, jobs: Int64, items: Int64) abi("C") -> Int64:
    """`jobs` calls of rt_parallel_for with `items` trivial items each (out[i] += i): the pool's cost per job."""
    var task = IotaTask(base)
    var p = Pointer(to=task)
    for _ in range(Int(jobs)):
        external_call["rt_parallel_for", NoneType](
            items, _iota_trampoline, p.unsafe_bitcast[NoneType]().unsafe_origin_cast[MutUnsafeUntrackedOrigin]())
    _ = task.base
    return 0
