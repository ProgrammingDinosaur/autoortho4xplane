/* The production receiver with the private SDK and a deterministic clock.
   No simulator, window, disk or packets are needed for a transition. */
#include "host.h"
#include "wire.h"
static uint64_t now_ms = 10000;
static int publish(const Snapshot *s);
#define host_ms() now_ms
#define io_publish publish
#include "plugin.c"
#undef io_publish

extern void fake_init(const char *);
extern int fake_read(int);
extern void fake_finish(int);

#define CHECK(x) do { if (!(x)) { fprintf(stderr, "%d: %s at %u slots, %u waiting, %u pending\n", \
    __LINE__, #x, count, unseen, pending); exit(1); } } while (0)
#define CAPACITY (sizeof(state.rows)/sizeof(Reference))
static Catalog target;
static unsigned peak, frames, refs;
static int64_t ticks;
static unsigned times[2001];

static unsigned p99(void) {
    unsigned left = (frames*99+99)/100;
    for (unsigned i=0; i<2000; ++i) {
        if (left <= times[i]) return i;
        left -= times[i];
    }
    return 2000;
}

static int publish(const Snapshot *s) {
    CHECK(s->head.count >= refs && s->head.count <= CAPACITY);
    return 1;
}

static void begin(void) {
    catalog = &target;
    memset(target.by_key, 0, sizeof(target.by_key));
    target.head.count = 0;
    requested = applied = ++target.head.seq;
    target.head.mode = SHOW;
    allow = 0;
}

static void add(uint64_t key, unsigned version, unsigned texture) {
    unsigned i = target.head.count++;
    CHECK(i < MAX_ROWS && !lookup(catalog, key));
    Row *r = &target.rows[i];
    *r = (Row){.key=key, .lat=19.43, .lon=-99.08, .altitude=15, .level=key>>32 ? 19 : 16,
               .texture=texture, .geometry=320000, .triangles=5000};
    memcpy(r->asset, &key, sizeof(key));
    memcpy(r->asset+8, &version, sizeof(version));
    unsigned h = mix_key(key)>>19;
    while (target.by_key[h]) h = (h+1)&8191;
    target.by_key[h] = i+1;
    target.places[i] = place_of(key);
}

static void frame(unsigned grant, int success, unsigned ms) {
    while (fake_read(6)) fake_finish(success);
    now_ms += ms;
    last_reply = now_ms;
    if (grant) { allow = MAX_LOADS; max_bytes = grant; expiry = now_ms+850; }
    int64_t start = host_counter();
    for (int i=0, n=0; i<MAX_LOADS && n<SETTLED; i++) {
        if (loads[i].busy && loads[i].ready) { settle(loads+i); n++; }
    }
    update_instances(1, now_ms);
    admit(now_ms);
    refs = count+warming+pending;
    unsigned notices = 0;
    for (unsigned i=0; i<fault_count; i++) notices += faults[i].attempts != 0;
    refs += notices < MAX_FAULTS ? notices : MAX_FAULTS;  /* The others may be left out. */
    if (refs > peak) peak = refs;
    CHECK(refs <= CAPACITY);  /* On the old build stop before the offending write. */
    if (changed) report();
    int64_t dt = host_counter()-start;
    ticks += dt;
    int64_t us = (dt*1000000+host_frequency()-1)/host_frequency();
    ++times[us < 2000 ? us : 2000];
    CHECK(count-unseen <= MAX_ACTIVE && pending <= MAX_LOADS && allow >= 0);
    CHECK(!fake_read(5));
    frames++;
}

static int complete(void) {
    if (pending || warming || unseen || count != target.head.count) return 0;
    for (unsigned i=0; i<count; ++i)
        if (!same(&slots[i].row, lookup(catalog, slots[i].row.key))) return 0;
    return 1;
}

static uint64_t child(uint64_t parent, unsigned digit) {
    return ((uint64_t)(256+digit)<<32) | parent;
}

/* Three quarters fit the early texture grant. The fourth must wait while
   300 other parents can each free four places with a single load. */
