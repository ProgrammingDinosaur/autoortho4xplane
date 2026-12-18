/**
 * aofast.c - Native reads of textures served from their cache file.
 *
 * See aofast.h and docs/developer/hybrid-read-path-plan.md (stage S2).
 *
 * Safety rules this file keeps:
 *  - Fixed tables and a bounded optional page pool. Clip offsets to file size.
 *  - No pointer into Python memory is kept after a call returns.
 *  - A slot is used only while a reader holds a reference and the slot is
 *    ACTIVE with the handle's generation; a stale or released handle is
 *    handed to Python, never to another texture's file.
 *  - The reference is dropped before Python is called, so Python may
 *    disable or unregister the slot from inside that call.
 *  - A handle the native open gave out has no file until Python binds one.
 *    Python is asked only after the slot left LAZY, so a release that finds
 *    it LAZY knows Python never heard of the handle and ends it here.
 *  - Any doubt (row not checked, short read, error) hands the read to
 *    Python, which answers it as before. No error is returned to X-Plane.
 */
#include "aofast.h"

#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifdef _WIN32
  #ifndef WIN32_LEAN_AND_MEAN
    #define WIN32_LEAN_AND_MEAN
  #endif
  #include <windows.h>
#else
  #include <errno.h>
  #include <fcntl.h>
  #include <pthread.h>
  #include <sched.h>
  #include <sys/stat.h>
  #include <sys/types.h>
  #include <unistd.h>
  #ifndef O_CLOEXEC
    #define O_CLOEXEC 0
  #endif
#endif

#define XPLANE_CHUNK 65536

enum {
    SLOT_FREE = 0, SLOT_ACTIVE = 1, SLOT_DISABLED = 2, SLOT_CLOSING = 3, SLOT_INIT = 4,
    /* Only for opens answered here: */
    SLOT_LAZY = 5,      /* open, never read: Python does not know the handle */
    SLOT_BINDING = 6,   /* a read asked Python for the file */
    SLOT_RELEASED = 7   /* released, waiting for Python to finish (a note) */
};

typedef struct {
    int32_t state;        /* atomic: SLOT_* */
    int32_t refs;         /* atomic: reads using the file now */
    uint32_t generation;  /* atomic: changes when the slot is released */
    int32_t cursor_lock;  /* atomic spin lock for the cursor */
#ifdef _WIN32
    HANDLE file;
#else
    int fd;
#endif
    int64_t size;
    int32_t level_count;
    int64_t starts[AOFAST_MAX_LEVELS + 1];
    int64_t row_start;
    int64_t row_bytes;
    int32_t rows;
    uint64_t verified;    /* atomic: bit per checked mipmap-0 row */
    int32_t finest_level; /* > 0: a partial entry (see aofast_register) */
    int32_t block_size;   /* 8 (BC1) or 16 (BC3) */
    int32_t table;        /* season table entry, or -1 */
    unsigned char standin[16];  /* the coarsest stored block */
    int64_t last_end;     /* the read cursor (read_pattern.ReadCursor) */
    int64_t header_chunk_end;
    int32_t wanted[AOFAST_MAX_LEVELS];  /* atomic: samples not yet drained */
    int32_t reads;        /* atomic: reads answered here for this open */
    int32_t bound;        /* has (had) a file and counts in g_active */
    int32_t late;         /* opened by the native open, not by aofast_register */
    int32_t mount;        /* late only */
    uint32_t row_id;      /* late only: the ready row it was opened from */
} slot_t;

static slot_t g_slots[AOFAST_SLOTS];
static aofast_read_fn g_python_read[AOFAST_MOUNTS];
static int32_t g_fh_offset = -1;
static int32_t g_enabled = 1;
static uint32_t g_next_slot = 0;

static int64_t g_reads, g_bytes, g_deferred, g_deferred_rows, g_deferred_io,
    g_deferred_closed, g_past_end, g_active, g_deferred_level;

/* Season colour tables: written only while no registered open uses them. */
static uint16_t *g_tables[AOFAST_TABLES];
static int32_t g_table_refs[AOFAST_TABLES];

#define LOAD(p) __atomic_load_n((p), __ATOMIC_SEQ_CST)
#define STORE(p, v) __atomic_store_n((p), (v), __ATOMIC_SEQ_CST)
#define ADD(p, v) __atomic_add_fetch((p), (v), __ATOMIC_SEQ_CST)
#define SUB(p, v) __atomic_sub_fetch((p), (v), __ATOMIC_SEQ_CST)
#define XCHG(p, v) __atomic_exchange_n((p), (v), __ATOMIC_SEQ_CST)

static int cas32(int32_t *p, int32_t expected, int32_t desired) {
    return __atomic_compare_exchange_n(p, &expected, desired, 0,
                                       __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
}

static void yield_cpu(void) {
#ifdef _WIN32
    SwitchToThread();
#else
    sched_yield();
#endif
}

static void cursor_lock(slot_t *s) {
    while (XCHG(&s->cursor_lock, 1)) {
        yield_cpu();
    }
}

static void cursor_unlock(slot_t *s) { STORE(&s->cursor_lock, 0); }

AOFAST_API const char *aofast_version(void) { return "aofast " AOFAST_VERSION; }

AOFAST_API void aofast_set_fh_offset(int32_t fh_offset) { STORE(&g_fh_offset, fh_offset); }

AOFAST_API void aofast_set_enabled(int32_t enabled) { STORE(&g_enabled, enabled ? 1 : 0); }

AOFAST_API int32_t aofast_attach(aofast_read_fn python_read) {
    if (python_read == NULL) return -1;
    for (int32_t k = 0; k < AOFAST_MOUNTS; k++) {
        aofast_read_fn expected = NULL;
        if (__atomic_compare_exchange_n(&g_python_read[k], &expected, python_read, 0,
                                        __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST)) {
            return k;
        }
    }
    return -1;
}

static void folders_drop(int32_t mount);

AOFAST_API void aofast_detach(int32_t mount) {
    if (mount >= 0 && mount < AOFAST_MOUNTS) {
        folders_drop(mount);
        STORE(&g_python_read[mount], NULL);
        for (int i = 0; i < AOFAST_MOUNTS; i++)
            if (LOAD(&g_python_read[i])) return;
        aofast_recent_stats unused;
        aofast_recent_poll(&unused, 1);
    }
}

/* ------------------------------------------------------------------------
 * read_pattern.classify, line for line
 * ---------------------------------------------------------------------- */

static int32_t mip_at(const int64_t *starts, int32_t n, int64_t position) {
    for (int32_t i = 0; i < n; i++) {
        if (position < starts[i + 1]) return i;
    }
    return n - 1;
}

static int is_header_chunk(const int64_t *starts, int32_t n, int64_t offset, int64_t end) {
    if (n <= 0) return 0;
    int64_t mm0_start = starts[0];
    int64_t mm0_length = starts[1] - starts[0];
    return offset < mm0_start && end > mm0_start && mip_at(starts, n, end - 1) == 0 &&
           (end - mm0_start) * 2 < mm0_length;
}

/* cursor[0] = last_end, cursor[1] = header_chunk_end (-1: none). */
static void classify(const int64_t *starts, int32_t n, int64_t *last_end,
                     int64_t *header_chunk_end, int64_t offset, int64_t length,
                     int32_t *header_out, int32_t *wanted_out, int32_t *first_needed_out) {
    int64_t end = offset + length;
    *header_out = 0;
    *wanted_out = -1;
    *first_needed_out = 0;
    if (n <= 0 || length <= 0) return;
    int64_t mm0_start = starts[0];
    int64_t mm0_length = starts[1] - starts[0];
    if (end <= mm0_start) {
        *last_end = end;
        *first_needed_out = n;
        return;
    }
    int header = is_header_chunk(starts, n, offset, end) ||
                 (*header_chunk_end >= 0 && offset == *header_chunk_end &&
                  end <= XPLANE_CHUNK && mip_at(starts, n, end - 1) == 0 &&
                  (end - mm0_start) * 2 < mm0_length);
    int64_t data_start = offset > mm0_start ? offset : mm0_start;
    int32_t first = mip_at(starts, n, data_start);
    int32_t last = mip_at(starts, n, end - 1);
    /* Python's "(cursor.header_chunk_end or -1)": 0 and None read as -1. */
    int64_t hce = *header_chunk_end > 0 ? *header_chunk_end : -1;
    if (header) {
        *wanted_out = -1;
        *first_needed_out = last + 1;
        *header_chunk_end = end;
    } else if (data_start == starts[first]) {
        *wanted_out = first;
        *first_needed_out = first;
    } else if (first == 0 && data_start == hce) {
        *wanted_out = 0;
        *first_needed_out = 0;
    } else if (data_start == *last_end) {
        *wanted_out = -1;
        *first_needed_out = first;
    } else if (last > first && offset % XPLANE_CHUNK == 0) {
        *wanted_out = first + 1;
        *first_needed_out = first + 1;
    } else {
        *wanted_out = -1;
        *first_needed_out = first;
    }
    *header_out = header ? 1 : 0;
    *last_end = end;
}

AOFAST_API void aofast_classify(const int64_t *level_starts, int32_t level_count,
                                int64_t *cursor, int64_t offset, int64_t length,
                                int32_t *out) {
    if (level_count > AOFAST_MAX_LEVELS) level_count = AOFAST_MAX_LEVELS;
    classify(level_starts, level_count, &cursor[0], &cursor[1], offset, length,
             &out[0], &out[1], &out[2]);
}

/* ------------------------------------------------------------------------
 * Files
 * ---------------------------------------------------------------------- */

#ifdef _WIN32
static int open_checked_w(const wchar_t *path, int64_t size, int64_t mtime_ns, HANDLE *out) {
    HANDLE h = CreateFileW(path, GENERIC_READ,
                           FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                           NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (h == INVALID_HANDLE_VALUE) return 0;
    LARGE_INTEGER actual;
    FILETIME written;
    if (!GetFileSizeEx(h, &actual) || actual.QuadPart != size ||
        !GetFileTime(h, NULL, NULL, &written)) {
        CloseHandle(h);
        return 0;
    }
    ULARGE_INTEGER ft;
    ft.LowPart = written.dwLowDateTime;
    ft.HighPart = written.dwHighDateTime;
    int64_t ns = ((int64_t)ft.QuadPart - 116444736000000000LL) * 100;
    if (ns != mtime_ns) {
        CloseHandle(h);
        return 0;
    }
    *out = h;
    return 1;
}

static int read_exact(slot_t *s, char *buf, int64_t length, int64_t offset) {
    int64_t total = 0;
    while (total < length) {
        OVERLAPPED ov;
        ZeroMemory(&ov, sizeof ov);
        int64_t at = offset + total;
        ov.Offset = (DWORD)(at & 0xffffffff);
        ov.OffsetHigh = (DWORD)((uint64_t)at >> 32);
        DWORD want = (DWORD)((length - total) > 0x40000000 ? 0x40000000 : (length - total));
        DWORD got = 0;
        if (!ReadFile(s->file, buf + total, want, &got, &ov)) return 0;
        if (got == 0) return 0;
        total += got;
    }
    return 1;
}

static void close_file(slot_t *s) {
    if (s->file != NULL && s->file != INVALID_HANDLE_VALUE) CloseHandle(s->file);
    s->file = NULL;
}
#else
static int open_checked(const char *path, int64_t size, int64_t mtime_ns, int *out) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return 0;
    struct stat st;
    if (fstat(fd, &st) != 0 || (int64_t)st.st_size != size) {
        close(fd);
        return 0;
    }
  #ifdef __APPLE__
    int64_t ns = (int64_t)st.st_mtimespec.tv_sec * 1000000000LL + st.st_mtimespec.tv_nsec;
  #else
    int64_t ns = (int64_t)st.st_mtim.tv_sec * 1000000000LL + st.st_mtim.tv_nsec;
  #endif
    if (ns != mtime_ns) {
        close(fd);
        return 0;
    }
    *out = fd;
    return 1;
}

static int read_exact(slot_t *s, char *buf, int64_t length, int64_t offset) {
    int64_t total = 0;
    while (total < length) {
        ssize_t got = pread(s->fd, buf + total, (size_t)(length - total), (off_t)(offset + total));
        if (got < 0) {
            if (errno == EINTR) continue;
            return 0;
        }
        if (got == 0) return 0;
        total += got;
    }
    return 1;
}

static void close_file(slot_t *s) {
    if (s->fd >= 0) close(s->fd);
    s->fd = -1;
}
#endif

/* ------------------------------------------------------------------------
 * Slots
 * ---------------------------------------------------------------------- */

/* A short-lived copy of newly saved, plain level 4 tails. The DDS file
 * remains authoritative. Never retain a caller pointer or an open file.
 * The lock covers copies and page ownership, never file I/O. Readers
 * fall back immediately on contention. No entry can be pinned by a slot. */
#define RECENT_SLOTS 256
#define RECENT_MAX (32 * 1024 * 1024)
#ifndef _WIN32
#include <sys/mman.h>
#endif

typedef struct {
    uint64_t dev, ino, size, written, changed;
} recent_key;

typedef struct {
    recent_key key;
    int64_t start, expires;
    size_t charge;
    char *data;
} recent_entry;

static recent_entry recent[RECENT_SLOTS];
static int32_t recent_lock, recent_limit, recent_verify;
static int64_t recent_ttl;
static aofast_recent_stats recent_stats;

static int64_t recent_now(void) {
#ifdef _WIN32
    return (int64_t)GetTickCount64();
#else
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts)) return 0;
    return (int64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
#endif
}

