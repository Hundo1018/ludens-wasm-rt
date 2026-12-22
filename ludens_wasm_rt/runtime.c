/* Freestanding runtime for the wasm64 build (tools/wasm/build_wasm.py).
 *
 * Supplies what Mojo-emitted IR and the miniaudio C code import, with no libc:
 *   - the Mojo runtime: KGEN_CompilerRT_AlignedAlloc/Free, diagnostics, thread
 *     counts (one thread; AsyncRT traps, nothing here starts work items);
 *   - rt_parallel_for: a parallel-for over a worker pool of instances on the shared memory
 *     (--threads), or a plain loop (default build); see "worker pool" below;
 *   - C malloc / calloc / realloc / free on the same allocator;
 *   - stdio for a module with no files: fopen fails (miniaudio then reports
 *     MA_DOES_NOT_EXIST), output goes to the host's `host_write` import;
 *   - assert, errno, a minimal vsnprintf (log text only), wide-string stubs.
 * Math and string functions come from musl (compiled from emscripten's copy).
 *
 * Allocator after ludens-core's tools/wasm/poc/shim.c: power-of-two size
 * classes over memory.grow, every block 64-byte aligned, the class stored in the
 * 64 bytes before the payload. O(1) alloc / free; memory is never returned. */

typedef unsigned long size_t;
typedef long ssize_t;
typedef __builtin_va_list va_list;

#define IMPORT(name) __attribute__((import_module("env"), import_name(name)))
#define EXPORT(name) __attribute__((export_name(name)))

/* Host interface. `host_*` is the reserved import prefix: JS host.mjs supplies it, or with
 * -DWRT_HOST_WASI (build_wasm --host wasi) these are implemented here on WASI preview 1. */
#ifdef WRT_HOST_WASI
typedef struct { const void* buf; unsigned int len; } wasi_ciovec;  /* wasm32 ABI layout in wasi */
#define WASI(name) __attribute__((import_module("wasi_snapshot_preview1"), import_name(name)))
/* WASI preview 1 pointers are 32-bit even in a wasm64 module's host view; wasmtime's memory64
 * support takes i64 addresses only through its own wasi-libc build, so the module stages the
 * iovec in the low 4 GiB-addressable static area and passes 32-bit offsets. */
WASI("fd_write") int wasi_fd_write(int fd, unsigned int iovs, unsigned int iovs_len, unsigned int nwritten);
WASI("clock_time_get") int wasi_clock_time_get(int id, unsigned long long precision, unsigned int out);
static unsigned int wasi_scratch[4];
void host_write(int fd, const void* p, size_t n) {
    wasi_scratch[0] = (unsigned int)(size_t)p;
    wasi_scratch[1] = (unsigned int)n;
    wasi_fd_write(fd, (unsigned int)(size_t)&wasi_scratch[0], 1, (unsigned int)(size_t)&wasi_scratch[2]);
}
unsigned long long host_now_ns(void) {
    unsigned long long t = 0;
    wasi_clock_time_get(1, 1, (unsigned int)(size_t)&t);
    return t;
}
#else
IMPORT("host_write") void host_write(int fd, const void* p, size_t n);
IMPORT("host_now_ns") unsigned long long host_now_ns(void);
#endif

/* ---- allocator ---- */


extern unsigned char __heap_base;
static size_t heap_top;
static size_t live_bytes, peak_bytes;

static void* bump(size_t n) {
    size_t cur;
    if (!heap_top) heap_top = (size_t)&__heap_base;
    cur = __builtin_wasm_memory_size(0) * 65536UL;
    if (heap_top + n > cur) {
        size_t pages = (heap_top + n - cur + 65535) / 65536;
        if (__builtin_wasm_memory_grow(0, pages) == (size_t)-1) __builtin_trap();
    }
    void* p = (void*)heap_top;
    heap_top += n;
    return p;
}

typedef struct Hdr { size_t cls; struct Hdr* next; } Hdr;
static Hdr* bins[48];

