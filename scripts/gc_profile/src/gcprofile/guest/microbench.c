/* microbench.c - Linux microbenchmarks for the gc_profile guest bench.
 *
 * The costs that differ between bare metal, a KVM guest, nested
 * virtualisation and a gVisor sandbox: a system call, fork, fork+exec, a
 * page fault, a context switch through a pipe, a plain CPU loop, memcpy
 * bandwidth and dependent-load memory latency.
 *
 *   cc -O2 -o microbench microbench.c
 *   ./microbench [scale]
 *
 * scale (default 1.0, accepted range (0, 100]) multiplies every iteration
 * count and buffer size; 0.1 gives a quick run. Output: one
 * "name value unit" line per test on stdout and nothing else; diagnostics
 * go to stderr. A test that cannot run prints no line.
 *
 * The first six tests keep the names and method of vps-setup's
 * experiments/bench.c. Portable to glibc and musl; no dependencies.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/wait.h>

/* Keep a value (and every earlier memory effect) ordered before what
 * follows, so the compiler can neither drop nor sink timed work past the
 * closing clock read. */
#if defined(__GNUC__) || defined(__clang__)
#define KEEP(value) __asm__ __volatile__("" : "+r"(value) : : "memory")
#define BARRIER() __asm__ __volatile__("" : : : "memory")
#else
#define KEEP(value) ((void)(value))
#define BARRIER() ((void)0)
#endif

static volatile uint64_t sink;
static double scale = 1.0;

static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec + (double)t.tv_nsec / 1e9;
}

static void report(const char *name, double value, const char *unit) {
    printf("%s %.3f %s\n", name, value, unit);
    fflush(stdout);
}

/* An iteration count scaled by the command-line factor, never below minimum. */
static long scaled_count(long base, long minimum) {
    double v = (double)base * scale;
    if (v < (double)minimum) return minimum;
    if (v > (double)(LONG_MAX / 2)) return LONG_MAX / 2;
    return (long)v;
}

/* A buffer size scaled by the factor, a multiple of 64 KiB, never below minimum. */
static size_t scaled_bytes(size_t base, size_t minimum) {
    double v = (double)base * scale;
    size_t n = v < (double)minimum ? minimum : (size_t)v;
    return (n + 65535u) & ~(size_t)65535u;
}

static uint64_t splitmix64(uint64_t *state) {
    uint64_t z = (*state += 0x9e3779b97f4a7c15ULL);
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return z ^ (z >> 31);
}

static void bench_getppid(void) {
    long n = scaled_count(2000000, 10000);
    double t0 = now();
    for (long i = 0; i < n; i++) syscall(SYS_getppid);
    double dt = now() - t0;
    report("syscall_getppid", dt / (double)n * 1e9, "ns");
}

static void bench_fork_wait(void) {
    long n = scaled_count(2000, 20);
    double t0 = now();
    for (long i = 0; i < n; i++) {
        pid_t p = fork();
        if (p < 0) {
            perror("microbench: fork_wait: fork");
            return;
        }
        if (p == 0) _exit(0);
        if (waitpid(p, NULL, 0) < 0) {
            perror("microbench: fork_wait: waitpid");
            return;
        }
    }
    double dt = now() - t0;
    report("fork_wait", dt / (double)n * 1e6, "us");
}

static const char *find_true(void) {
    static const char *candidates[] = {"/bin/true", "/usr/bin/true"};
    for (size_t i = 0; i < sizeof candidates / sizeof candidates[0]; i++)
        if (access(candidates[i], X_OK) == 0) return candidates[i];
    return NULL;
}

static void bench_fork_exec(void) {
    const char *truebin = find_true();
    if (truebin == NULL) {
        fprintf(stderr, "microbench: fork_exec: no executable /bin/true or /usr/bin/true\n");
        return;
    }
    long n = scaled_count(1000, 10);
    long failures = 0;
    double t0 = now();
    for (long i = 0; i < n; i++) {
        pid_t p = fork();
        if (p < 0) {
            perror("microbench: fork_exec: fork");
            return;
        }
        if (p == 0) {
            execl(truebin, "true", (char *)NULL);
            _exit(127);
        }
        int status = 0;
        if (waitpid(p, &status, 0) < 0) {
            perror("microbench: fork_exec: waitpid");
            return;
        }
        if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) failures++;
    }
    double dt = now() - t0;
    if (failures) {
        fprintf(stderr, "microbench: fork_exec: %ld of %ld runs of %s failed\n", failures, n, truebin);
        return;
    }
    report("fork_exec", dt / (double)n * 1e6, "us");
}

static void bench_page_fault(void) {
    size_t size = scaled_bytes((size_t)128 << 20, (size_t)4 << 20);
    long page = sysconf(_SC_PAGESIZE);
    if (page <= 0) page = 4096;
    char *m = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (m == MAP_FAILED) {
        perror("microbench: page_fault: mmap");
        return;
    }
#ifdef MADV_NOHUGEPAGE
    /* One fault per base page, even where transparent huge pages are "always". */
    (void)madvise(m, size, MADV_NOHUGEPAGE);
#endif
    size_t pages = size / (size_t)page;
    double t0 = now();
    for (size_t off = 0; off < size; off += (size_t)page) m[off] = 1;
    BARRIER();
    double dt = now() - t0;
    sink += (unsigned char)m[size - (size_t)page];
    munmap(m, size);
    report("page_fault", dt / (double)pages * 1e9, "ns");
}