static int recent_identity(intptr_t fd, recent_key *key) {
#ifdef _WIN32
    BY_HANDLE_FILE_INFORMATION fi;
    FILE_BASIC_INFO info;
    if (!GetFileInformationByHandle((HANDLE)fd, &fi) ||
        !GetFileInformationByHandleEx((HANDLE)fd, FileBasicInfo, &info, sizeof info)) return 0;
    key->dev = fi.dwVolumeSerialNumber;
    key->ino = ((uint64_t)fi.nFileIndexHigh << 32) | fi.nFileIndexLow;
    key->size = ((uint64_t)fi.nFileSizeHigh << 32) | fi.nFileSizeLow;
    key->written = info.LastWriteTime.QuadPart;
    key->changed = info.ChangeTime.QuadPart;
#else
    struct stat st;
    if (fstat((int)fd, &st) || !S_ISREG(st.st_mode)) return 0;
    key->dev = st.st_dev;
    key->ino = st.st_ino;
    key->size = st.st_size;
#ifdef __APPLE__
    key->written = (uint64_t)st.st_mtimespec.tv_sec * 1000000000 + st.st_mtimespec.tv_nsec;
    key->changed = (uint64_t)st.st_ctimespec.tv_sec * 1000000000 + st.st_ctimespec.tv_nsec;
#else
    key->written = (uint64_t)st.st_mtim.tv_sec * 1000000000 + st.st_mtim.tv_nsec;
    key->changed = (uint64_t)st.st_ctim.tv_sec * 1000000000 + st.st_ctim.tv_nsec;
#endif
#endif
    return key->ino && key->written && key->changed;
}

static void recent_drop(recent_entry *e) {
    if (!e->data) return;
#ifdef _WIN32
    VirtualFree(e->data, 0, MEM_RELEASE);
#else
    munmap(e->data, e->charge);
#endif
    recent_stats.resident -= e->charge;
    e->data = NULL;
}

static void recent_sweep(int64_t now) {
    for (int i = 0; i < RECENT_SLOTS; i++) {
        recent_entry *e = recent + i;
        if (e->data && e->expires <= now) recent_drop(e);
    }
}

static int recent_pressure(void) {
#ifdef _WIN32
    MEMORYSTATUSEX status;
    status.dwLength = sizeof status;
    return !GlobalMemoryStatusEx(&status) || status.dwMemoryLoad >= 95 ||
           status.ullAvailPhys < 512ULL * 1024 * 1024;
#else
    return 0;
#endif
}

AOFAST_API void aofast_recent_setup(int32_t limit, int32_t verify, int32_t ttl_ms) {
    while (XCHG(&recent_lock, 1)) yield_cpu();
    recent_sweep(INT64_MAX);
    memset(&recent_stats, 0, sizeof recent_stats);
    recent_ttl = ttl_ms > 0 && ttl_ms <= 10000 ? ttl_ms : 10000;
    STORE(&recent_verify, !!verify);
    STORE(&recent_limit, limit > 0 && limit <= RECENT_MAX ? limit : 0);
    STORE(&recent_lock, 0);
}

AOFAST_API void aofast_recent_poll(aofast_recent_stats *out, int32_t clear) {
    if (!out) return;
    int drop = clear || recent_pressure();
    while (XCHG(&recent_lock, 1)) yield_cpu();
    recent_sweep(drop ? INT64_MAX : recent_now());
    *out = recent_stats;
    STORE(&recent_lock, 0);
}

/* Called before any in-place patch which could change the stored tail.
 * If identification fails, invalidate all copies. */
AOFAST_API void aofast_recent_forget(intptr_t fd) {
    if (!LOAD(&recent_limit)) return;
    recent_key key;
    int known = recent_identity(fd, &key);
    while (XCHG(&recent_lock, 1)) yield_cpu();
    for (int i = 0; i < RECENT_SLOTS; i++) {
        recent_entry *e = recent + i;
        if (!known || (e->key.dev == key.dev && e->key.ino == key.ino)) recent_drop(e);
    }
    STORE(&recent_lock, 0);
}