/* A threads build (-matomics, shared memory) can call the allocator from several instances at once. Instances
   outside the worker pool share the bins above behind one spin lock. A pool Worker (rt_worker_run) has its own bins
   and its own chunk of the heap, found through `rt_slot`, a wasm global (one per instance; clang puts an
   address_space(1) variable in a wasm global): it takes the lock only to cut a new chunk. A block freed on a Worker
   goes to that Worker's bins whoever allocated it; memory is never returned, as before. Without atomics the lock is
   empty and there are no Worker bins. */
#if defined(__wasm_atomics__)
static int rt_lock;
static long long rt_lock_taken;
static void rt_acquire(void) {
    while (__atomic_exchange_n(&rt_lock, 1, __ATOMIC_ACQUIRE)) {
        while (__atomic_load_n(&rt_lock, __ATOMIC_RELAXED)) {}
    }
    rt_lock_taken++;
}
static void rt_release(void) { __atomic_store_n(&rt_lock, 0, __ATOMIC_RELEASE); }
#define RT_SLOTS 64
#define RT_CHUNK ((size_t)1 << 20)
static int __attribute__((address_space(1))) rt_slot;  /* 0: the shared bins; 1..RT_SLOTS-1: a pool Worker's */
typedef struct { Hdr* bins[48]; size_t cur, end; long long live, peak; char pad[64]; } SlotHeap;
static SlotHeap slot_heaps[RT_SLOTS];
static int rt_slots_used;

static void* slot_alloc(SlotHeap* sh, size_t size) {
    int c = 4;
    while (((size_t)1 << c) < size) c++;
    size_t sz = (size_t)1 << c;
    Hdr* h = sh->bins[c];
    if (h) {
        sh->bins[c] = h->next;
    } else {
        size_t payload = (sh->cur + 64 + 63) & ~(size_t)63;
        if (!sh->cur || payload + sz > sh->end) {
            size_t want = sz + 128 > RT_CHUNK ? sz + 128 : RT_CHUNK;
            rt_acquire();
            sh->cur = (size_t)bump(want);
            rt_release();
            sh->end = sh->cur + want;
            payload = (sh->cur + 64 + 63) & ~(size_t)63;
        }
        sh->cur = payload + sz;
        h = (Hdr*)payload - 1;
    }
    h->cls = (size_t)c;
    sh->live += (long long)sz;
    if (sh->live > sh->peak) sh->peak = sh->live;
    return h + 1;
}

static void slot_free(SlotHeap* sh, void* p) {
    Hdr* h = (Hdr*)p - 1;
    sh->live -= (long long)1 << h->cls;
    h->next = sh->bins[h->cls];
    sh->bins[h->cls] = h;
}
#else
static void rt_acquire(void) {}
static void rt_release(void) {}
#endif

static void* block_alloc(size_t size) {
#if defined(__wasm_atomics__)
    if (rt_slot) return slot_alloc(&slot_heaps[rt_slot], size);
#endif
    rt_acquire();
    int c = 4;
    while (((size_t)1 << c) < size) c++;
    size_t sz = (size_t)1 << c;
    Hdr* h = bins[c];
    if (h) {
        bins[c] = h->next;
    } else {
        size_t base = (size_t)bump(0);
        size_t payload = (base + 64 + 63) & ~(size_t)63;
        bump(payload + sz - base);
        h = (Hdr*)payload - 1;
    }
    h->cls = (size_t)c;
    live_bytes += sz;
    if (live_bytes > peak_bytes) peak_bytes = live_bytes;
    rt_release();
    return h + 1;
}

static void block_free(void* p) {
    if (!p) return;
#if defined(__wasm_atomics__)
    if (rt_slot) { slot_free(&slot_heaps[rt_slot], p); return; }
#endif
    rt_acquire();
    Hdr* h = (Hdr*)p - 1;
    live_bytes -= (size_t)1 << h->cls;
    h->next = bins[h->cls];
    bins[h->cls] = h;
    rt_release();
}

static size_t block_size(void* p) { return (size_t)1 << (((Hdr*)p - 1)->cls); }