static void pressure(int partial, unsigned failed) {
    begin();
    for (unsigned i=0; i<failed; ++i) add(4000+i, 1, 174904);
    for (unsigned i=0; i<failed+8; ++i) frame(i%8 ? 0 : MAX_GRANT, 0, 16);
    for (unsigned turn=0; turn<2; ++turn) {
        begin();
        if (!turn)
            for (unsigned k=1; k<=300; ++k) add(k, 1, 174904);
        for (unsigned d=0; d<4; ++d)
            for (unsigned k=1; k<=300; ++k)
                add(child(k+(turn ? 0 : 300), d), 1, partial && turn && d==3 ? 2796344 : 174904);
        if (turn)
            for (unsigned k=301; k<=600; ++k) add(k, 1, 174904);
        for (unsigned k=601; k<=2540; ++k) add(k, 1, 174904);
        for (unsigned i=0; i<5000 && !complete(); ++i) {
            unsigned grant = partial && i<1800 ? 8*174904 : MAX_GRANT;
            frame(i%8 ? 0 : grant, 1, 16);
        }
        CHECK(complete());
    }
    CHECK(fake_read(0) == (int)(failed+3440+1500));
}

static unsigned random_value(void) {
    static uint32_t seed = 8192;
    seed = seed*1664525u+1013904223u;
    return seed >> 8;
}

static void transitions(void) {
    for (unsigned t=0; t<10000; ++t) {
        /* The test SDK records hidden poses by monotonically increasing ID. */
        if (fake_read(0) > 64000) {
            while (count) drop(count-1);
            fake_init("");
        }
        begin();
        for (unsigned k=1; k<=12; k++) {
            unsigned kind = random_value()%6;
            if (!kind) continue;
            if (kind <= 2) add(k, random_value()%3, 174904);
            else for (unsigned j=0; j<4; ++j)
                add(child(k,j), random_value()%3, 174904);
        }
        for (int i=0; i<100 && !complete(); ++i)
            frame((1+random_value()%8)*174904, 1, 128);
        CHECK(complete());
    }
}

static void successors(void) {
    begin();
    for (unsigned i=0; i<MAX_FAULTS; ++i) add(4000+i, 1, 174904);
    for (int i=0; i<70; ++i) frame(MAX_GRANT, 0, 1);
    CHECK(failures == MAX_FAULTS);
    for (unsigned version=1; version<=2; ++version) {
        begin();
        for (unsigned k=1; k<=MAX_ACTIVE; ++k) add(k, version, 174904);
        for (int i=0; i<8000 && !complete(); ++i) frame(MAX_GRANT, 1, 1);
        CHECK(complete());
    }
    CHECK(fake_read(0) == MAX_FAULTS + 2*MAX_ACTIVE);
}

static void refusals(void) {
    begin();
    for (unsigned k=1; k<=136; k++) add(k, 1, 174904);
    for (int i=0; i<80; ++i) frame(MAX_GRANT, 0, 16);
    CHECK(failures == 136 && !pending);
    add(137, 1, 174904);
    frame(MAX_GRANT, 1, 16);
    frame(MAX_GRANT, 1, 16);
    CHECK(count == 1 && slots[0].row.key == 137);
    for (int i=0; i<12000; i++) frame(i%8 ? 0 : MAX_GRANT, 0, 16);
    CHECK(failures == 4*136 && fake_read(0) == 4*136+1 && !pending);
    CHECK(state.head.count == 137);
    target.rows[0].asset[15]++;
    frame(MAX_GRANT, 1, 16);
    frame(MAX_GRANT, 1, 16);
    CHECK(count == 2 && !pending && state.head.count == 137);
    new_epoch();
    begin();
    add(2, 1, 174904);
    frame(MAX_GRANT, 1, 16);
    frame(MAX_GRANT, 1, 16);
    CHECK(complete());
}

/* Cities passed long ago must not fill the history of failed files. */
static void churn(void) {
    for (unsigned round=0; round<6; ++round) {
        begin();
        for (unsigned k=1; k<=2000; ++k) add(10000*round+k, 1, 174904);
        for (int i=0; i<700; ++i) frame(MAX_GRANT, 0, 1);
        CHECK(failures == 2000*(round+1) && fault_count <= FAULT_LIMIT);
        for (unsigned i=0; i<fault_count; ++i)
            CHECK(fault_for(&faults[i].row) == faults+i);
    }
    for (unsigned i=0; i<target.head.count; ++i) CHECK(fault_for(target.rows+i));
    /* Back in a city from before: its refusals come first in the report. */
    CHECK(fault_count > CAPACITY);
    uint64_t oldest = faults[0].row.key;
    begin();
    for (unsigned k=0; k<8; ++k) add(oldest+k, 1, 174904);
    changed = 1;
    frame(0, 0, 1);
    CHECK(state.head.count == CAPACITY);
    for (unsigned k=0; k<8; ++k)
        CHECK(state.rows[7-k].key == oldest+k && state.rows[7-k].status == LOAD_FAILED);
}