AOFAST_API int32_t aofast_recent_put(intptr_t fd, int64_t start, int32_t count,
                                    const aofast_piece *pieces) {
    if (!LOAD(&recent_limit) || !pieces || count < 1 || count > AOFAST_MAX_LEVELS ||
        start < 128 || recent_pressure()) return 0;
    recent_key key;
    if (!recent_identity(fd, &key) || key.size <= (uint64_t)start ||
        key.size - start > 256 * 1024) return 0;
    size_t bytes = (size_t)(key.size - start), total = 0;
    for (int i = 0; i < count; i++) {
        if (!pieces[i].data || !pieces[i].size || pieces[i].size > bytes - total) return 0;
        total += pieces[i].size;
    }
    if (total != bytes) return 0;
#ifdef _WIN32
    SYSTEM_INFO si;
    GetSystemInfo(&si);
    long page = si.dwPageSize;
#else
    long page = sysconf(_SC_PAGESIZE);
#endif
    int64_t now = recent_now();
    if (page <= 0 || !now) return 0;
    size_t charge = (bytes + page - 1) / page * page;
    while (XCHG(&recent_lock, 1)) yield_cpu();
    int32_t limit = LOAD(&recent_limit);
    int ok = 0;
    if ((int64_t)charge > limit) goto done;
    recent_entry *dest = NULL;
    do {
        recent_entry *oldest = NULL;
        for (int i = 0; i < RECENT_SLOTS; i++) {
            recent_entry *e = recent + i;
            if (e->data && (e->expires <= now ||
                (e->key.dev == key.dev && e->key.ino == key.ino))) recent_drop(e);
            if (!e->data) {
                dest = e;
            } else if (!oldest || e->expires < oldest->expires) {
                oldest = e;
            }
        }
        if (dest && recent_stats.resident + (int64_t)charge <= limit) break;
        if (!oldest) goto done;
        recent_drop(oldest);
        recent_stats.evictions++;
        dest = oldest;
    } while (recent_stats.resident + (int64_t)charge > limit);
#ifdef _WIN32
    dest->data = VirtualAlloc(NULL, charge, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    if (!dest->data) goto done;
#else
    dest->data = mmap(NULL, charge, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (dest->data == MAP_FAILED) {
        dest->data = NULL;
        goto done;
    }
#endif
    dest->charge = charge;
    dest->key = key;
    dest->expires = now + recent_ttl;
    dest->start = start;
    size_t pos = 0;
    for (int i = 0; i < count; i++) {
        memcpy(dest->data + pos, pieces[i].data, pieces[i].size);
        pos += pieces[i].size;
    }
    recent_stats.resident += charge;
    if (recent_stats.resident > recent_stats.peak) recent_stats.peak = recent_stats.resident;
    recent_stats.puts++;
    ok = 1;
done:
    STORE(&recent_lock, 0);
    return ok;
}

static int read_tail(slot_t *s, char *buf, int64_t length, int64_t offset) {
    if (s->finest_level != 4 || !LOAD(&recent_limit))
        return read_exact(s, buf, length, offset);
    int verify = LOAD(&recent_verify);
    /* Verification always serves the authoritative file, even on a mismatch. */
    if (verify && !read_exact(s, buf, length, offset)) return 0;
#ifdef _WIN32
    intptr_t fd = (intptr_t)s->file;
#else
    intptr_t fd = s->fd;
#endif
    recent_key key;
    int64_t now = recent_now();
    if (now && recent_identity(fd, &key) && key.size == (uint64_t)s->size &&
        !XCHG(&recent_lock, 1)) {
        for (int i = 0; i < RECENT_SLOTS; i++) {
            recent_entry *e = recent + i;
            if (!e->data || e->start != s->starts[4] || e->expires <= now ||
                e->key.dev != key.dev || e->key.ino != key.ino) continue;
            if (e->key.size != key.size || e->key.written != key.written ||
                e->key.changed != key.changed || offset < e->start ||
                length > s->size - offset) {
                recent_drop(e);
                break;
            }
            const char *src = e->data + (offset - e->start);
            if (verify) {
                recent_stats.checked += length;
                if (memcmp(buf, src, (size_t)length)) {
                    recent_stats.mismatches++;
                    recent_drop(e);
                }
            } else {
                memcpy(buf, src, (size_t)length);
                recent_stats.served += length;
            }
            STORE(&recent_lock, 0);
            return 1;
        }
        STORE(&recent_lock, 0);
    }
    return verify || read_exact(s, buf, length, offset);
}

static int layout_ok(int64_t size, const int64_t *starts, int32_t n, int64_t row_start,
                     int64_t row_bytes, int32_t rows) {
    if (n <= 0 || n > AOFAST_MAX_LEVELS || size <= 0) return 0;
    if (rows <= 0 || rows > AOFAST_MAX_ROWS || row_bytes <= 0) return 0;
    for (int32_t i = 0; i < n; i++) {
        if (starts[i] < 0 || starts[i + 1] <= starts[i]) return 0;
    }
    if (starts[n] != size) return 0;
    if (row_start != starts[0] || row_start + row_bytes * rows != starts[1]) return 0;
    return 1;
}

static int32_t claim_slot(void) {
    uint32_t hint = ADD(&g_next_slot, 1);
    for (uint32_t i = 0; i < AOFAST_SLOTS; i++) {
        int32_t idx = (int32_t)((hint + i) % AOFAST_SLOTS);
        if (cas32(&g_slots[idx].state, SLOT_FREE, SLOT_INIT)) return idx;
    }
    return -1;
}

static int read_exact(slot_t *s, char *buf, int64_t length, int64_t offset);

static int partial_ok(int32_t n, int32_t finest_level, int32_t block_size, int32_t table) {
    if (finest_level < 0 || finest_level >= n) return 0;
    if (block_size != 8 && block_size != 16) return 0;
    if (table < -1 || table >= AOFAST_TABLES) return 0;
    if (table >= 0 && LOAD(&g_tables[table]) == NULL) return 0;
    return 1;
}

static uint64_t handle_of(int32_t idx) {
    return AOFAST_TAG | ((uint64_t)LOAD(&g_slots[idx].generation) << 16) | (uint64_t)idx;
}

/* Fill a slot no read uses yet and make it ACTIVE. 0: refused. */
static uint64_t publish(int32_t idx, int64_t size, const int64_t *starts, int32_t n,
                        int64_t row_start, int64_t row_bytes, int32_t rows, uint64_t verified,
                        int32_t finest_level, int32_t block_size, int32_t table) {
    slot_t *s = &g_slots[idx];
    s->finest_level = finest_level;
    s->block_size = block_size;
    memset(s->standin, 0, sizeof s->standin);
    if (finest_level > 0) {
        /* DiskTexture._standin: the coarsest level's first block. */
        int64_t coarsest = starts[n - 1];
        int64_t length = starts[n] - coarsest;
        if (length > block_size) length = block_size;
        if (!read_exact(s, (char *)s->standin, length, coarsest)) return 0;
    }
    s->table = table;
    if (table >= 0) ADD(&g_table_refs[table], 1);
    s->size = size;
    s->level_count = n;
    memcpy(s->starts, starts, sizeof(int64_t) * (size_t)(n + 1));
    s->row_start = row_start;
    s->row_bytes = row_bytes;
    s->rows = rows;
    STORE(&s->verified, verified);
    s->last_end = -1;
    s->header_chunk_end = -1;
    STORE(&s->cursor_lock, 0);
    for (int32_t i = 0; i < AOFAST_MAX_LEVELS; i++) STORE(&s->wanted[i], 0);
    STORE(&s->reads, 0);
    s->bound = 1;
    ADD(&g_active, 1);
    uint64_t handle = handle_of(idx);
    STORE(&s->state, SLOT_ACTIVE);
    return handle;
}

#ifdef _WIN32
AOFAST_API uint64_t aofast_register_w(const wchar_t *path, int64_t size, int64_t mtime_ns,
                                      const int64_t *level_starts, int32_t level_count,
                                      int64_t row_start, int64_t row_bytes, int32_t rows,
                                      uint64_t verified, int32_t finest_level,
                                      int32_t block_size, int32_t table) {
    if (path == NULL || level_starts == NULL) return 0;
    if (!layout_ok(size, level_starts, level_count, row_start, row_bytes, rows)) return 0;
    if (!partial_ok(level_count, finest_level, block_size, table)) return 0;
    HANDLE h;
    if (!open_checked_w(path, size, mtime_ns, &h)) return 0;
    int32_t idx = claim_slot();
    if (idx < 0) {
        CloseHandle(h);
        return 0;
    }
    g_slots[idx].file = h;
    g_slots[idx].late = 0;
    uint64_t handle = publish(idx, size, level_starts, level_count, row_start, row_bytes, rows,
                              verified, finest_level, block_size, table);
    if (handle == 0) {
        close_file(&g_slots[idx]);
        STORE(&g_slots[idx].state, SLOT_FREE);
    }
    return handle;
}

AOFAST_API uint64_t aofast_register(const char *path, int64_t size, int64_t mtime_ns,
                                    const int64_t *level_starts, int32_t level_count,
                                    int64_t row_start, int64_t row_bytes, int32_t rows,
                                    uint64_t verified, int32_t finest_level,
                                    int32_t block_size, int32_t table) {
    if (path == NULL) return 0;
    int chars = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, NULL, 0);
    if (chars <= 0 || chars > 32768) return 0;
    wchar_t *wide = (wchar_t *)HeapAlloc(GetProcessHeap(), 0, sizeof(wchar_t) * (size_t)chars);
    if (wide == NULL) return 0;
    uint64_t handle = 0;
    if (MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, wide, chars) > 0) {
        handle = aofast_register_w(wide, size, mtime_ns, level_starts, level_count, row_start,
                                   row_bytes, rows, verified, finest_level, block_size, table);
    }
    HeapFree(GetProcessHeap(), 0, wide);
    return handle;
}
#else
AOFAST_API uint64_t aofast_register(const char *path, int64_t size, int64_t mtime_ns,
                                    const int64_t *level_starts, int32_t level_count,
                                    int64_t row_start, int64_t row_bytes, int32_t rows,
                                    uint64_t verified, int32_t finest_level,
                                    int32_t block_size, int32_t table) {
    if (path == NULL || level_starts == NULL) return 0;
    if (!layout_ok(size, level_starts, level_count, row_start, row_bytes, rows)) return 0;
    if (!partial_ok(level_count, finest_level, block_size, table)) return 0;
    int fd;
    if (!open_checked(path, size, mtime_ns, &fd)) return 0;
    int32_t idx = claim_slot();
    if (idx < 0) {
        close(fd);
        return 0;
    }
    g_slots[idx].fd = fd;
    g_slots[idx].late = 0;
    uint64_t handle = publish(idx, size, level_starts, level_count, row_start, row_bytes, rows,
                              verified, finest_level, block_size, table);
    if (handle == 0) {
        close_file(&g_slots[idx]);
        STORE(&g_slots[idx].state, SLOT_FREE);
    }
    return handle;
}
#endif

/* The slot of a handle, or NULL. Does not take a reference. */
static slot_t *slot_of(uint64_t handle, uint32_t *gen_out) {
    if (!(handle & AOFAST_TAG)) return NULL;
    uint64_t idx = handle & 0xffff;
    if (idx >= AOFAST_SLOTS) return NULL;
    *gen_out = (uint32_t)((handle >> 16) & 0xffffffffu);
    return &g_slots[idx];
}

AOFAST_API int32_t aofast_mark_verified(uint64_t handle, uint64_t rows) {
    uint32_t gen;
    slot_t *s = slot_of(handle, &gen);
    if (s == NULL) return 0;
    ADD(&s->refs, 1);
    int32_t ok = 0;
    int32_t state = LOAD(&s->state);
    if ((state == SLOT_ACTIVE || state == SLOT_DISABLED) && LOAD(&s->generation) == gen) {
        __atomic_fetch_or(&s->verified, rows, __ATOMIC_SEQ_CST);
        ok = 1;
    }
    SUB(&s->refs, 1);
    return ok;
}