/* Alignment above 64 (a Mojo SIMD[DType.float64, 16] field asks for 128): a block of size + align, the payload at the
 * first align-aligned address at least 64 bytes into it, and a header before the payload whose cls is OVER_ALIGNED and
 * whose next is the block. A block is 64-aligned and align is a power of two above 64, so that address lies 64..align
 * bytes in and size bytes still fit. The alignment must be a power of two (as for aligned_alloc); anything else traps. */
#define OVER_ALIGNED ((size_t)-1)
void* KGEN_CompilerRT_AlignedAlloc(size_t align, size_t size) {
    if (align <= 64) return block_alloc(size);
    if (align & (align - 1)) __builtin_trap();
    if (size > (size_t)-1 - align) __builtin_trap();
    size_t raw = (size_t)block_alloc(size + align);
    size_t payload = (raw + align) & ~(align - 1);
    Hdr* h = (Hdr*)payload - 1;
    h->cls = OVER_ALIGNED;
    h->next = (Hdr*)raw;
    return (void*)payload;
}
void KGEN_CompilerRT_AlignedFree(void* p) {
    if (p && ((Hdr*)p - 1)->cls == OVER_ALIGNED) p = ((Hdr*)p - 1)->next;
    block_free(p);
}

/* JS side (host.mjs str_in) puts strings into memory through these. */
EXPORT("mw_alloc") void* mw_alloc(size_t size, size_t align) { return KGEN_CompilerRT_AlignedAlloc(align ? align : 1, size ? size : 1); }
EXPORT("mw_free") void mw_free(void* p) { KGEN_CompilerRT_AlignedFree(p); }

void* memcpy(void* dst, const void* src, size_t n);
void* memset(void* dst, int c, size_t n);

void* malloc(size_t n) { return block_alloc(n ? n : 1); }
void free(void* p) { block_free(p); }
void* calloc(size_t count, size_t size) {
    /* count * size must not wrap: a wrapped product would hand back a small block for a large request. */
    if (size && count > (size_t)-1 / size) return 0;
    size_t n = count * size;
    void* p = block_alloc(n ? n : 1);
    memset(p, 0, n);
    return p;
}
void* realloc(void* p, size_t n) {
    if (!p) return malloc(n);
    if (n == 0) { block_free(p); return 0; }
    size_t have = block_size(p);
    if (n <= have) return p;
    void* q = block_alloc(n);
    memcpy(q, p, have);
    block_free(p);
    return q;
}

/* Bytes in blocks handed out and not freed. In a threads build a Worker's blocks count in its own slot (a block freed
   on another thread than the one that allocated it moves the count between slots; the sum is right), and the peak is
   the sum of each slot's peak, an upper bound of the true peak. */
#if defined(__wasm_atomics__)
EXPORT("rt_live_bytes") size_t rt_live_bytes(void) {
    long long n = (long long)live_bytes;
    for (int i = 1; i < RT_SLOTS; i++) n += __atomic_load_n(&slot_heaps[i].live, __ATOMIC_RELAXED);
    return (size_t)n;
}
EXPORT("rt_peak_bytes") size_t rt_peak_bytes(void) {
    long long n = (long long)peak_bytes;
    for (int i = 1; i < RT_SLOTS; i++) n += __atomic_load_n(&slot_heaps[i].peak, __ATOMIC_RELAXED);
    return (size_t)n;
}
/* How many times an instance took the allocator's lock (shared bins, or a Worker cutting a chunk). */
EXPORT("rt_lock_count") long long rt_lock_count(void) { return __atomic_load_n(&rt_lock_taken, __ATOMIC_RELAXED); }
#else
EXPORT("rt_live_bytes") size_t rt_live_bytes(void) { return live_bytes; }
EXPORT("rt_peak_bytes") size_t rt_peak_bytes(void) { return peak_bytes; }
EXPORT("rt_lock_count") long long rt_lock_count(void) { return 0; }
#endif

/* ---- Mojo runtime: diagnostics and threads ---- */

size_t strlen(const char* s);

