/* AOP2, paired with protocol.py. All files live under Output/AutoOrthoPhoto. */
#pragma once
#include <stdint.h>
#include <string.h>
#include <math.h>
#include <stddef.h>

#define AOP_VERSION "2"
#define MAX_ROWS 4096
#define MAX_LOADS 8
#define MAX_REFERENCES (MAX_ROWS + MAX_LOADS)
#define MAX_ACTIVE 3500
#define GRID 15
#define SAMPLES (GRID * GRID)
#define MAX_GRIDS 12
#define MAX_REPLACEMENTS 48
enum { NO_VISIT, SETTLING, PARKED, DEPARTED, REFRESHED };
#define HOLD 0
#define SHOW 1
#define CLEAR 2
#define ACTIVE 1
#define PENDING 2
#define LOAD_FAILED 3
#define WAITING 4
#define WARMING 5
#define TOP_LEVEL 14 /* 4 x 4 ordinary cells of level 16 in one model */
#define FINE_LEVEL 20 /* 1/16 of an ordinary cell along each side */

#pragma pack(push, 1)
typedef struct {
    char magic[4];
    unsigned char token[16];
    uint16_t port;
    uint32_t pid;
} Endpoint;
typedef struct {
    char magic[4];
    unsigned char token[16];
    uint64_t seq;
    uint32_t epoch, mode, count, crc;
} Header;
typedef struct {
    uint64_t key;
    unsigned char asset[16];
    double lat, lon;
    float altitude;
    uint32_t level, texture, geometry, triangles;
    float low, high; /* metres over the origin, both 0 when unknown */
} Row;
typedef struct {
    uint64_t key;
    unsigned char asset[16];
    uint32_t status;
} Reference;
typedef struct {
    char magic[4];
    unsigned char token[16];
    uint64_t seq;
    uint32_t epoch, flags;
    double lat, lon, altitude, sim_time;
    float agl, heading, pitch, roll, fov, frame_ms;
    double aircraft_lat, aircraft_lon;
    float aircraft_agl, speed, track, aircraft_alt;
    uint32_t width, height, active, pending, failures, used_mb, over_50, over_100;
    uint64_t applied, snapshot;
    uint64_t elapsed_us;
    uint32_t frames, covered, frame_p95_ms, frame_p99_ms, frame_max_ms;
    uint32_t loop_p95_us, loop_p99_us, placements, last_load_ms, pending_ms;
    uint32_t airport, parking;
} View;
typedef struct {
    uint64_t key;
    unsigned char asset[16];
} Replacement;
typedef struct {
    char magic[4];
    unsigned char token[16];
    uint64_t echo;
    uint32_t epoch, airport, count;
    double lat, lon;
    Replacement models[MAX_REPLACEMENTS]; /* only count rows are sent */
} Refresh;
typedef struct {
    char magic[4];
    unsigned char token[16];
    uint64_t echo;
    uint32_t epoch;
    uint64_t catalog;
    uint32_t far_m, bytes, ceiling_mb, allowed;
} Grant;
typedef struct {
    uint64_t id;
    double lat, lon, dlat, dlon;
} Area;
/* Every grid the worker still wants, most useful first. It replaces the
   previous list, so a lost or repeated datagram does no harm. */
typedef struct {
    char magic[4];
    unsigned char token[16];
    uint32_t epoch, count;
    Area areas[MAX_GRIDS];
} Query;
typedef struct {
    char magic[4];
    unsigned char token[16];
    uint64_t id;
    uint32_t epoch;
    uint8_t flags[SAMPLES]; /* 0 miss, 1 dry, 2 water */
    float heights[SAMPLES];
} Heights;
#pragma pack(pop)

/* Ground of one model: row and column at its own level. */
typedef struct {
    uint32_t row, col, level;
} Place;

/* Bits 32 and up of a key are zero for an ordinary cell and count the merged
   levels of a larger one. For a split cell they hold its depth times 256 plus
   two bits per depth, 1 for east and 2 for north, coarsest first. */
static inline Place place_of(uint64_t key) {
    uint32_t tag = (uint32_t)(key >> 32), at = (uint32_t)key;
    Place p = {at >> 16, at & 65535, 16-tag};
    if (tag >= 256) {
        uint32_t depth = tag >> 8;
        for (uint32_t i=depth; i--;) {
            uint32_t digit = tag >> 2*i & 3;
            p.row = p.row << 1 | digit >> 1;
            p.col = p.col << 1 | (digit & 1);
        }
        p.level = 16+depth;
    }
    return p;
}

static inline int overlaps(const Place *a, const Place *b) {
    if (a->level > b->level) {
        const Place *c = a;
        a = b;
        b = c;
    }
    uint32_t down = b->level - a->level;
    return b->row >> down == a->row && b->col >> down == a->col;
}

/* Quarters of one cell only differ in the upper half. */
static inline uint32_t mix_key(uint64_t key) {
    return ((uint32_t)key ^ (uint32_t)(key >> 32)*0x9e3779b1u) * 2654435761u;
}

typedef struct {
    Header head;
    Row rows[MAX_ROWS];
    int by_key[8192];
    Place places[MAX_ROWS];
} Catalog;
typedef struct {
    Header head;
    Reference rows[MAX_REFERENCES];
} Snapshot;

/* Match protocol.py, including unaligned fields and the file prefixes of
   the two in-memory tables. A reorder can preserve the total size. */
#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ != __ORDER_LITTLE_ENDIAN__
#error AOP2 requires little-endian storage
#endif
#define AT(type, member, offset) (offsetof(type, member) == (offset))
_Static_assert(sizeof(Endpoint) == 26 && AT(Endpoint, magic, 0) && AT(Endpoint, token, 4) &&
               AT(Endpoint, port, 20) && AT(Endpoint, pid, 22),
               "Endpoint layout");