AOFAST_API int32_t aofast_disable(uint64_t handle) {
    uint32_t gen;
    slot_t *s = slot_of(handle, &gen);
    if (s == NULL) return 0;
    ADD(&s->refs, 1);
    int32_t ok = 0;
    if (LOAD(&s->generation) == gen) {
        ok = cas32(&s->state, SLOT_ACTIVE, SLOT_DISABLED) ||
             cas32(&s->state, SLOT_LAZY, SLOT_DISABLED) ||
             cas32(&s->state, SLOT_BINDING, SLOT_DISABLED);
    }
    SUB(&s->refs, 1);
    return ok;
}

static int32_t drain_slot(slot_t *s, int32_t idx, uint32_t gen, aofast_sample *out, int32_t cap,
                          int32_t count) {
    for (int32_t level = 0; level < AOFAST_MAX_LEVELS && count < cap; level++) {
        int32_t n = XCHG(&s->wanted[level], 0);
        if (n > 0) {
            out[count].slot = idx;
            out[count].generation = gen;
            out[count].level = level;
            out[count].count = n;
            count++;
        }
    }
    return count;
}

AOFAST_API int32_t aofast_unregister(uint64_t handle, aofast_sample *out, int32_t cap) {
    return aofast_unregister_counted(handle, out, cap, NULL);
}

AOFAST_API int32_t aofast_unregister_counted(uint64_t handle, aofast_sample *out, int32_t cap,
                                             int32_t *reads_out) {
    uint32_t gen;
    slot_t *s = slot_of(handle, &gen);
    if (s == NULL || LOAD(&s->generation) != gen) return -1;
    if (!cas32(&s->state, SLOT_ACTIVE, SLOT_CLOSING) &&
        !cas32(&s->state, SLOT_DISABLED, SLOT_CLOSING) &&
        !cas32(&s->state, SLOT_RELEASED, SLOT_CLOSING) &&
        !cas32(&s->state, SLOT_BINDING, SLOT_CLOSING)) {
        return -1;
    }
    /* Reads that took a reference before CLOSING finish with the file. */
    while (LOAD(&s->refs) != 0) yield_cpu();
    if (reads_out != NULL) *reads_out = LOAD(&s->reads);
    int32_t count = 0;
    if (out != NULL && cap > 0) {
        count = drain_slot(s, (int32_t)(handle & 0xffff), gen, out, cap, 0);
    }
    close_file(s);
    if (s->table >= 0) SUB(&g_table_refs[s->table], 1);
    s->table = -1;
    if (s->bound) SUB(&g_active, 1);
    s->bound = 0;
    ADD(&s->generation, 1);
    STORE(&s->state, SLOT_FREE);
    return count;
}

AOFAST_API int32_t aofast_drain(aofast_sample *out, int32_t cap) {
    int32_t count = 0;
    if (out == NULL) return 0;
    for (int32_t idx = 0; idx < AOFAST_SLOTS && count < cap; idx++) {
        slot_t *s = &g_slots[idx];
        int32_t state = LOAD(&s->state);
        if (state != SLOT_ACTIVE && state != SLOT_DISABLED) continue;
        ADD(&s->refs, 1);
        state = LOAD(&s->state);
        if (state == SLOT_ACTIVE || state == SLOT_DISABLED) {
            count = drain_slot(s, idx, LOAD(&s->generation), out, cap, count);
        }
        SUB(&s->refs, 1);
    }
    return count;
}

AOFAST_API void aofast_get_stats(aofast_stats *out) {
    if (out == NULL) return;
    out->reads = LOAD(&g_reads);
    out->bytes = LOAD(&g_bytes);
    out->deferred = LOAD(&g_deferred);
    out->deferred_rows = LOAD(&g_deferred_rows);
    out->deferred_io = LOAD(&g_deferred_io);
    out->deferred_closed = LOAD(&g_deferred_closed);
    out->past_end = LOAD(&g_past_end);
    out->active_slots = LOAD(&g_active);
    out->deferred_level = LOAD(&g_deferred_level);
}

AOFAST_API int32_t aofast_table_set(int32_t id, const uint16_t *table) {
    if (id < 0 || id >= AOFAST_TABLES || table == NULL) return 0;
    if (LOAD(&g_table_refs[id]) != 0) return 0;
    uint16_t *data = LOAD(&g_tables[id]);
    if (data == NULL) {
        data = (uint16_t *)malloc(sizeof(uint16_t) * 65536);
        if (data == NULL) return 0;
    }
    memcpy(data, table, sizeof(uint16_t) * 65536);
    STORE(&g_tables[id], data);
    return 1;
}

/* colour_table.apply, line for line: whole blocks only; BC1 blocks keep
 * their opaque four-colour mode (swap colours and indices when the table
 * turns the order around), three-colour BC1 blocks are left as made. */
static void recolour(const uint16_t *t, unsigned char *buf, int64_t file_offset, int64_t length,
                     int32_t bs) {
    int64_t start = (file_offset > 128 ? file_offset : 128) - 128;
    int64_t first = 128 + ((start + bs - 1) / bs) * bs;
    int64_t end = file_offset + length;
    int64_t count = (end - first) / bs;
    if (count <= 0) return;
    unsigned char *p = buf + (first - file_offset);
    for (int64_t i = 0; i < count; i++, p += bs) {
        unsigned char *c = bs == 16 ? p + 8 : p;
        uint16_t c0 = (uint16_t)(c[0] | (c[1] << 8));
        uint16_t c1 = (uint16_t)(c[2] | (c[3] << 8));
        uint16_t n0 = t[c0];
        uint16_t n1 = t[c1];
        if (bs == 8) {
            if (c0 > c1) {
                if (n0 < n1) {
                    uint16_t tmp = n0;
                    n0 = n1;
                    n1 = tmp;
                    c[4] ^= 0x55; c[5] ^= 0x55; c[6] ^= 0x55; c[7] ^= 0x55;
                } else if (n0 == n1) {
                    c[4] = c[5] = c[6] = c[7] = 0;
                    if (n0 > 0) n1 = (uint16_t)(n0 - 1);
                }
            } else {
                n0 = c0;
                n1 = c1;
            }
        }
        c[0] = (unsigned char)(n0 & 0xff);
        c[1] = (unsigned char)(n0 >> 8);
        c[2] = (unsigned char)(n1 & 0xff);
        c[3] = (unsigned char)(n1 >> 8);
    }
}

AOFAST_API void aofast_recolour(const uint16_t *table, char *data, int64_t file_offset,
                                int64_t length, int32_t block_size) {
    if (table == NULL || data == NULL || length <= 0) return;
    if (block_size != 8 && block_size != 16) return;
    recolour(table, (unsigned char *)data, file_offset, length, block_size);
}

/* ------------------------------------------------------------------------
 * The read
 * ---------------------------------------------------------------------- */

static int to_python(aofast_read_fn python_read, const char *path, char *buf, size_t size,
                     int64_t offset, void *fi, int64_t *reason) {
    if (reason != NULL) {
        ADD(&g_deferred, 1);
        ADD(reason, 1);
    }
    return python_read(path, buf, size, offset, fi);
}

static int rows_checked(slot_t *s, int64_t offset, int64_t end) {
    int64_t mm0_end = s->row_start + s->row_bytes * s->rows;
    if (end <= s->row_start || offset >= mm0_end) return 1;
    int64_t first = offset > s->row_start ? (offset - s->row_start) / s->row_bytes : 0;
    int64_t last_pos = (end < mm0_end ? end : mm0_end) - 1;
    int64_t last = (last_pos - s->row_start) / s->row_bytes;
    if (last >= s->rows) last = s->rows - 1;
    uint64_t mask = 0;
    for (int64_t row = first; row <= last; row++) mask |= (uint64_t)1 << row;
    return (LOAD(&s->verified) & mask) == mask;
}

static void late_bind(slot_t *s, const char *path, uint64_t fh);