int KGEN_CompilerRT_fprintf(void* f, const char* fmt, ...) {
    size_t n = strlen(fmt);
    host_write(2, fmt, n);
    return (int)n;
}
long long KGEN_CompilerRT_GetStackTrace(void* p, long long n) { return 0; }
long long KGEN_CompilerRT_TracyIsEnabled(void) { return 0; }
long long KGEN_CompilerRT_TracyZoneBegin(void* s, long long n, int c) { return 0; }
void KGEN_CompilerRT_TracyZoneEnd(long long z) {}
long long KGEN_CompilerRT_NumPhysicalCores(void) { return 1; }
int KGEN_CompilerRT_AsyncRT_ParallelismLevel(void) { return 1; }

/* No device runtime on wasm: reaching any of these is a bug in the caller. */
long long AsyncRT_DeviceContext_create(void* a, void* b, int c) { __builtin_trap(); }
void AsyncRT_DeviceContext_deviceApi(void* a, long long b) { __builtin_trap(); }
long long AsyncRT_DeviceContext_enqueueHostFunctionRange(long long a, void* b, void* c, void* d, long long e) { __builtin_trap(); }
long long AsyncRT_DeviceContext_getAttribute(void* a, long long b, int c) { __builtin_trap(); }
void AsyncRT_DeviceContext_release(long long a) { __builtin_trap(); }
void AsyncRT_DeviceContext_strfree(long long a) { __builtin_trap(); }
long long AsyncRT_DeviceContext_synchronize(long long a) { __builtin_trap(); }
void AsyncRT_DeviceContext_retain(long long a) { __builtin_trap(); }

/* ---- worker pool: rt_parallel_for over instances that share the memory (--threads) ----
 *
 * The module starts no threads. The host runs N more instances of it on the shared memory (one per Worker, each with
 * its own __stack_pointer), and each calls rt_worker_run(), which returns only after rt_pool_stop(). The main
 * instance calls rt_pool_start(N) first; rt_parallel_for uses the pool once all N workers are inside rt_worker_run
 * (rt_pool_ready() == N) and otherwise runs the items itself, in order. So does the default build, which has no
 * pool: a host without SharedArrayBuffer gets a serial loop, not a trap.
 *
 * One job at a time. rt_parallel_for(n, task, data) calls task(data, i) once for every i in [0, n): the caller and
 * the workers take items with an atomic counter, so the order and the thread an item runs on vary; items must write
 * disjoint memory (ludens-core's Dispatch contract). The caller returns after every worker has finished the job,
 * so the job's slots are reused only when no worker reads them. A call from inside a task (nested), from a worker,
 * or while another instance runs a job runs serially on its own thread.
 *
 * Waiting: workers spin RT_SPIN times, then memory.atomic.wait on the job counter. The caller never waits with
 * memory.atomic.wait (a browser main thread may not): it takes items, then spins until the workers are done. */
typedef void (*rt_task_fn)(void* data, long long i);

static void rt_serial_for(long long n, rt_task_fn task, void* data) {
    for (long long i = 0; i < n; i++) task(data, i);
}

#if defined(__wasm_atomics__)
#define RT_SPIN 20000
static struct {
    int gen;              /* bumped once per job; workers wait on it */
    int expected;         /* rt_pool_start(N) */
    int ready;            /* workers inside rt_worker_run */
    int quit;
    int busy;             /* a job is running */
    int finished;         /* workers that have left the current job */
    long long n;
    rt_task_fn task;
    void* data;
    long long next;       /* next item to take */
    long long jobs;       /* jobs run on the pool (for tests and stats) */
} pool;

static void rt_take_items(long long n, rt_task_fn task, void* data) {
    for (;;) {
        long long i = __atomic_fetch_add(&pool.next, 1, __ATOMIC_RELAXED);
        if (i >= n) return;
        task(data, i);
    }
}

static void rt_take_slot(void) {
    if (!rt_slot) {  /* this instance's own bins from now on; past RT_SLOTS - 1 it keeps the shared ones */
        int s = __atomic_add_fetch(&rt_slots_used, 1, __ATOMIC_SEQ_CST);
        if (s < RT_SLOTS) rt_slot = s;
    }
}

EXPORT("rt_pool_start") void rt_pool_start(int workers) {
    rt_take_slot();  /* the calling instance runs items too */
    __atomic_store_n(&pool.quit, 0, __ATOMIC_SEQ_CST);
    __atomic_store_n(&pool.expected, workers > 0 ? workers : 0, __ATOMIC_SEQ_CST);
}

