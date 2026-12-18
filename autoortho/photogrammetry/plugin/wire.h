/* AOP1, paired with protocol.py. All files live under Output/AutoOrthoPhoto. */
#pragma once
#include <stdint.h>
#include <string.h>
#include <math.h>
#include <winsock2.h>
#include <windows.h>

#define MAX_ROWS 4096
#define MAX_ACTIVE 2000
#define GRID 15
#define SAMPLES (GRID * GRID)
#define HOLD 0
#define SHOW 1
#define CLEAR 2
#define ACTIVE 1
#define PENDING 2
#define LOAD_FAILED 3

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
} View;
typedef struct {
    char magic[4];
    unsigned char token[16];
    uint64_t echo;
    uint32_t epoch;
    uint64_t catalog;
    uint32_t far_m, bytes, ceiling_mb, allowed;
} Grant;
typedef struct {
    char magic[4];
    unsigned char token[16];
    uint64_t id;
    uint32_t epoch;
    double lat, lon, dlat, dlon;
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

_Static_assert(sizeof(Header) == 44 && sizeof(Row) == 60 && sizeof(View) == 220, "check packing");
_Static_assert(sizeof(Grant) == 56 && sizeof(Query) == 64 && sizeof(Heights) == 1157, "check datagrams");

typedef struct {
    Header head;
    Row rows[MAX_ROWS];
    int by_key[8192];
} Catalog;
typedef struct {
    Header head;
    Reference rows[MAX_ROWS + 8];
} Snapshot;

/* File operations and parsing live on one helper thread. The simulator side
   only attempts a lock and never waits for it. */
int io_start(const char *root);
void io_stop(void);
int io_endpoint(Endpoint *endpoint);
void io_request(uint64_t seq);
Catalog *io_take(Catalog *old);
int io_publish(const Snapshot *state);
const Row *lookup(const Catalog *table, uint64_t key);
