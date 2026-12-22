/* Ten pointer arguments: x86-64 SysV has registers for six, the rest go on the stack (tests/byval_probe.mojo). */
#include <stddef.h>

typedef int (*fill_fn)(int, void*, void*, void*, void*, void*, void*, void*, void*, void*);

/* Writes 1..10 through the pointers that are not NULL; returns how many were NULL. */
int byval_fill(void* a, void* b, void* c, void* d, void* e, void* f, int* g, int* h, long long* i, int* j) {
    int nulls = 0;
    void* p[10] = {a, b, c, d, e, f, g, h, i, j};
    for (int k = 0; k < 10; k++) {
        if (p[k] == NULL) nulls++;
        else if (k == 8) *(long long*)p[k] = k + 1;
        else *(int*)p[k] = k + 1;
    }
    return nulls;
}

fill_fn byval_fill_ptr(void) { return (fill_fn)(void*)byval_fill; }

/* C calling a Mojo function whose last parameters are Optional pointers. */
int byval_exported(long long, long long, long long, long long, long long, long long, int*, int*, float*);
int byval_call_exported(void) {
    int x = 40, y = 2;
    float z = 0.5f;
    int r = byval_exported(1, 2, 3, 4, 5, 6, &x, &y, &z);      /* 21 + 42 + 1000 * (z != NULL) */
    return r * 10000 + byval_exported(1, 2, 3, 4, 5, 6, &x, NULL, NULL); /* 21 + 40 */
}
