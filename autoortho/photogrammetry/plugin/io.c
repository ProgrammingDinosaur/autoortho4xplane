/* The helper thread never calls XPLM. */
#include "host.h"
#include "wire.h"

static HostLock lock = HOST_LOCK_INIT;
static HostWorker worker;
static int running;
static HostDirectory directory;
static Endpoint endpoint;
static Catalog catalogs[3], *pending, *active;
static Snapshot snapshot, writing;
static _Atomic uint64_t wanted;
static int dirty;
static atomic_int pack_phase;

void io_pack_phase(int phase) {
    atomic_store(&pack_phase, phase);
    host_wake(&worker);
}

/* Only this helper owns the event or lock. A missing signal never
   authorizes changing the overlay, even before the first load. */
static void pack_signal(HostSignal *signal, int phase) {
    if (!endpoint.port || phase == PACK_OFF) {
        host_clear(signal);
        return;
    }
    char token[33];
    for (int i=0; i<16; ++i) snprintf(token+2*i, 3, "%02x", endpoint.token[i]);
    host_signal(signal, directory, token, phase == PACK_STARTING);
}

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

static int save_state(Snapshot *s) {
    if (s->head.count > MAX_REFERENCES) return 0;
    size_t bytes = s->head.count * sizeof(Reference);
    s->head.crc = checksum(s->rows, bytes);
    return host_replace(directory, s, sizeof(Header)+bytes);
}

