/* The helper thread never calls XPLM. */
#include "wire.h"
#include <stdio.h>
#include <wchar.h>

static SRWLOCK lock = SRWLOCK_INIT;
static HANDLE stop_event, thread;
static wchar_t directory[4096];
static Endpoint endpoint;
static Catalog catalogs[3], *pending, *active;
static Snapshot snapshot, writing;
static LONG64 wanted;
static int dirty;

static uint32_t checksum(const void *p, size_t n) {
    const unsigned char *data = p;
    uint32_t crc = ~0u;
    for (size_t i = 0; i < n; ++i) {
        crc ^= data[i];
        for (int bit = 0; bit < 8; ++bit)
            crc = (crc >> 1) ^ (0xedb88320u & (0u - (crc & 1u)));
    }
    return ~crc;
}

static DWORD read_file(const wchar_t *file, void *buffer, DWORD capacity) {
    wchar_t path[4200];
    swprintf(path, 4200, L"%ls%ls", directory, file);
    HANDLE f = CreateFileW(path, GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, NULL, OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OPEN_REPARSE_POINT, NULL);
    if (f == INVALID_HANDLE_VALUE) return 0;
    LARGE_INTEGER bytes;
    DWORD n = 0;
    if (!GetFileSizeEx(f, &bytes) || bytes.QuadPart <= 0 || bytes.QuadPart > capacity ||
        !ReadFile(f, buffer, (DWORD)bytes.QuadPart, &n, NULL) || n != bytes.QuadPart)
        n = 0;
    CloseHandle(f);
    return n;
}

static int save_state(Snapshot *s) {
    wchar_t tmp[4200], target[4200];
    swprintf(tmp, 4200, L"%lsstate-%lu-%llu.tmp", directory, GetCurrentProcessId(), GetTickCount64());
    swprintf(target, 4200, L"%lsstate.bin", directory);
    DWORD bytes = s->head.count * sizeof(Reference);
    s->head.crc = checksum(s->rows, bytes);
    HANDLE f = CreateFileW(tmp, GENERIC_WRITE, 0, NULL, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE) return 0;
    DWORD n;
    int ok = WriteFile(f, s, sizeof(Header)+bytes, &n, NULL) && n == sizeof(Header)+bytes;
    CloseHandle(f);
    if (ok && MoveFileExW(tmp, target, MOVEFILE_REPLACE_EXISTING)) return 1;
    DeleteFileW(tmp);
    return 0;
}

static unsigned hash_key(uint64_t key) {
    return ((uint32_t)key * 2654435761u) >> 19;
}

const Row *lookup(const Catalog *table, uint64_t key) {
    if (!table || table->head.mode != SHOW) return NULL;
    unsigned h = hash_key(key);
    while (table->by_key[h]) {
        const Row *r = table->rows + (table->by_key[h] - 1);
        if (r->key == key) return r;
        h = (h + 1) & 8191;
    }
    return NULL;
}

static int load_catalog(Catalog *c, const Endpoint *ep, uint64_t seq) {
    Header *h = &c->head;
    DWORD bytes = read_file(L"catalog.bin", c, sizeof(Header)+sizeof(c->rows));
    if (bytes < sizeof(Header) || memcmp(h->magic, "APC1", 4) ||
        memcmp(ep->token, h->token, 16) || h->seq != seq || h->count > MAX_ROWS ||
        !h->epoch || h->mode > CLEAR || ((h->mode == SHOW) != (h->count != 0)) ||
        bytes != sizeof(Header)+sizeof(Row)*h->count ||
        checksum(c->rows, bytes-sizeof(Header)) != h->crc) return 0;
    memset(c->by_key, 0, sizeof(c->by_key));
    static const unsigned char empty[16];
    for (unsigned i = 0; i < h->count; ++i) {
        const Row *r = &c->rows[i];
        if (r->key > UINT32_MAX || !memcmp(r->asset, empty, 16) ||
            !(fabs(r->lat) <= 90 && fabs(r->lon) <= 180 &&
              r->altitude > -2000 && r->altitude < 100000) ||
            (r->level != 16 && r->level != 18) || !r->texture || r->texture > (4u<<20) ||
            !r->geometry || r->geometry > (48u<<20) || !r->triangles || r->triangles > 240000 ||
            lookup(c, r->key)) return 0;
        unsigned slot = hash_key(r->key);
        while (c->by_key[slot]) slot = (slot+1) & 8191;
        c->by_key[slot] = i + 1;
    }
    return 1;
}