_Static_assert(sizeof(Header) == 44 && AT(Header, magic, 0) && AT(Header, token, 4) && AT(Header, seq, 20) &&
               AT(Header, epoch, 28) && AT(Header, mode, 32) && AT(Header, count, 36) && AT(Header, crc, 40),
               "Header layout");
_Static_assert(sizeof(Row) == 68 && AT(Row, key, 0) && AT(Row, asset, 8) && AT(Row, lat, 24) && AT(Row, lon, 32) &&
               AT(Row, altitude, 40) && AT(Row, level, 44) && AT(Row, texture, 48) && AT(Row, geometry, 52) &&
               AT(Row, triangles, 56) && AT(Row, low, 60) && AT(Row, high, 64),
               "Row layout");
_Static_assert(sizeof(Reference) == 28 && AT(Reference, key, 0) && AT(Reference, asset, 8) &&
               AT(Reference, status, 24),
               "Reference layout");
_Static_assert(sizeof(View) == 228 && AT(View, magic, 0) && AT(View, token, 4) && AT(View, seq, 20) &&
               AT(View, epoch, 28) && AT(View, flags, 32) && AT(View, lat, 36) && AT(View, lon, 44) &&
               AT(View, altitude, 52) && AT(View, sim_time, 60) && AT(View, agl, 68) && AT(View, heading, 72) &&
               AT(View, pitch, 76) && AT(View, roll, 80) && AT(View, fov, 84) && AT(View, frame_ms, 88) &&
               AT(View, aircraft_lat, 92) && AT(View, aircraft_lon, 100) && AT(View, aircraft_agl, 108) &&
               AT(View, speed, 112) && AT(View, track, 116) && AT(View, aircraft_alt, 120) &&
               AT(View, width, 124) && AT(View, height, 128) && AT(View, active, 132) && AT(View, pending, 136) &&
               AT(View, failures, 140) && AT(View, used_mb, 144) && AT(View, over_50, 148) &&
               AT(View, over_100, 152) && AT(View, applied, 156) && AT(View, snapshot, 164) &&
               AT(View, elapsed_us, 172) && AT(View, frames, 180) && AT(View, covered, 184) &&
               AT(View, frame_p95_ms, 188) && AT(View, frame_p99_ms, 192) && AT(View, frame_max_ms, 196) &&
               AT(View, loop_p95_us, 200) && AT(View, loop_p99_us, 204) && AT(View, placements, 208) &&
               AT(View, last_load_ms, 212) && AT(View, pending_ms, 216) && AT(View, airport, 220) &&
               AT(View, parking, 224),
               "View layout");
_Static_assert(sizeof(Replacement) == 24 && AT(Replacement, key, 0) && AT(Replacement, asset, 8),
               "Replacement layout");
_Static_assert(sizeof(Refresh) == 1208 && AT(Refresh, magic, 0) && AT(Refresh, token, 4) &&
               AT(Refresh, echo, 20) && AT(Refresh, epoch, 28) && AT(Refresh, airport, 32) &&
               AT(Refresh, count, 36) && AT(Refresh, lat, 40) && AT(Refresh, lon, 48) && AT(Refresh, models, 56),
               "Refresh layout");
_Static_assert(sizeof(Grant) == 56 && AT(Grant, magic, 0) && AT(Grant, token, 4) && AT(Grant, echo, 20) &&
               AT(Grant, epoch, 28) && AT(Grant, catalog, 32) && AT(Grant, far_m, 40) && AT(Grant, bytes, 44) &&
               AT(Grant, ceiling_mb, 48) && AT(Grant, allowed, 52),
               "Grant layout");
_Static_assert(sizeof(Area) == 40 && AT(Area, id, 0) && AT(Area, lat, 8) && AT(Area, lon, 16) &&
               AT(Area, dlat, 24) && AT(Area, dlon, 32),
               "Area layout");
_Static_assert(sizeof(Query) == 508 && AT(Query, magic, 0) && AT(Query, token, 4) && AT(Query, epoch, 20) &&
               AT(Query, count, 24) && AT(Query, areas, 28),
               "Query layout");
_Static_assert(sizeof(Heights) == 1157 && AT(Heights, magic, 0) && AT(Heights, token, 4) && AT(Heights, id, 20) &&
               AT(Heights, epoch, 28) && AT(Heights, flags, 32) && AT(Heights, heights, 257),
               "Heights layout");
_Static_assert(sizeof(Place) == 12 && AT(Place, row, 0) && AT(Place, col, 4) && AT(Place, level, 8),
               "Place layout");
_Static_assert(sizeof(Catalog) == 360492 && AT(Catalog, head, 0) && AT(Catalog, rows, 44) &&
               AT(Catalog, by_key, 278572) && AT(Catalog, places, 311340),
               "Catalog layout");
_Static_assert(sizeof(Snapshot) == 114956 && AT(Snapshot, head, 0) && AT(Snapshot, rows, 44),
               "Snapshot layout");
#undef AT

/* File operations and parsing live on one helper thread. The simulator side
   only attempts a lock and never waits for it. */
int io_start(const char *root);
void io_stop(void);
/* Before the first load only. The helper advertises this window to the worker. */
enum { PACK_OFF, PACK_STARTING, PACK_LOCKED };
void io_pack_phase(int phase);
int io_endpoint(Endpoint *endpoint);
void io_request(uint64_t seq);
Catalog *io_take(Catalog *old);
int io_publish(const Snapshot *state);
const Row *lookup(const Catalog *table, uint64_t key);
const Row *covering_row(const Catalog *table, uint64_t key);