static uint64_t grandchild(uint64_t parent, unsigned digit, unsigned part) {
    return ((uint64_t)(512+4*digit+part)<<32) | parent;
}

/* A list with areas and some of their own parts, sent again and again. */
static void mixed(void) {
    for (unsigned refused=0; refused<2; ++refused) {
        while (count) drop(count-1);
        begin();
        add(1, 1, 174904);
        for (int i=0; i<100 && !complete(); ++i) frame(MAX_GRANT, 1, 16);
        CHECK(complete());
        uint64_t since = now_ms;
        for (unsigned turn=0; turn<24; ++turn) {
            begin();
            for (unsigned d=0; d<4; ++d) add(child(1,d), 1, 174904);
            /* The second time these never fit the grant. */
            add(grandchild(1,0,0), 1, refused ? 2796344 : 174904);
            add(grandchild(1,1,0), 1, refused ? 2796344 : 174904);
            for (unsigned i=0; i<32; ++i) {
                frame(i%4 ? 0 : refused ? 4*174904 : MAX_GRANT, 1, 16);
                if (find_slot(1, NULL) >= 0) CHECK(count-unseen == 1 && now_ms-since < 1000);
                else CHECK(count-unseen == 4);
            }
        }
        for (unsigned d=0; d<4; ++d) CHECK(slots[find_slot(child(1,d), NULL)].instance);
        CHECK(count == (refused ? 4u : 6u) && !pending);
    }
    /* A part on display that is still listed waits for a better list, but not for ever. */
    begin();
    for (unsigned d=0; d<4; ++d) add(child(1,d), 1, 174904);
    for (int i=0; i<200 && !complete(); ++i) frame(MAX_GRANT, 1, 16);
    CHECK(complete());
    int loads_before = fake_read(0);
    for (unsigned turn=0; turn<12; ++turn) {
        begin();
        add(1, 1, 174904);
        add(child(1,3), 1, 174904);
        for (unsigned i=0; i<32; ++i) frame(i%4 ? 0 : MAX_GRANT, 1, 16);
        CHECK(count-unseen == (turn < 3 ? 4u : 1u) || turn == 3 || turn == 4);
    }
    CHECK(slots[find_slot(1, NULL)].instance && count == 2 && unseen == 1);
    CHECK(fake_read(0) == loads_before+2);  /* The whole, and its part once more. */
}

static void bounds(void) {
    /* Force an impossible internal count independently of admission. No SDK
       calls. Failed keys may be omitted, an owner may never be omitted. */
    count = MAX_ROWS;
    refs = CAPACITY;
    for (unsigned i=0; i<CAPACITY-MAX_ROWS; ++i)
        slots[i].instance = slots[i].next = (XPLMInstanceRef)&slots[i];
    faults[0].attempts = 1;
    fault_count = 1;
    report();
    CHECK(revision == 1 && state.head.count == CAPACITY);
    CHECK(state.rows[CAPACITY-1].status == WAITING);
    slots[count-1].instance = slots[count-1].next = (XPLMInstanceRef)&slots[count-1];
    changed = 1;
    report();
    CHECK(changed && revision == 1 && state.head.count == CAPACITY);
    state.head.count = UINT32_MAX;
    CHECK(!io_publish(&state));
}

int main(int argc, char **argv) {
    CHECK(argc == 2);
    fake_init("");
    enabled = valid_camera = 1;
    far_m = 21000;
    ceiling_mb = 8192;
    cam_lat = 19.43;
    cam_lon = -99.08;
    if (!strcmp(argv[1], "bounds")) {
        bounds();
        printf("%zu\n", CAPACITY);
        return 0;
    }
    if (!strcmp(argv[1], "refusals")) refusals();
    else if (!strcmp(argv[1], "churn")) churn();
    else if (!strcmp(argv[1], "mixed")) mixed();
    else if (!strcmp(argv[1], "warm")) successors();
    else if (!strcmp(argv[1], "random")) transitions();
    else pressure(strcmp(argv[1], "all") != 0, !strcmp(argv[1], "full") ? 0 : 12);
    printf("%s peak=%u frames=%u mean_us=%.2f p99_us=%u\n", argv[1], peak, frames,
           (double)ticks*1e6/host_frequency()/frames, p99());
    return 0;
}