AOFAST_API int aofast_read_mount(int32_t mount, const char *path, char *buf, size_t size,
                                 int64_t offset, void *fi) {
    if (mount < 0 || mount >= AOFAST_MOUNTS) return 0;
    aofast_read_fn python_read = LOAD(&g_python_read[mount]);
    if (python_read == NULL) return 0;  /* never installed without it */
    int32_t fh_offset = LOAD(&g_fh_offset);
    if (fi == NULL || fh_offset < 0 || !LOAD(&g_enabled)) {
        return to_python(python_read, path, buf, size, offset, fi, NULL);
    }
    uint64_t fh;
    memcpy(&fh, (const char *)fi + fh_offset, sizeof fh);
    uint32_t gen;
    slot_t *s = slot_of(fh, &gen);
    if (s == NULL) return to_python(python_read, path, buf, size, offset, fi, NULL);

    ADD(&s->refs, 1);
    int32_t state = LOAD(&s->state);
    if ((state == SLOT_LAZY || state == SLOT_BINDING) && LOAD(&s->generation) == gen) {
        late_bind(s, path, fh);
    }
    if (LOAD(&s->state) != SLOT_ACTIVE || LOAD(&s->generation) != gen) {
        SUB(&s->refs, 1);
        return to_python(python_read, path, buf, size, offset, fi, &g_deferred_closed);
    }
    if (offset < 0 || buf == NULL) {
        SUB(&s->refs, 1);
        return to_python(python_read, path, buf, size, offset, fi, &g_deferred_closed);
    }
    if (offset >= s->size || size == 0) {
        ADD(&s->reads, 1);
        SUB(&s->refs, 1);
        ADD(&g_past_end, 1);
        return 0;
    }
    int64_t length = (int64_t)size;
    if (length > s->size - offset) length = s->size - offset;
    if (length > 0x7fffffff) length = 0x7fffffff;
    int64_t end = offset + length;

    /* Every read of this open is classified here, also those handed to
     * Python, so the cursor sees them all (Python skips its own). */
    int32_t header, wanted, first_needed;
    cursor_lock(s);
    classify(s->starts, s->level_count, &s->last_end, &s->header_chunk_end, offset, length,
             &header, &wanted, &first_needed);
    cursor_unlock(s);
    if (wanted >= 0 && wanted < AOFAST_MAX_LEVELS) ADD(&s->wanted[wanted], 1);

    int ok;
    if (s->finest_level > 0) {
        /* DiskTexture._read_partial: the header from the file, the bytes of
         * levels the file does not hold as stand-in blocks, the rest from
         * the file. A read that needs such a level goes to Python, which
         * serves the open from a live tile. */
        int64_t boundary = s->starts[s->finest_level];
        int64_t needed_start = first_needed < s->level_count ? s->starts[first_needed] : end;
        if (needed_start < offset) needed_start = offset;
        if (needed_start < (end < boundary ? end : boundary)) {
            SUB(&s->refs, 1);
            return to_python(python_read, path, buf, size, offset, fi, &g_deferred_level);
        }
        ok = 1;
        if (offset < 128) {
            int64_t header_end = end < 128 ? end : 128;
            ok = read_exact(s, buf, header_end - offset, offset);
        }
        int64_t standin_start = offset > 128 ? offset : 128;
        int64_t standin_end = end < boundary ? end : boundary;
        if (ok && standin_start < standin_end) {
            int64_t bs = s->block_size;
            int64_t phase = (standin_start - 128) % bs;
            char *dst = buf + (standin_start - offset);
            int64_t count = standin_end - standin_start;
            int64_t filled = count < bs ? count : bs;
            for (int64_t i = 0; i < filled; i++) dst[i] = (char)s->standin[(phase + i) % bs];
            /* The pattern repeats every block: copy what is filled onto the
             * rest, doubling (filled stays a whole number of blocks). */
            while (filled < count) {
                int64_t chunk = filled < count - filled ? filled : count - filled;
                memcpy(dst + filled, dst, (size_t)chunk);
                filled += chunk;
            }
        }
        int64_t file_start = offset > boundary ? offset : boundary;
        if (ok && file_start < end) {
            ok = read_tail(s, buf + (file_start - offset), end - file_start, file_start);
        }
    } else {
        if (!rows_checked(s, offset, end)) {
            SUB(&s->refs, 1);
            return to_python(python_read, path, buf, size, offset, fi, &g_deferred_rows);
        }
        ok = read_exact(s, buf, length, offset);
    }
    if (ok && s->table >= 0) {
        recolour(g_tables[s->table], (unsigned char *)buf, offset, length, s->block_size);
    }
    if (ok) ADD(&s->reads, 1);
    SUB(&s->refs, 1);
    if (!ok) return to_python(python_read, path, buf, size, offset, fi, &g_deferred_io);
    ADD(&g_reads, 1);
    ADD(&g_bytes, length);
    return (int)length;
}

/* One entry point per mount: FUSE does not say which mount a read is for. */
#define AOFAST_ENTRY(k)                                                                   \
    static int aofast_entry_##k(const char *path, char *buf, size_t size, int64_t offset, \
                                void *fi) {                                               \
        return aofast_read_mount(k, path, buf, size, offset, fi);                         \
    }
AOFAST_ENTRY(0) AOFAST_ENTRY(1) AOFAST_ENTRY(2) AOFAST_ENTRY(3)
AOFAST_ENTRY(4) AOFAST_ENTRY(5) AOFAST_ENTRY(6) AOFAST_ENTRY(7)
AOFAST_ENTRY(8) AOFAST_ENTRY(9) AOFAST_ENTRY(10) AOFAST_ENTRY(11)
AOFAST_ENTRY(12) AOFAST_ENTRY(13) AOFAST_ENTRY(14) AOFAST_ENTRY(15)
AOFAST_ENTRY(16) AOFAST_ENTRY(17) AOFAST_ENTRY(18) AOFAST_ENTRY(19)
AOFAST_ENTRY(20) AOFAST_ENTRY(21) AOFAST_ENTRY(22) AOFAST_ENTRY(23)
AOFAST_ENTRY(24) AOFAST_ENTRY(25) AOFAST_ENTRY(26) AOFAST_ENTRY(27)
AOFAST_ENTRY(28) AOFAST_ENTRY(29) AOFAST_ENTRY(30) AOFAST_ENTRY(31)

static const aofast_read_fn g_entries[AOFAST_MOUNTS] = {
    aofast_entry_0,  aofast_entry_1,  aofast_entry_2,  aofast_entry_3,  aofast_entry_4,
    aofast_entry_5,  aofast_entry_6,  aofast_entry_7,  aofast_entry_8,  aofast_entry_9,
    aofast_entry_10, aofast_entry_11, aofast_entry_12, aofast_entry_13, aofast_entry_14,
    aofast_entry_15, aofast_entry_16, aofast_entry_17, aofast_entry_18, aofast_entry_19,
    aofast_entry_20, aofast_entry_21, aofast_entry_22, aofast_entry_23, aofast_entry_24,
    aofast_entry_25, aofast_entry_26, aofast_entry_27, aofast_entry_28, aofast_entry_29,
    aofast_entry_30, aofast_entry_31,
};

AOFAST_API aofast_read_fn aofast_entry(int32_t mount) {
    if (mount < 0 || mount >= AOFAST_MOUNTS) return NULL;
    return g_entries[mount];
}

/* ------------------------------------------------------------------------
 * The native open (ready share plan, step 1c)
 * ---------------------------------------------------------------------- */

#ifdef _WIN32
static SRWLOCK g_rows_lock = SRWLOCK_INIT;
static SRWLOCK g_notes_lock = SRWLOCK_INIT;
  #define ROWS_READ() AcquireSRWLockShared(&g_rows_lock)
  #define ROWS_READ_END() ReleaseSRWLockShared(&g_rows_lock)
  #define ROWS_WRITE() AcquireSRWLockExclusive(&g_rows_lock)
  #define ROWS_WRITE_END() ReleaseSRWLockExclusive(&g_rows_lock)
  #define NOTES_LOCK() AcquireSRWLockExclusive(&g_notes_lock)
  #define NOTES_UNLOCK() ReleaseSRWLockExclusive(&g_notes_lock)
static SRWLOCK g_folders_lock = SRWLOCK_INIT;
  #define FOLDERS_READ() AcquireSRWLockShared(&g_folders_lock)
  #define FOLDERS_READ_END() ReleaseSRWLockShared(&g_folders_lock)
  #define FOLDERS_WRITE() AcquireSRWLockExclusive(&g_folders_lock)
  #define FOLDERS_WRITE_END() ReleaseSRWLockExclusive(&g_folders_lock)
static int64_t thread_id(void) { return (int64_t)GetCurrentThreadId(); }

AOFAST_API int64_t aofast_now_ns(void) {
    static int64_t frequency = 0;
    LARGE_INTEGER t;
    int64_t f = LOAD(&frequency);
    if (f == 0) {
        QueryPerformanceFrequency(&t);
        f = t.QuadPart;
        STORE(&frequency, f);
    }
    QueryPerformanceCounter(&t);
    return (t.QuadPart / f) * 1000000000LL + (t.QuadPart % f) * 1000000000LL / f;
}
#else
static pthread_rwlock_t g_rows_lock = PTHREAD_RWLOCK_INITIALIZER;
static pthread_mutex_t g_notes_lock = PTHREAD_MUTEX_INITIALIZER;
  #define ROWS_READ() pthread_rwlock_rdlock(&g_rows_lock)
  #define ROWS_READ_END() pthread_rwlock_unlock(&g_rows_lock)
  #define ROWS_WRITE() pthread_rwlock_wrlock(&g_rows_lock)
  #define ROWS_WRITE_END() pthread_rwlock_unlock(&g_rows_lock)
  #define NOTES_LOCK() pthread_mutex_lock(&g_notes_lock)
  #define NOTES_UNLOCK() pthread_mutex_unlock(&g_notes_lock)
static pthread_rwlock_t g_folders_lock = PTHREAD_RWLOCK_INITIALIZER;
  #define FOLDERS_READ() pthread_rwlock_rdlock(&g_folders_lock)
  #define FOLDERS_READ_END() pthread_rwlock_unlock(&g_folders_lock)
  #define FOLDERS_WRITE() pthread_rwlock_wrlock(&g_folders_lock)
  #define FOLDERS_WRITE_END() pthread_rwlock_unlock(&g_folders_lock)
static int64_t thread_id(void) { return (int64_t)(uintptr_t)pthread_self(); }

AOFAST_API int64_t aofast_now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec;
}
#endif

typedef struct {
    aofast_getattr_fn getattr_fn;
    aofast_fgetattr_fn fgetattr_fn;
    aofast_fi_fn open_fn;
    aofast_fi_fn release_fn;
    aofast_bind_fn bind_fn;
    int32_t enabled;                   /* atomic */
    int32_t st_size;                   /* 0: no template yet */
    int32_t size_offset;
    int32_t time_count;
    int32_t time_width;
    int32_t time_offsets[3];
    unsigned char st[AOFAST_STAT_MAX];
} open_mount_t;

static open_mount_t g_open[AOFAST_MOUNTS];
static int32_t g_flags_offset = -1;
static int32_t g_open_trace = 0;

static int64_t g_getattrs, g_opens, g_unread, g_late, g_queued, g_dropped, g_refused,
    g_misses_dds, g_no_slot;

/* -- the ready table: an index of row numbers over a pool of rows --------- */

#define INDEX_SIZE (AOFAST_ROWS * 2)  /* a power of two, at most half full */
#define INDEX_MASK (INDEX_SIZE - 1)

typedef struct {
    int64_t size;
    uint32_t id;
    uint32_t hash;
    char path[AOFAST_PATH_MAX];
} row_t;