static void bench_pipe_roundtrip(void) {
    int a[2], b[2];
    if (pipe(a) != 0) {
        perror("microbench: pipe_roundtrip: pipe");
        return;
    }
    if (pipe(b) != 0) {
        perror("microbench: pipe_roundtrip: pipe");
        close(a[0]);
        close(a[1]);
        return;
    }
    long n = scaled_count(20000, 200);
    char c = 'x';
    pid_t p = fork();
    if (p < 0) {
        perror("microbench: pipe_roundtrip: fork");
        close(a[0]); close(a[1]); close(b[0]); close(b[1]);
        return;
    }
    if (p == 0) {
        close(a[1]);
        close(b[0]);
        for (long i = 0; i < n; i++) {
            if (read(a[0], &c, 1) != 1) _exit(1);
            if (write(b[1], &c, 1) != 1) _exit(1);
        }
        _exit(0);
    }
    close(a[0]);
    close(b[1]);
    long done = 0;
    double t0 = now();
    for (; done < n; done++) {
        if (write(a[1], &c, 1) != 1) break;
        if (read(b[0], &c, 1) != 1) break;
    }
    double dt = now() - t0;
    close(a[1]);
    close(b[0]);
    waitpid(p, NULL, 0);
    if (done != n) {
        fprintf(stderr, "microbench: pipe_roundtrip: stopped after %ld of %ld round trips\n", done, n);
        return;
    }
    report("pipe_roundtrip", dt / (double)n * 1e6, "us");
}

static void bench_xorshift(void) {
    volatile long count = scaled_count(200000000, 1000000);
    long n = count; /* read through volatile: no compile-time trip count */
    uint64_t x = 88172645463325252ULL;
    double t0 = now();
    for (long i = 0; i < n; i++) {
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
    }
    KEEP(x);
    double dt = now() - t0;
    sink = x;
    report("cpu_xorshift", dt / (double)n * 1e9, "ns");
}

/* Bytes copied per second (not read + write traffic), best of five copies. */
static void bench_memcpy(void) {
    size_t size = scaled_bytes((size_t)256 << 20, (size_t)8 << 20);
    unsigned char *src = malloc(size);
    unsigned char *dst = malloc(size);
    if (src == NULL || dst == NULL) {
        fprintf(stderr, "microbench: memcpy_bandwidth: cannot allocate 2 x %zu bytes\n", size);
        free(src);
        free(dst);
        return;
    }
    memset(src, 0xa5, size); /* fault every page in before timing */
    memset(dst, 0x5a, size);
    double best = 1e30;
    for (int r = 0; r < 5; r++) {
        BARRIER();
        double t0 = now();
        memcpy(dst, src, size);
        BARRIER();
        double dt = now() - t0;
        if (dt < best) best = dt;
        src[(size_t)r * 4096u] ^= dst[size - 1 - (size_t)r]; /* each copy is observed */
    }
    sink += dst[size / 2];
    free(src);
    free(dst);
    report("memcpy_bandwidth", (double)size / best / 1e9, "GB/s");
}

/* One pointer per 64-byte line, so every step of the chase is a new line. */
struct line {
    size_t next;
    char pad[64 - sizeof(size_t)];
};

static void bench_mem_latency(void) {
    size_t size = scaled_bytes((size_t)256 << 20, (size_t)8 << 20);
    size_t n = size / sizeof(struct line);
    void *mem = NULL;
    if (posix_memalign(&mem, 64, n * sizeof(struct line)) != 0) {
        fprintf(stderr, "microbench: mem_latency: cannot allocate %zu bytes\n", size);
        return;
    }
    struct line *a = mem;
    for (size_t i = 0; i < n; i++) a[i].next = i;
    /* Sattolo's algorithm: a uniformly random permutation with one cycle
     * through every line, so the chase never settles into a short loop. */
    uint64_t state = 0x2545f4914f6cdd1dULL;
    for (size_t i = n - 1; i > 0; i--) {
        size_t j = (size_t)(splitmix64(&state) % (uint64_t)i);
        size_t t = a[i].next;
        a[i].next = a[j].next;
        a[j].next = t;
    }
    long steps = scaled_count(20000000, 200000);
    size_t idx = 0;
    double t0 = now();
    for (long k = 0; k < steps; k++) idx = a[idx].next;
    KEEP(idx);
    double dt = now() - t0;
    sink += idx;
    free(mem);
    report("mem_latency", dt / (double)steps * 1e9, "ns");
}

int main(int argc, char **argv) {
    if (argc > 2) {
        fprintf(stderr, "usage: %s [scale]\n", argv[0]);
        return 2;
    }
    if (argc == 2) {
        char *end = NULL;
        errno = 0;
        double s = strtod(argv[1], &end);
        if (errno != 0 || end == argv[1] || *end != '\0' || !(s > 0.0) || s > 100.0) {
            fprintf(stderr, "microbench: scale must be a number in (0, 100], got '%s'\n", argv[1]);
            return 2;
        }
        scale = s;
    }
    fprintf(stderr, "microbench: scale %.3f\n", scale);
    bench_getppid();
    bench_fork_wait();
    bench_fork_exec();
    bench_page_fault();
    bench_pipe_roundtrip();
    bench_xorshift();
    bench_memcpy();
    bench_mem_latency();
    return 0;
}