EXPORT("rt_pool_ready") int rt_pool_ready(void) { return __atomic_load_n(&pool.ready, __ATOMIC_SEQ_CST); }
EXPORT("rt_pool_jobs") long long rt_pool_jobs(void) { return __atomic_load_n(&pool.jobs, __ATOMIC_SEQ_CST); }

EXPORT("rt_worker_run") int rt_worker_run(void) {
    rt_take_slot();
    int seen = __atomic_load_n(&pool.gen, __ATOMIC_ACQUIRE);  /* read before counting in: see rt_parallel_for */
    __atomic_fetch_add(&pool.ready, 1, __ATOMIC_SEQ_CST);
    for (;;) {
        int g;
        int spins = 0;
        while ((g = __atomic_load_n(&pool.gen, __ATOMIC_ACQUIRE)) == seen) {
            if (++spins < RT_SPIN) continue;
            __builtin_wasm_memory_atomic_wait32(&pool.gen, seen, -1);
        }
        seen = g;
        if (__atomic_load_n(&pool.quit, __ATOMIC_ACQUIRE)) {
            __atomic_fetch_sub(&pool.ready, 1, __ATOMIC_SEQ_CST);
            return 0;
        }
        rt_take_items(pool.n, pool.task, pool.data);
        __atomic_fetch_add(&pool.finished, 1, __ATOMIC_RELEASE);
    }
}

EXPORT("rt_pool_stop") void rt_pool_stop(void) {
    __atomic_store_n(&pool.expected, 0, __ATOMIC_SEQ_CST);
    __atomic_store_n(&pool.quit, 1, __ATOMIC_SEQ_CST);
    __atomic_fetch_add(&pool.gen, 1, __ATOMIC_SEQ_CST);
    __builtin_wasm_memory_atomic_notify(&pool.gen, -1);
}