static row_t *g_rows;         /* AOFAST_ROWS of them, from the first put on */
static int32_t *g_index;      /* row + 1, or 0 */
static int32_t *g_free_rows;  /* a stack of free row numbers */
static int32_t g_free_count;
static int64_t g_row_count;

/* The path's hash and length; length 0 when it cannot be in the table. */
static uint32_t hash_path(const char *path, size_t *length) {
    uint32_t h = 2166136261u;
    size_t n = 0;
    *length = 0;
    for (; path[n] != '\0'; n++) {
        if (n + 1 >= AOFAST_PATH_MAX) return 0;
        h = (h ^ (unsigned char)path[n]) * 16777619u;
    }
    *length = n;
    return h ^ (h >> 15);
}

/* The index position of a path, or -1. Under either lock. The index is at
 * most half full, so the search ends. */
static int32_t find_position(const char *path, size_t length, uint32_t hash) {
    if (g_index == NULL) return -1;
    for (uint32_t i = hash & INDEX_MASK;; i = (i + 1) & INDEX_MASK) {
        int32_t row = g_index[i];
        if (row == 0) return -1;
        const row_t *r = &g_rows[row - 1];
        if (r->hash == hash && memcmp(r->path, path, length + 1) == 0) return (int32_t)i;
    }
}

AOFAST_API int32_t aofast_ready_find(const char *path, int64_t *size, uint32_t *id) {
    size_t length;
    if (path == NULL) return 0;
    uint32_t hash = hash_path(path, &length);
    if (length == 0) return 0;
    int32_t found = 0;
    ROWS_READ();
    int32_t at = find_position(path, length, hash);
    if (at >= 0) {
        const row_t *r = &g_rows[g_index[at] - 1];
        if (size != NULL) *size = r->size;
        if (id != NULL) *id = r->id;
        found = 1;
    }
    ROWS_READ_END();
    return found;
}

static int make_table(void) {
    if (g_rows != NULL) return 1;
    row_t *rows = (row_t *)calloc(AOFAST_ROWS, sizeof(row_t));
    int32_t *index = (int32_t *)calloc(INDEX_SIZE, sizeof(int32_t));
    int32_t *free_rows = (int32_t *)malloc(AOFAST_ROWS * sizeof(int32_t));
    if (rows == NULL || index == NULL || free_rows == NULL) {
        free(rows);
        free(index);
        free(free_rows);
        return 0;
    }
    for (int32_t i = 0; i < AOFAST_ROWS; i++) free_rows[i] = AOFAST_ROWS - 1 - i;
    g_free_count = AOFAST_ROWS;
    g_free_rows = free_rows;
    g_index = index;
    g_rows = rows;
    return 1;
}

AOFAST_API int32_t aofast_ready_put(const char *path, int64_t size, uint32_t id) {
    size_t length = 0;
    uint32_t hash = path != NULL ? hash_path(path, &length) : 0;
    int32_t ok = 0;
    if (length > 0 && size > 0) {
        ROWS_WRITE();
        if (make_table()) {
            int32_t at = find_position(path, length, hash);
            if (at >= 0) {
                row_t *r = &g_rows[g_index[at] - 1];
                r->size = size;
                r->id = id;
                ok = 1;
            } else if (g_free_count > 0) {
                int32_t row = g_free_rows[--g_free_count];
                row_t *r = &g_rows[row];
                r->size = size;
                r->id = id;
                r->hash = hash;
                memcpy(r->path, path, length + 1);
                uint32_t i = hash & INDEX_MASK;
                while (g_index[i] != 0) i = (i + 1) & INDEX_MASK;
                g_index[i] = row + 1;
                ADD(&g_row_count, 1);
                ok = 1;
            }
        }
        ROWS_WRITE_END();
    }
    if (!ok) ADD(&g_refused, 1);
    return ok;
}

AOFAST_API int32_t aofast_ready_drop(const char *path) {
    size_t length;
    if (path == NULL) return 0;
    uint32_t hash = hash_path(path, &length);
    if (length == 0) return 0;
    int32_t found = 0;
    ROWS_WRITE();
    int32_t at = find_position(path, length, hash);
    if (at >= 0) {
        g_free_rows[g_free_count++] = g_index[at] - 1;
        SUB(&g_row_count, 1);
        /* Close the gap: a later row of the run moves up when the hole is
         * not before its own first position, so no search meets a hole on
         * the way to a row. */
        uint32_t hole = (uint32_t)at;
        for (uint32_t j = (hole + 1) & INDEX_MASK; g_index[j] != 0; j = (j + 1) & INDEX_MASK) {
            uint32_t home = g_rows[g_index[j] - 1].hash & INDEX_MASK;
            if (((j - home) & INDEX_MASK) >= ((j - hole) & INDEX_MASK)) {
                g_index[hole] = g_index[j];
                hole = j;
            }
        }
        g_index[hole] = 0;
        found = 1;
    }
    ROWS_WRITE_END();
    return found;
}

AOFAST_API void aofast_ready_clear(void) {
    ROWS_WRITE();
    if (g_rows != NULL) {
        memset(g_index, 0, INDEX_SIZE * sizeof(int32_t));
        for (int32_t i = 0; i < AOFAST_ROWS; i++) g_free_rows[i] = AOFAST_ROWS - 1 - i;
        g_free_count = AOFAST_ROWS;
        STORE(&g_row_count, 0);
    }
    ROWS_WRITE_END();
}

/* -- folders (OrthoStreamXP gap plan, round 2, segment A) ----------------- */

#define FOLDER_SLOTS (AOFAST_FOLDERS * 2)  /* a power of two, at most half full */
#define FOLDER_MASK (FOLDER_SLOTS - 1)

typedef struct {
    int64_t deadline_ns;  /* answered here until then (aofast_now_ns) */
    uint32_t hash;
    int32_t st_size;      /* 0: an empty slot */
    char path[AOFAST_PATH_MAX];
    unsigned char st[AOFAST_STAT_MAX];
} folder_t;

/* One table per mount, from its first put on; changed under the write lock.
 * The counts are read without the lock to skip a mount that keeps none. */
static folder_t *g_folders[AOFAST_MOUNTS];
static int32_t g_folder_count[AOFAST_MOUNTS];  /* atomic */
static int64_t g_folder_answers, g_folders_kept;

/* The slot of a path, or -1. Under either lock. A table is at most half
 * full, so the search ends. */
static int32_t folder_position(const folder_t *slots, const char *path, size_t length,
                               uint32_t hash) {
    for (uint32_t i = hash & FOLDER_MASK;; i = (i + 1) & FOLDER_MASK) {
        const folder_t *f = &slots[i];
        if (f->st_size == 0) return -1;
        if (f->hash == hash && memcmp(f->path, path, length + 1) == 0) return (int32_t)i;
    }
}

/* Under the write lock. */
static void folders_empty(int32_t mount) {
    if (g_folders[mount] != NULL) memset(g_folders[mount], 0, FOLDER_SLOTS * sizeof(folder_t));
    SUB(&g_folders_kept, LOAD(&g_folder_count[mount]));
    STORE(&g_folder_count[mount], 0);
}

static void folders_drop(int32_t mount) {
    if (mount < 0 || mount >= AOFAST_MOUNTS) return;
    FOLDERS_WRITE();
    folders_empty(mount);
    FOLDERS_WRITE_END();
}

AOFAST_API int32_t aofast_folder_put(int32_t mount, const char *path, const void *st,
                                     int32_t st_size, int64_t keep_ns) {
    size_t length = 0;
    if (mount < 0 || mount >= AOFAST_MOUNTS || path == NULL || st == NULL) return 0;
    if (st_size <= 0 || st_size > AOFAST_STAT_MAX || keep_ns <= 0) return 0;
    uint32_t hash = hash_path(path, &length);
    if (length == 0) return 0;
    int64_t deadline = aofast_now_ns() + keep_ns;
    int32_t ok = 0;
    FOLDERS_WRITE();
    folder_t *slots = g_folders[mount];
    if (slots == NULL) {
        slots = (folder_t *)calloc(FOLDER_SLOTS, sizeof(folder_t));
        g_folders[mount] = slots;
    }
    if (slots != NULL) {
        int32_t at = folder_position(slots, path, length, hash);
        if (at < 0 && LOAD(&g_folder_count[mount]) >= AOFAST_FOLDERS) {
            folders_empty(mount);  /* full: start over, as Python's memory does */
        }
        if (at < 0) {
            uint32_t i = hash & FOLDER_MASK;
            while (slots[i].st_size != 0) i = (i + 1) & FOLDER_MASK;
            at = (int32_t)i;
            slots[at].hash = hash;
            memcpy(slots[at].path, path, length + 1);
            ADD(&g_folder_count[mount], 1);
            ADD(&g_folders_kept, 1);
        }
        folder_t *f = &slots[at];
        memcpy(f->st, st, (size_t)st_size);
        f->st_size = st_size;
        f->deadline_ns = deadline;
        ok = 1;
    }
    FOLDERS_WRITE_END();
    return ok;
}

/* Copy a kept folder's struct stat to `st` (`cap` bytes of room): the bytes
 * copied, or 0. */
static int32_t folder_copy(int32_t mount, const char *path, void *st, int32_t cap) {
    size_t length;
    if (LOAD(&g_folder_count[mount]) == 0) return 0;
    uint32_t hash = hash_path(path, &length);
    if (length == 0) return 0;
    int64_t now = aofast_now_ns();
    int32_t copied = 0;
    FOLDERS_READ();
    const folder_t *slots = g_folders[mount];
    if (slots != NULL) {
        int32_t at = folder_position(slots, path, length, hash);
        if (at >= 0 && slots[at].deadline_ns > now && slots[at].st_size <= cap) {
            memcpy(st, slots[at].st, (size_t)slots[at].st_size);
            copied = slots[at].st_size;
        }
    }
    FOLDERS_READ_END();
    return copied;
}