static unsigned hash_key(uint64_t key) {
    return mix_key(key) >> 19;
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

/* As in geo.above(), at most six ancestors of a validated key. */
const Row *covering_row(const Catalog *table, uint64_t key) {
    uint32_t tag = (uint32_t)(key >> 32), cell = (uint32_t)key;
    for (int level=FINE_LEVEL; level>TOP_LEVEL && tag!=16-TOP_LEVEL; --level) {
        if (tag >= 256) {
            tag = (tag >> 8) == 1 ? 0 : ((tag >> 8)-1)*256 + ((tag & 255) >> 2);
        } else {
            ++tag;
            cell = (cell >> 1) & 0x7fff7fff;
        }
        const Row *r = lookup(table, ((uint64_t)tag << 32) | cell);
        if (r) return r;
    }
    return NULL;
}

static void index_row(Catalog *c, unsigned i) {
    unsigned slot = hash_key(c->rows[i].key);
    while (c->by_key[slot]) slot = (slot+1) & 8191;
    c->by_key[slot] = i + 1;
}

static int load_catalog(Catalog *c, const Endpoint *ep, uint64_t seq) {
    Header *h = &c->head;
    size_t bytes = host_read(directory, "catalog.bin", c, sizeof(Header)+sizeof(c->rows));
    if (bytes < sizeof(Header) || memcmp(h->magic, "APC" AOP_VERSION, 4) ||
        memcmp(ep->token, h->token, 16) || h->seq != seq || h->count > MAX_ROWS ||
        !h->epoch || h->mode > CLEAR || ((h->mode == SHOW) != (h->count != 0)) ||
        bytes != sizeof(Header)+sizeof(Row)*h->count ||
        checksum(c->rows, bytes-sizeof(Header)) != h->crc) return 0;
    memset(c->by_key, 0, sizeof(c->by_key));
    static const unsigned char empty[16];
    for (unsigned i = 0; i < h->count; ++i) {
        const Row *r = &c->rows[i];
        unsigned tag = (unsigned)(r->key >> 32), depth = tag >> 8;
        if ((depth ? depth > FINE_LEVEL-16 || (tag & 255) >= 1u << 2*depth : tag > 16-TOP_LEVEL) || !memcmp(r->asset, empty, 16) ||
            !(fabs(r->lat) <= 90 && fabs(r->lon) <= 180 &&
              r->altitude > -2000 && r->altitude < 100000 &&
              r->low > -20000 && r->low <= r->high && r->high < 20000) ||
            r->level < (depth ? 17+depth : 16-tag) || r->level > FINE_LEVEL+2 || !r->texture || r->texture > (14u<<20) ||
            !r->geometry || r->geometry > (48u<<20) || !r->triangles || r->triangles > 400000 ||
            lookup(c, r->key)) return 0;
        index_row(c, i);
        c->places[i] = place_of(r->key);
    }
    return 1;
}

static int worker_alive(const Endpoint *ep) {
    if (!ep->pid || !ep->port || memcmp(ep->magic, "APE" AOP_VERSION, 4)) return 0;
    return host_alive(ep->pid);
}

static HOST_ENTRY run(void *unused) {
    (void)unused;
    uint64_t next_check = 0, loaded = 0;
    HostSignal signal_pack = HOST_SIGNAL_INIT;
    int previous_phase = PACK_OFF;
    for (;;) {
        if (host_ms() >= next_check) {
            Endpoint ep = {0};
            next_check = host_ms() + 1000;
            if (host_read(directory, "endpoint.bin", &ep, sizeof(ep)) != sizeof(ep) || !worker_alive(&ep))
                memset(&ep, 0, sizeof(ep));
            if (memcmp(&ep, &endpoint, sizeof(ep))) {
                host_clear(&signal_pack);
                previous_phase = PACK_OFF;
                host_lock(&lock);
                endpoint = ep;
                pending = NULL;
                loaded = 0;
                atomic_store(&wanted, 0);
                host_unlock(&lock);
            }
        }
        int phase = atomic_load(&pack_phase);
        if (phase != previous_phase) {
            pack_signal(&signal_pack, phase);
            previous_phase = phase;
        }
        uint64_t seq = atomic_load(&wanted);
        if (seq && seq != loaded) {
            Catalog *free_slot = catalogs;
            host_lock(&lock);
            while (free_slot == pending || free_slot == active) free_slot++;
            host_unlock(&lock);
            if (load_catalog(free_slot, &endpoint, seq)) {
                host_lock(&lock);
                pending = free_slot;
                loaded = seq;
                host_unlock(&lock);
            }
        }
        int publish = 0;
        host_lock(&lock);
        if (dirty) {
            if (snapshot.head.count <= MAX_REFERENCES) {
                memcpy(&writing, &snapshot, sizeof(Header) + snapshot.head.count * sizeof(Reference));
                publish = 1;
            }
            dirty = 0;
        }
        host_unlock(&lock);
        if (publish && !save_state(&writing)) {
            host_lock(&lock);
            dirty = 1;
            host_unlock(&lock);
        }
        /* Catalog changes and snapshots wake the helper immediately. Only
           poll quickly on transient errors. Stop always wins a tie. */
        if (!host_wait(&worker, seq != loaded || publish ? 65 : 250)) break;
    }
    host_clear(&signal_pack);
    return 0;
}

int io_start(const char *root) {
    /* A host can restart a plugin in a still-loaded module. No old
       catalog, pending snapshot or endpoint belongs to the new root. */
    active = pending = NULL;
    dirty = 0;
    atomic_store(&wanted, 0);
    atomic_store(&pack_phase, PACK_OFF);
    memset(&endpoint, 0, sizeof(endpoint));
    running = host_directory(directory, root) && host_start(&worker, run);
    return running;
}

void io_stop(void) {
    if (running) host_stop(&worker); /* no executing code after unload */
    running = 0;
}

int io_endpoint(Endpoint *ep) {
    if (!host_try_read(&lock)) return 0;
    *ep = endpoint;
    host_end_read(&lock);
    return 1;
}

void io_request(uint64_t seq) {
    if (atomic_exchange(&wanted, seq) != seq) host_wake(&worker);
}

Catalog *io_take(Catalog *old) {
    if (!host_try_lock(&lock)) return old;
    if (pending) {
        active = old = pending;
        pending = NULL;
    }
    host_unlock(&lock);
    return old;
}

int io_publish(const Snapshot *s) {
    if (s->head.count > MAX_REFERENCES || !host_try_lock(&lock)) return 0;
    memcpy(&snapshot, s, sizeof(Header) + s->head.count * sizeof(Reference));
    dirty = 1;
    host_unlock(&lock);
    host_wake(&worker);
    return 1;
}