EXPORT("rt_parallel_for") void rt_parallel_for(long long n, rt_task_fn task, void* data) {
    if (n <= 0) return;
    int workers = __atomic_load_n(&pool.expected, __ATOMIC_SEQ_CST);
    int free_ = 0;
    if (n == 1 || workers == 0 || __atomic_load_n(&pool.ready, __ATOMIC_SEQ_CST) != workers ||
        !__atomic_compare_exchange_n(&pool.busy, &free_, 1, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) {
        rt_serial_for(n, task, data);
        return;
    }
    /* Every worker counted in `ready` read `gen` before counting in, so each one sees this bump and finishes it. */
    pool.n = n;
    pool.task = task;
    pool.data = data;
    __atomic_store_n(&pool.next, 0, __ATOMIC_RELAXED);
    __atomic_store_n(&pool.finished, 0, __ATOMIC_RELAXED);
    __atomic_fetch_add(&pool.gen, 1, __ATOMIC_RELEASE);
    __builtin_wasm_memory_atomic_notify(&pool.gen, -1);
    rt_take_items(n, task, data);
    while (__atomic_load_n(&pool.finished, __ATOMIC_ACQUIRE) != workers) {}
    __atomic_fetch_add(&pool.jobs, 1, __ATOMIC_RELAXED);
    __atomic_store_n(&pool.busy, 0, __ATOMIC_RELEASE);
}
#else
EXPORT("rt_pool_start") void rt_pool_start(int workers) {}
EXPORT("rt_pool_ready") int rt_pool_ready(void) { return 0; }
EXPORT("rt_pool_jobs") long long rt_pool_jobs(void) { return 0; }
EXPORT("rt_worker_run") int rt_worker_run(void) { return -1; }  /* no shared memory: nothing to join */
EXPORT("rt_pool_stop") void rt_pool_stop(void) {}
EXPORT("rt_parallel_for") void rt_parallel_for(long long n, rt_task_fn task, void* data) { rt_serial_for(n, task, data); }
#endif

/* ---- stdio: no files ---- */

static int errno_value;
int* __errno_location(void) { return &errno_value; }
#define ENOENT 2

typedef struct FILE FILE;
ssize_t write(int fd, const void* p, size_t n) { host_write(fd, p, n); return (ssize_t)n; }
int dup(int fd) { return fd; }
FILE* fdopen(int fd, const char* mode) { return (FILE*)(size_t)(fd + 1); }
int fflush(FILE* f) { return 0; }
int fclose(FILE* f) { return 0; }
int close(int fd) { return 0; } // Mojo 1.3's print: closes the dup'ed descriptor when fdopen fails
FILE* fopen(const char* path, const char* mode) { errno_value = ENOENT; return 0; }
size_t fread(void* p, size_t size, size_t n, FILE* f) { return 0; }
size_t fwrite(const void* p, size_t size, size_t n, FILE* f) {
    size_t fd = (size_t)f - 1;
    if (fd == 1 || fd == 2) host_write((int)fd, p, size * n);
    return n;
}
int fseek(FILE* f, long off, int whence) { return -1; }
long ftell(FILE* f) { return -1; }
int feof(FILE* f) { return 1; }
int ferror(FILE* f) { return 1; }
int fileno(FILE* f) { return -1; }
struct stat;
int fstat(int fd, struct stat* st) { return -1; }

/* ---- --math host (experimental): sinf / cosf are host imports, not musl ---- */
#ifdef WRT_MATH_HOST
IMPORT("host_sinf") float host_sinf(float x);
IMPORT("host_cosf") float host_cosf(float x);
float sinf(float x) { return host_sinf(x); }
float cosf(float x) { return host_cosf(x); }
#endif

/* ---- wrt_sinf / wrt_cosf: the names libwasmrt_math.a exports natively, so one source calls the same
 * symbols on both targets and gets the same musl bits. */
float sinf(float x);
float cosf(float x);
float wrt_sinf(float x) { return sinf(x); }
float wrt_cosf(float x) { return cosf(x); }

/* ---- compiler-rt: 128-bit multiply (wasm64 lowers i128 `mul` to this libcall) ---- */

void __multi3(unsigned long long* r, unsigned long long al, unsigned long long ah,
              unsigned long long bl, unsigned long long bh) {
    unsigned long long a0 = al & 0xffffffffULL, a1 = al >> 32, b0 = bl & 0xffffffffULL, b1 = bl >> 32;
    unsigned long long p00 = a0 * b0, p01 = a0 * b1, p10 = a1 * b0, p11 = a1 * b1;
    unsigned long long mid = (p00 >> 32) + (p01 & 0xffffffffULL) + (p10 & 0xffffffffULL);
    r[0] = (p00 & 0xffffffffULL) | (mid << 32);
    r[1] = p11 + (p01 >> 32) + (p10 >> 32) + (mid >> 32) + al * bh + ah * bl;
}

/* ---- time, abort ---- */

struct timespec { long long tv_sec; long tv_nsec; };
int clock_gettime(int clock, struct timespec* ts) {
    unsigned long long ns = host_now_ns();
    ts->tv_sec = (long long)(ns / 1000000000ULL);
    ts->tv_nsec = (long)(ns % 1000000000ULL);
    return 0;
}
void abort(void) {
    host_write(2, "abort()\n", 8);
    __builtin_trap();
}

/* ---- assert, text ---- */

void __assert_fail(const char* expr, const char* file, int line, const char* func) {
    host_write(2, "assertion failed: ", 18);
    host_write(2, expr, strlen(expr));
    host_write(2, "\n", 1);
    __builtin_trap();
}

/* Log messages only: copies the format text, arguments are not expanded. */
int vsnprintf(char* dst, size_t cap, const char* fmt, va_list ap) {
    size_t n = strlen(fmt);
    if (cap > 0) {
        size_t k = n < cap - 1 ? n : cap - 1;
        memcpy(dst, fmt, k);
        dst[k] = 0;
    }
    return (int)n;
}

typedef int wchar_t;
typedef struct { unsigned int s; } mbstate_t;
size_t wcsrtombs(char* dst, const wchar_t** src, size_t n, mbstate_t* st) {
    errno_value = 84; /* EILSEQ: wide paths are not supported here */
    return (size_t)-1;
}