AOFAST_API int32_t aofast_folder_find(int32_t mount, const char *path, void *st,
                                      int32_t st_size) {
    if (mount < 0 || mount >= AOFAST_MOUNTS || path == NULL || st == NULL || st_size <= 0) {
        return 0;
    }
    return folder_copy(mount, path, st, st_size);
}

AOFAST_API void aofast_folder_clear(int32_t mount) { folders_drop(mount); }

AOFAST_API void aofast_folder_stats(int64_t *answered, int64_t *folders) {
    if (answered != NULL) *answered = LOAD(&g_folder_answers);
    if (folders != NULL) *folders = LOAD(&g_folders_kept);
}

/* A getattr of a folder Python put here: 1 when `st` holds the answer. The
 * buffer FUSE gives is the struct stat Python's copy was made from. */
static int answer_folder(int32_t mount, const char *path, void *st) {
    if (folder_copy(mount, path, st, AOFAST_STAT_MAX) == 0) return 0;
    ADD(&g_folder_answers, 1);
    return 1;
}

/* -- the notes ------------------------------------------------------------ */

/* Places hints may not take, so that a release finds room. */
#define NOTES_FOR_RELEASES 4096

static aofast_note g_notes[AOFAST_NOTES];
static uint32_t g_notes_head, g_notes_count;  /* under g_notes_lock */

static int push_note(int32_t kind, int32_t mount, uint32_t row_id, int32_t flags, uint64_t handle,
                     int64_t end_ns, int64_t took_ns) {
    uint32_t limit =
        kind == AOFAST_NOTE_RELEASE ? AOFAST_NOTES : AOFAST_NOTES - NOTES_FOR_RELEASES;
    int ok = 0;
    NOTES_LOCK();
    if (g_notes_count < limit) {
        aofast_note *n = &g_notes[(g_notes_head + g_notes_count) % AOFAST_NOTES];
        n->kind = kind;
        n->mount = mount;
        n->row_id = row_id;
        n->flags = flags;
        n->handle = handle;
        n->tid = thread_id();
        n->end_ns = end_ns;
        n->took_ns = took_ns;
        g_notes_count++;
        ok = 1;
    }
    NOTES_UNLOCK();
    if (!ok && kind != AOFAST_NOTE_RELEASE) ADD(&g_dropped, 1);
    return ok;
}

AOFAST_API int32_t aofast_notes(aofast_note *out, int32_t cap) {
    int32_t count = 0;
    if (out == NULL) return 0;
    NOTES_LOCK();
    while (count < cap && g_notes_count > 0) {
        out[count++] = g_notes[g_notes_head];
        g_notes_head = (g_notes_head + 1) % AOFAST_NOTES;
        g_notes_count--;
    }
    NOTES_UNLOCK();
    return count;
}

/* -- mounts --------------------------------------------------------------- */

AOFAST_API int32_t aofast_open_attach(int32_t mount, int32_t flags_offset,
                                      aofast_getattr_fn getattr_fn,
                                      aofast_fgetattr_fn fgetattr_fn, aofast_fi_fn open_fn,
                                      aofast_fi_fn release_fn, aofast_bind_fn bind_fn) {
    if (mount < 0 || mount >= AOFAST_MOUNTS || flags_offset < 0) return 0;
    if (open_fn == NULL || release_fn == NULL || bind_fn == NULL) return 0;
    if (getattr_fn == NULL && fgetattr_fn == NULL) return 0;
    open_mount_t *m = &g_open[mount];
    STORE(&m->enabled, 0);
    m->st_size = 0;
    folders_drop(mount);  /* a new mount starts with none */
    STORE(&m->getattr_fn, getattr_fn);
    STORE(&m->fgetattr_fn, fgetattr_fn);
    STORE(&m->open_fn, open_fn);
    STORE(&m->release_fn, release_fn);
    STORE(&m->bind_fn, bind_fn);
    STORE(&g_flags_offset, flags_offset);
    return 1;
}

AOFAST_API int32_t aofast_open_template(int32_t mount, const void *st, int32_t st_size,
                                        int32_t size_offset, const int32_t *time_offsets,
                                        int32_t time_count, int32_t time_width) {
    if (mount < 0 || mount >= AOFAST_MOUNTS || st == NULL || time_offsets == NULL) return 0;
    open_mount_t *m = &g_open[mount];
    if (LOAD(&m->enabled)) return 0;
    if (st_size <= 0 || st_size > AOFAST_STAT_MAX) return 0;
    if (size_offset < 0 || size_offset + 8 > st_size) return 0;
    if (time_count < 0 || time_count > 3 || (time_width != 4 && time_width != 8)) return 0;
    for (int32_t i = 0; i < time_count; i++) {
        if (time_offsets[i] < 0 || time_offsets[i] + time_width > st_size) return 0;
    }
    memcpy(m->st, st, (size_t)st_size);
    memcpy(m->time_offsets, time_offsets, sizeof(int32_t) * (size_t)time_count);
    m->size_offset = size_offset;
    m->time_count = time_count;
    m->time_width = time_width;
    m->st_size = st_size;
    return 1;
}

AOFAST_API int32_t aofast_open_enable(int32_t mount, int32_t enabled) {
    if (mount < 0 || mount >= AOFAST_MOUNTS) return 0;
    open_mount_t *m = &g_open[mount];
    if (enabled && (m->st_size == 0 || LOAD(&m->open_fn) == NULL || LOAD(&g_fh_offset) < 0)) {
        return 0;
    }
    STORE(&m->enabled, enabled ? 1 : 0);
    return 1;
}

AOFAST_API void aofast_open_trace(int32_t enabled) { STORE(&g_open_trace, enabled ? 1 : 0); }

AOFAST_API void aofast_get_open_stats(aofast_open_stats *out) {
    if (out == NULL) return;
    out->getattrs = LOAD(&g_getattrs);
    out->opens = LOAD(&g_opens);
    out->opens_unread = LOAD(&g_unread);
    out->late_opens = LOAD(&g_late);
    out->releases_queued = LOAD(&g_queued);
    out->notes_dropped = LOAD(&g_dropped);
    out->rows = LOAD(&g_row_count);
    out->puts_refused = LOAD(&g_refused);
    out->misses_dds = LOAD(&g_misses_dds);
    out->no_slot = LOAD(&g_no_slot);
}

/* -- getattr -------------------------------------------------------------- */

AOFAST_API int64_t aofast_slot_size(uint64_t handle) {
    uint32_t gen;
    slot_t *s = slot_of(handle, &gen);
    if (s == NULL) return -1;
    int64_t size = -1;
    ADD(&s->refs, 1);
    int32_t state = LOAD(&s->state);
    if ((state == SLOT_LAZY || state == SLOT_BINDING || state == SLOT_ACTIVE ||
         state == SLOT_DISABLED) && LOAD(&s->generation) == gen) {
        size = s->size;
    }
    SUB(&s->refs, 1);
    return size;
}

/* Answer from the open's own size, or else from the table, or else from the
 * folders Python put here (whether or not textures are answered here now).
 * 0: ask Python. */
static int answer_getattr(int32_t mount, const char *path, void *st, void *fi) {
    open_mount_t *m = &g_open[mount];
    if (st == NULL || path == NULL) return 0;
    if (!LOAD(&m->enabled)) return answer_folder(mount, path, st);
    int trace = LOAD(&g_open_trace);
    int64_t started = trace ? aofast_now_ns() : 0;
    int64_t size = -1, row_size = -1;
    uint32_t id = 0;
    if (fi != NULL) {
        uint64_t fh;
        memcpy(&fh, (const char *)fi + LOAD(&g_fh_offset), sizeof fh);
        size = aofast_slot_size(fh);
    }
    if ((size < 0 || trace) && aofast_ready_find(path, &row_size, &id) && size < 0) {
        size = row_size;
    }
    if (size < 0) return answer_folder(mount, path, st);
    unsigned char *out = (unsigned char *)st;
    memcpy(out, m->st, (size_t)m->st_size);
    memcpy(out + m->size_offset, &size, sizeof size);
    int64_t now = (int64_t)time(NULL);
    int32_t now32 = (int32_t)now;
    for (int32_t i = 0; i < m->time_count; i++) {
        if (m->time_width == 8) {
            memcpy(out + m->time_offsets[i], &now, sizeof now);
        } else {
            memcpy(out + m->time_offsets[i], &now32, sizeof now32);
        }
    }
    ADD(&g_getattrs, 1);
    if (trace && id != 0) {
        int64_t end = aofast_now_ns();
        push_note(AOFAST_NOTE_GETATTR, mount, id, 0, 0, end, end - started);
    }
    return 1;
}

#define NO_ENTRY (-2)  /* -ENOENT; a callback that is missing was never installed */

static int getattr_mount(int32_t mount, const char *path, void *st) {
    if (answer_getattr(mount, path, st, NULL)) return 0;
    aofast_getattr_fn fn = LOAD(&g_open[mount].getattr_fn);
    return fn != NULL ? fn(path, st) : NO_ENTRY;
}

static int fgetattr_mount(int32_t mount, const char *path, void *st, void *fi) {
    if (answer_getattr(mount, path, st, fi)) return 0;
    aofast_fgetattr_fn fn = LOAD(&g_open[mount].fgetattr_fn);
    return fn != NULL ? fn(path, st, fi) : NO_ENTRY;
}

/* -- open ----------------------------------------------------------------- */

static int ends_with_dds(const char *path) {
    size_t n = strlen(path);
    return n >= 4 && memcmp(path + n - 4, ".dds", 4) == 0;
}