static int worker_alive(const Endpoint *ep) {
    if (!ep->pid || !ep->port || memcmp(ep->magic, "APE1", 4)) return 0;
    HANDLE p = OpenProcess(SYNCHRONIZE, FALSE, ep->pid);
    if (!p) return 0;
    int alive = WaitForSingleObject(p, 0) == WAIT_TIMEOUT;
    CloseHandle(p);
    return alive;
}

static DWORD WINAPI run(void *unused) {
    (void)unused;
    ULONGLONG next_check = 0;
    uint64_t loaded = 0;
    do {
        if (GetTickCount64() >= next_check) {
            Endpoint ep = {0};
            next_check = GetTickCount64() + 1000;
            if (read_file(L"endpoint.bin", &ep, sizeof(ep)) != sizeof(ep) || !worker_alive(&ep))
                memset(&ep, 0, sizeof(ep));
            if (memcmp(&ep, &endpoint, sizeof(ep))) {
                AcquireSRWLockExclusive(&lock);
                endpoint = ep;
                pending = NULL;
                loaded = 0;
                InterlockedExchange64(&wanted, 0);
                ReleaseSRWLockExclusive(&lock);
            }
        }
        uint64_t seq = InterlockedCompareExchange64(&wanted, 0, 0);
        if (seq && seq != loaded) {
            Catalog *free_slot = catalogs;
            AcquireSRWLockExclusive(&lock);
            while (free_slot == pending || free_slot == active) free_slot++;
            ReleaseSRWLockExclusive(&lock);
            if (load_catalog(free_slot, &endpoint, seq)) {
                AcquireSRWLockExclusive(&lock);
                pending = free_slot;
                loaded = seq;
                ReleaseSRWLockExclusive(&lock);
            }
        }
        int publish = 0;
        AcquireSRWLockExclusive(&lock);
        if (dirty) {
            memcpy(&writing, &snapshot, sizeof(Header) + snapshot.head.count * sizeof(Reference));
            dirty = 0;
            publish = 1;
        }
        ReleaseSRWLockExclusive(&lock);
        if (publish && !save_state(&writing)) {
            AcquireSRWLockExclusive(&lock);
            dirty = 1;
            ReleaseSRWLockExclusive(&lock);
        }
    } while (WaitForSingleObject(stop_event, 65) == WAIT_TIMEOUT);
    return 0;
}

int io_start(const char *root) {
    /* A host can restart a plugin in a still-loaded module. No old
       catalog, pending snapshot or endpoint belongs to the new root. */
    active = pending = NULL;
    wanted = dirty = 0;
    memset(&endpoint, 0, sizeof(endpoint));
    int size = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, root, -1, directory, 4000);
    if (size <= 1) return 0;
    wcscat(directory, L"Output/AutoOrthoPhoto/");
    stop_event = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (stop_event) thread = CreateThread(NULL, 0, run, NULL, 0, NULL);
    if (!thread && stop_event) CloseHandle(stop_event);
    return thread != NULL;
}

void io_stop(void) {
    if (!thread) return;
    SetEvent(stop_event);
    CancelSynchronousIo(thread);
    WaitForSingleObject(thread, INFINITE); /* no executing code after DLL unload */
    CloseHandle(thread);
    CloseHandle(stop_event);
    thread = stop_event = NULL;
}

int io_endpoint(Endpoint *ep) {
    if (!TryAcquireSRWLockShared(&lock)) return 0;
    *ep = endpoint;
    ReleaseSRWLockShared(&lock);
    return 1;
}

void io_request(uint64_t seq) {
    InterlockedExchange64(&wanted, (LONG64)seq);
}

Catalog *io_take(Catalog *old) {
    if (!TryAcquireSRWLockExclusive(&lock)) return old;
    if (pending) {
        active = old = pending;
        pending = NULL;
    }
    ReleaseSRWLockExclusive(&lock);
    return old;
}

int io_publish(const Snapshot *s) {
    if (!TryAcquireSRWLockExclusive(&lock)) return 0;
    memcpy(&snapshot, s, sizeof(Header) + s->head.count * sizeof(Reference));
    dirty = 1;
    ReleaseSRWLockExclusive(&lock);
    return 1;
}