static int answer_open(int32_t mount, const char *path, void *fi) {
    if (path == NULL || fi == NULL || !LOAD(&g_open[mount].enabled)) return 0;
    int64_t started = aofast_now_ns();
    int32_t flags;
    memcpy(&flags, (const char *)fi + LOAD(&g_flags_offset), sizeof flags);
    if ((flags & 3) != 0) return 0;  /* not read-only */
    int64_t size;
    uint32_t id;
    if (!aofast_ready_find(path, &size, &id)) {
        if (ends_with_dds(path)) ADD(&g_misses_dds, 1);
        return 0;
    }
    int32_t idx = claim_slot();
    if (idx < 0) {
        ADD(&g_no_slot, 1);
        return 0;
    }
    slot_t *s = &g_slots[idx];
#ifdef _WIN32
    s->file = NULL;
#else
    s->fd = -1;
#endif
    s->size = size;
    s->level_count = 0;
    s->table = -1;
    s->bound = 0;
    s->late = 1;
    s->mount = mount;
    s->row_id = id;
    for (int32_t i = 0; i < AOFAST_MAX_LEVELS; i++) STORE(&s->wanted[i], 0);
    STORE(&s->reads, 0);
    uint64_t handle = handle_of(idx);
    STORE(&s->state, SLOT_LAZY);
    memcpy((char *)fi + LOAD(&g_fh_offset), &handle, sizeof handle);
    ADD(&g_opens, 1);
    int64_t end = aofast_now_ns();
    push_note(AOFAST_NOTE_OPEN, mount, id, flags, handle, end, end - started);
    return 1;
}

static int open_mount(int32_t mount, const char *path, void *fi) {
    if (answer_open(mount, path, fi)) return 0;
    aofast_fi_fn fn = LOAD(&g_open[mount].open_fn);
    return fn != NULL ? fn(path, fi) : NO_ENTRY;
}

/* A read of a handle that has no file yet: ask Python for it. Called with a
 * reference and returns with one; none is held while Python runs. */
static void late_bind(slot_t *s, const char *path, uint64_t fh) {
    int32_t mount = s->mount;
    if (cas32(&s->state, SLOT_LAZY, SLOT_BINDING)) ADD(&g_late, 1);
    SUB(&s->refs, 1);
    if (mount >= 0 && mount < AOFAST_MOUNTS) {
        aofast_bind_fn fn = LOAD(&g_open[mount].bind_fn);
        if (fn != NULL) fn(path, fh);
    }
    ADD(&s->refs, 1);
}

/* The slot of a late open that may take this file, or NULL. */
static slot_t *bindable(uint64_t handle, int64_t size, const int64_t *starts, int32_t n,
                        int64_t row_start, int64_t row_bytes, int32_t rows, int32_t finest_level,
                        int32_t block_size, int32_t table) {
    uint32_t gen;
    slot_t *s = slot_of(handle, &gen);
    if (s == NULL || starts == NULL || LOAD(&s->generation) != gen) return NULL;
    /* A read that came to Python another way: from here the handle is
     * Python's to release. */
    if (cas32(&s->state, SLOT_LAZY, SLOT_BINDING)) ADD(&g_late, 1);
    if (LOAD(&s->state) != SLOT_BINDING || !s->late || s->size != size) return NULL;
    if (!layout_ok(size, starts, n, row_start, row_bytes, rows)) return NULL;
    if (!partial_ok(n, finest_level, block_size, table)) return NULL;
    return s;
}

#ifdef _WIN32
AOFAST_API int32_t aofast_bind_w(uint64_t handle, const wchar_t *path, int64_t size,
                                 int64_t mtime_ns, const int64_t *level_starts,
                                 int32_t level_count, int64_t row_start, int64_t row_bytes,
                                 int32_t rows, uint64_t verified, int32_t finest_level,
                                 int32_t block_size, int32_t table) {
    slot_t *s = bindable(handle, size, level_starts, level_count, row_start, row_bytes, rows,
                         finest_level, block_size, table);
    HANDLE h;
    if (s == NULL || path == NULL || !open_checked_w(path, size, mtime_ns, &h)) return 0;
    s->file = h;
    if (publish((int32_t)(handle & 0xffff), size, level_starts, level_count, row_start, row_bytes,
                rows, verified, finest_level, block_size, table) == 0) {
        close_file(s);
        return 0;
    }
    return 1;
}

AOFAST_API int32_t aofast_bind(uint64_t handle, const char *path, int64_t size,
                               int64_t mtime_ns, const int64_t *level_starts,
                               int32_t level_count, int64_t row_start, int64_t row_bytes,
                               int32_t rows, uint64_t verified, int32_t finest_level,
                               int32_t block_size, int32_t table) {
    wchar_t wide[1024];
    if (path == NULL ||
        MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, path, -1, wide, 1024) <= 0) {
        return 0;
    }
    return aofast_bind_w(handle, wide, size, mtime_ns, level_starts, level_count, row_start,
                         row_bytes, rows, verified, finest_level, block_size, table);
}
#else
AOFAST_API int32_t aofast_bind(uint64_t handle, const char *path, int64_t size,
                               int64_t mtime_ns, const int64_t *level_starts,
                               int32_t level_count, int64_t row_start, int64_t row_bytes,
                               int32_t rows, uint64_t verified, int32_t finest_level,
                               int32_t block_size, int32_t table) {
    slot_t *s = bindable(handle, size, level_starts, level_count, row_start, row_bytes, rows,
                         finest_level, block_size, table);
    int fd;
    if (s == NULL || path == NULL || !open_checked(path, size, mtime_ns, &fd)) return 0;
    s->fd = fd;
    if (publish((int32_t)(handle & 0xffff), size, level_starts, level_count, row_start, row_bytes,
                rows, verified, finest_level, block_size, table) == 0) {
        close_file(s);
        return 0;
    }
    return 1;
}
#endif

/* -- release -------------------------------------------------------------- */

static int answer_release(int32_t mount, void *fi) {
    if (fi == NULL || LOAD(&g_fh_offset) < 0) return 0;
    uint64_t fh;
    memcpy(&fh, (const char *)fi + LOAD(&g_fh_offset), sizeof fh);
    uint32_t gen;
    slot_t *s = slot_of(fh, &gen);
    if (s == NULL || LOAD(&s->generation) != gen || !s->late) return 0;
    int64_t started = aofast_now_ns();
    uint32_t id = s->row_id;
    if (cas32(&s->state, SLOT_LAZY, SLOT_CLOSING)) {
        /* Never read: Python never heard of this handle. */
        while (LOAD(&s->refs) != 0) yield_cpu();
        ADD(&s->generation, 1);
        STORE(&s->state, SLOT_FREE);
        ADD(&g_unread, 1);
        if (LOAD(&g_open_trace)) {
            int64_t end = aofast_now_ns();
            push_note(AOFAST_NOTE_UNREAD, mount, id, 0, fh, end, end - started);
        }
        return 1;
    }
    if (cas32(&s->state, SLOT_ACTIVE, SLOT_RELEASED)) {
        while (LOAD(&s->refs) != 0) yield_cpu();
        close_file(s);
        int64_t end = aofast_now_ns();
        if (!push_note(AOFAST_NOTE_RELEASE, mount, id, 0, fh, end, end - started)) {
            return 0;  /* no room: Python finishes it now */
        }
        ADD(&g_queued, 1);
        return 1;
    }
    return 0;  /* Python serves this open, so Python releases it */
}

static int release_mount(int32_t mount, const char *path, void *fi) {
    if (answer_release(mount, fi)) return 0;
    aofast_fi_fn fn = LOAD(&g_open[mount].release_fn);
    return fn != NULL ? fn(path, fi) : 0;
}

/* -- one entry point per mount and callback ------------------------------- */

#define EACH_MOUNT(X)                                                                        \
    X(0) X(1) X(2) X(3) X(4) X(5) X(6) X(7) X(8) X(9) X(10) X(11) X(12) X(13) X(14) X(15)    \
    X(16) X(17) X(18) X(19) X(20) X(21) X(22) X(23) X(24) X(25) X(26) X(27) X(28) X(29)      \
    X(30) X(31)

#define OPEN_ENTRIES(k)                                                                      \
    static int getattr_entry_##k(const char *path, void *st) {                               \
        return getattr_mount(k, path, st);                                                   \
    }                                                                                        \
    static int fgetattr_entry_##k(const char *path, void *st, void *fi) {                    \
        return fgetattr_mount(k, path, st, fi);                                              \
    }                                                                                        \
    static int open_entry_##k(const char *path, void *fi) {                                  \
        return open_mount(k, path, fi);                                                      \
    }                                                                                        \
    static int release_entry_##k(const char *path, void *fi) {                               \
        return release_mount(k, path, fi);                                                   \
    }
EACH_MOUNT(OPEN_ENTRIES)

#define GETATTR_OF(k) getattr_entry_##k,
#define FGETATTR_OF(k) fgetattr_entry_##k,
#define OPEN_OF(k) open_entry_##k,
#define RELEASE_OF(k) release_entry_##k,
static const aofast_getattr_fn g_getattr_entries[AOFAST_MOUNTS] = {EACH_MOUNT(GETATTR_OF)};
static const aofast_fgetattr_fn g_fgetattr_entries[AOFAST_MOUNTS] = {EACH_MOUNT(FGETATTR_OF)};
static const aofast_fi_fn g_open_entries[AOFAST_MOUNTS] = {EACH_MOUNT(OPEN_OF)};
static const aofast_fi_fn g_release_entries[AOFAST_MOUNTS] = {EACH_MOUNT(RELEASE_OF)};

AOFAST_API void *aofast_open_entry(int32_t mount, int32_t which) {
    if (mount < 0 || mount >= AOFAST_MOUNTS) return NULL;
    switch (which) {
        case AOFAST_ENTRY_GETATTR: return (void *)g_getattr_entries[mount];
        case AOFAST_ENTRY_FGETATTR: return (void *)g_fgetattr_entries[mount];
        case AOFAST_ENTRY_OPEN: return (void *)g_open_entries[mount];
        case AOFAST_ENTRY_RELEASE: return (void *)g_release_entries[mount];
        default: return NULL;
    }
}
