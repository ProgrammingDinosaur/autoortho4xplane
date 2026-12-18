/* Windows X-Plane 12 scenery host. All SDK calls run in simulator callbacks. */
#include "wire.h"
#include <stdio.h>
#include <stdlib.h>
#include "XPLMPlugin.h"
#include "XPLMUtilities.h"
#include "XPLMProcessing.h"
#include "XPLMDataAccess.h"
#include "XPLMInstance.h"
#include "XPLMCamera.h"
#include "XPLMGraphics.h"
#include "XPLMDisplay.h"
#include "XPLMScenery.h"

#define MAX_LOADS 4
#define MAX_FAULTS 128
#define SLOT_COUNT 4096

typedef struct {
    Row row;
    XPLMInstanceRef instance;
} Slot;

typedef struct {
    Row row;
    uint32_t epoch;
    unsigned char token[16];
    int busy, ready;
    XPLMObjectRef obj;
} Load;

typedef struct {
    Row row;
    int attempts;
    ULONGLONG until;
} Fault;

static Slot slots[SLOT_COUNT];
static int slot_map[SLOT_COUNT]; /* dense slot index+1, zero unused */
static Load loads[MAX_LOADS];
static Fault faults[MAX_FAULTS];
static Catalog *catalog;
static Endpoint endpoint;
static uint32_t epoch = 1, count, pending, failures, active_google;
static uint64_t bytes, applied, requested, sequence, revision, last_echo;
static int enabled, ready, changed, valid_camera, paused, allow, relocate;
static ULONGLONG sent, next_view, expiry, last_reply, cooldown, next_endpoint;
static uint32_t max_bytes, ceiling_mb, far_m = 12000;
static unsigned cursor;
static double cam_lat, cam_lon, cam_alt, previous_lat, previous_lon;
static float frame_ms;
static uint32_t slow_frames, very_slow;
/* Fixed histograms, independent of the camera sample interval. Never write
   logs, allocate samples or sort frame times on the simulator thread. */
static struct {
    uint64_t elapsed_us;
    ULONGLONG submitted;
    uint32_t frames, covered, frame_max_ms, placements, last_load_ms;
    uint32_t interval_ms[256], tick_us[256];
} metrics;

static uint32_t percentile(const uint32_t *bins, unsigned pct) {
    uint64_t target = ((uint64_t)metrics.frames*pct + 99)/100;
    for (unsigned i=0; i<256; ++i) {
        if (bins[i] >= target) return i;
        target -= bins[i];
    }
    return 255;
}
static SOCKET sock = INVALID_SOCKET;
static struct sockaddr_in peer;
static Snapshot state;
static XPLMProbeRef probe;
static Query query;
static Heights response;
static int probing, probe_index;
static LARGE_INTEGER frequency;
static XPLMCameraPosition_t camera;
static void (*auto_shift)(XPLMInstanceRef);
static XPLMDataRef lat_ref, lon_ref, elevation_ref, agl_ref, speed_ref, track_ref;
static XPLMDataRef pause_ref, replay_ref, seconds_ref, fov_ref;

static uint64_t weight(const Row *r) {
    uint64_t expanded = (uint64_t)r->triangles * 72;
    return r->texture + (expanded > r->geometry ? expanded : r->geometry);
}

static int same(const Row *r, const Row *other) {
    return other && !memcmp(r->asset, other->asset, 16);
}

static int find_slot(uint64_t key, int *available) {
    unsigned h = ((uint32_t)key * 2654435761u) >> 20;
    if (available) *available = -1;
    for (int i = 0; i < SLOT_COUNT; ++i, h = (h+1) & (SLOT_COUNT-1)) {
        int slot = slot_map[h];
        if (!slot) {
            if (available) *available = (int)h;
            break;
        } else if (slots[slot-1].row.key == key) {
            if (available) *available = (int)h;
            return slot - 1;
        }
    }
    return -1;
}

static void drop(unsigned i) {
    Slot *s = slots + i;
    int pos;
    find_slot(s->row.key, &pos);
    if (pos >= 0) {
        /* Close the hole so long flights cannot accumulate tombstones. */
        unsigned hole = (unsigned)pos;
        for (unsigned j=(hole+1)%SLOT_COUNT; slot_map[j]; j=(j+1)%SLOT_COUNT) {
            unsigned home = ((uint32_t)slots[slot_map[j]-1].row.key * 2654435761u) >> 20;
            if ((hole-home)%SLOT_COUNT < (j-home)%SLOT_COUNT) {
                slot_map[hole] = slot_map[j];
                hole = j;
            }
        }
        slot_map[hole] = 0;
    }
    XPLMDestroyInstance(s->instance);
    if (!(s->row.key & 0x80000000u)) active_google--;
    bytes -= weight(&s->row);
    if (--count != i) {
        int old;
        find_slot(slots[count].row.key, &old);
        *s = slots[count];
        if (old >= 0) slot_map[old] = (int)i + 1;
    }
    changed = 1;
}

static double metres(double lat, double lon) {
    double dx = remainder(lon - cam_lon, 360.0) * cos(cam_lat * 0.0174532925199433);
    return hypot(dx, lat - cam_lat) * 111195.0;
}

static void position(XPLMInstanceRef instance, const Row *r) {
    double x, y, z;
    XPLMWorldToLocal(r->lat, r->lon, r->altitude, &x, &y, &z);
    XPLMDrawInfo_t draw = {0};
    draw.structSize = sizeof(draw);
    draw.x = (float)x; draw.y = (float)y; draw.z = (float)z;
    /* The local -Z axis can differ from true north away from the origin. */
    double nx, ny, nz;
    XPLMWorldToLocal(r->lat + .0001, r->lon, r->altitude, &nx, &ny, &nz);
    draw.heading = (float)(atan2(nx-x, z-nz)*57.29577951308232);
    XPLMInstanceSetPosition(instance, &draw, NULL);
}

static void put_ref(const Row *row, uint32_t status) {
    Reference *ref = state.rows + state.head.count++;
    ref->key = row->key;
    memcpy(ref->asset, row->asset, 16);
    ref->status = status;
}

static void report(void) {
    Header *h = &state.head;
    memcpy(h->magic, "APS1", 4);
    memcpy(h->token, endpoint.token, 16);
    h->seq = applied;
    h->mode = (uint32_t)(revision + 1);
    h->epoch = epoch;
    h->count = 0;
    for (unsigned i=0; i<count; i++) put_ref(&slots[i].row, ACTIVE);
    for (int i=0; i<MAX_LOADS; i++)
        if (loads[i].busy) put_ref(&loads[i].row, PENDING);
    for (int i=0; i<MAX_FAULTS; i++)
        if (faults[i].attempts) put_ref(&faults[i].row, LOAD_FAILED);
    if (io_publish(&state)) {
        revision++;
        changed = 0;
    }
}

static Fault *fault_for(const Row *r) {
    for (int i=0; i<MAX_FAULTS; i++)
        if (faults[i].attempts && faults[i].row.key == r->key) return &faults[i];
    return NULL;
}

static void fail(const Row *r) {
    static const unsigned delays[] = {2000, 10000, 60000};
    Fault *f = fault_for(r);
    if (!f) f = &faults[failures % MAX_FAULTS];
    if (!same(r, &f->row) || f->row.key != r->key) f->attempts = 0;
    f->row = *r;
    f->until = f->attempts < 3 ? GetTickCount64()+delays[f->attempts] : UINT64_MAX;
    f->attempts++;
    failures++;
    changed = 1;
}

static void finished(Load *l) {
    if (l->obj) XPLMUnloadObject(l->obj);
    l->obj = NULL;
    bytes -= weight(&l->row);
    pending--;
    l->busy = l->ready = 0;
    changed = 1;
}

/* These records outlive enable/disable cycles. Never reuse a context
   before its uncancellable SDK callback has returned. */
static void loaded(XPLMObjectRef obj, void *ctx) {
    Load *l = ctx;
    l->obj = obj;
    l->ready = 1;
    if (!enabled || l->epoch != epoch || memcmp(l->token, endpoint.token, 16))
        finished(l);
}

static void settle(Load *l) {
    const Row *r = &l->row;
    const Row *desired = lookup(catalog, r->key);
    if (!same(r, desired) || l->epoch != epoch || memcmp(l->token, endpoint.token, 16) ||
        !valid_camera || metres(r->lat, r->lon) > far_m * 1.5) {
        finished(l);
        return;
    }
    int pos;
    int previous = find_slot(r->key, &pos);
    if (previous < 0 && count >= MAX_ACTIVE) {
        finished(l);
        return;
    }
    const char *refs[] = {NULL};
    XPLMInstanceRef inst = l->obj ? XPLMCreateInstance(l->obj, refs) : NULL;
    if (!inst) {
        fail(r);
    } else {
        if (auto_shift) auto_shift(inst);
        position(inst, desired);
        Slot *s;
        if (previous >= 0) {
            s = slots + previous;
            /* The successor is already positioned. No empty replacement frame. */
            XPLMDestroyInstance(s->instance);
            bytes -= weight(&s->row);
        } else {
            s = slots + count++;
            slot_map[pos] = (int)count;
            if (!(r->key & 0x80000000u)) active_google++;
        }
        s->row = *desired;
        s->instance = inst;
        bytes += weight(desired);
        metrics.placements++;
        metrics.last_load_ms = (uint32_t)(GetTickCount64()-metrics.submitted);
        Fault *f = fault_for(r);
        if (f) f->attempts = 0;
    }
    finished(l);
}

static void submit(const Row *r) {
    for (int i=0; i<MAX_LOADS; i++) {
        Load *l = loads + i;
        if (l->busy) continue;
        char path[128] = "Output/AutoOrthoPhoto/tiles/pg-";
        char *hex = path + strlen(path);
        for (int n=0; n<16; n++) sprintf(hex+2*n, "%02x", r->asset[n]);
        strcpy(hex+32, "/mesh.obj");
        l->row = *r;
        l->epoch = epoch;
        memcpy(l->token, endpoint.token, 16);
        l->busy = 1;
        l->ready = 0;
        l->obj = NULL;
        pending++;
        metrics.submitted = GetTickCount64();
        bytes += weight(r);
        changed = 1;
        allow = 0;
        XPLMLoadObjectAsync(path, loaded, l);
        return;
    }
}

static void admit(ULONGLONG now) {
    if (!catalog || catalog->head.mode != SHOW || !allow || pending ||
        requested != applied || now >= expiry || now < cooldown) return;
    for (unsigned i=0; i<catalog->head.count; ++i) {
        const Row *r = catalog->rows + i;
        int old = find_slot(r->key, NULL);
        if (old >= 0 && same(r, &slots[old].row)) continue;
        if (old < 0 && count == MAX_ACTIVE) continue;
        if (weight(r)+bytes > ((uint64_t)ceiling_mb << 20) || r->texture > max_bytes) continue;
        if (metres(r->lat, r->lon) > 1.5*far_m) continue;
        Fault *f = fault_for(r);
        if (f && same(r, &f->row) && f->until > now) continue;
        submit(r);
        break;
    }
}

static void new_epoch(void) {
    if (++epoch == 0) epoch = 1;
    allow = 0;
    applied = requested = 0;
    probing = 0;
    response.id = 0;
    catalog = NULL;
    changed = 1;
    relocate = 1;
    memset(faults, 0, sizeof(faults));
}

static void refresh_catalog(void) {
    Catalog *next = io_take(catalog);
    if (next && next != catalog && next->head.epoch == epoch &&
        !memcmp(next->head.token, endpoint.token, 16) && next->head.seq > applied) {
        catalog = next;
        applied = next->head.seq;
        changed = 1;
        cursor = 0;
    } else if (next != catalog) {
        /* Once io_take advances, the helper may recycle the previous buffer. */
        catalog = NULL;
    }
}

static void update_instances(int moving, ULONGLONG now) {
    int clear = catalog && catalog->head.mode == CLEAR;
    if (!moving && !clear) return;
    int reconciled = catalog && catalog->head.mode == SHOW && now-last_reply < 5000;
    for (int steps=0; count && steps<32; ++steps) {
        if (cursor >= count) {
            cursor = 0;
            relocate = 0;
        }
        Slot *s = &slots[cursor];
        const Row *r = lookup(catalog, s->row.key);
        if (clear || (reconciled && !r) || metres(s->row.lat, s->row.lon) > 1.5*far_m) {
            drop(cursor);
            if (clear || steps < 3) continue;
            break;
        }
        if (relocate || (same(&s->row, r) && fabs(s->row.altitude - r->altitude) > .01)) {
            if (same(&s->row, r)) s->row = *r;
            position(s->instance, &s->row);
        }
        if (++cursor >= count) {
            cursor = 0;
            relocate = 0;
            break;
        }
    }
}

static XPLMDataRef origin_lat, origin_lon;
static float last_origin_lat, last_origin_lon;
static int replay;

static int bind_socket(void) {
    struct sockaddr_in local = {0};
    local.sin_family = AF_INET;
    local.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock == INVALID_SOCKET) return 0;
    u_long nonblocking = 1;
    if (bind(sock, (struct sockaddr *)&local, sizeof(local)) ||
        ioctlsocket(sock, FIONBIO, &nonblocking)) {
        closesocket(sock);
        sock = INVALID_SOCKET;
        return 0;
    }
    peer = local;
    return 1;
}

static void send_packet(const void *data, int size) {
    sendto(sock, data, size, 0, (struct sockaddr *)&peer, sizeof(peer));
}

static void receive(ULONGLONG now) {
    for (int i=0; i<8; ++i) {
        struct sockaddr_in sender;
        int size = sizeof(sender);
        union { Grant g; Query q; char raw[128]; } packet;
        int n = recvfrom(sock, packet.raw, sizeof(packet.raw), 0, (struct sockaddr *)&sender, &size);
        if (n == SOCKET_ERROR) break;
        if (sender.sin_addr.s_addr != peer.sin_addr.s_addr || sender.sin_port != peer.sin_port) continue;
        Grant *g = &packet.g;
        Query *q = &packet.q;
        if (n == sizeof(Grant) && !memcmp(g->magic, "APG1", 4) &&
            !memcmp(g->token, endpoint.token, 16) && g->epoch == epoch &&
            g->echo == sequence && g->echo > last_echo && now-sent <= 850 &&
            g->far_m >= 500 && g->far_m <= 30000 && g->allowed <= 1 &&
            g->ceiling_mb <= 8192 && g->bytes <= (4u<<20) && g->catalog >= requested) {
            last_echo = g->echo;
            last_reply = now;
            far_m = g->far_m;
            ceiling_mb = g->ceiling_mb;
            max_bytes = g->bytes;
            expiry = sent+850;
            allow = (int)g->allowed;
            requested = g->catalog;
            if (requested > applied) io_request(requested);
        } else if (n == sizeof(Query) && !memcmp(q->magic, "APQ1", 4) &&
                   !memcmp(q->token, endpoint.token, 16) && q->epoch == epoch &&
                   q->id && q->id >= response.id && valid_camera &&
                   fabs(q->lat) < 90 && fabs(q->lon) <= 180 &&
                   q->dlat > 0 && q->dlat <= .01 && q->dlon > 0 && q->dlon <= 45 &&
                   metres(q->lat, q->lon) <= 1.5*far_m + 1000) {
            if (q->id == response.id) {
                if (!probing) send_packet(&response, sizeof(response));
                continue;
            }
            query = *q;
            probe_index = 0;
            probing = 1;
            memset(&response, 0, sizeof(response));
            memcpy(response.magic, "APH1", 4);
            memcpy(response.token, endpoint.token, 16);
            response.id = query.id;
            response.epoch = epoch;
        }
    }
}

/* Return the ground height in MSL metres. Converting the hit back to world
   coordinates is essential because the local Y origin is movable. */
static int ground(double lat, double lon, float *height, int *wet) {
    if (!probe) return 0;
    XPLMProbeInfo_t info = {0};
    info.structSize = sizeof(info);
    double x, y, z, alt = 12000.0;
    for (int pass=0; pass<2; ++pass) {
        XPLMWorldToLocal(lat, lon, alt, &x, &y, &z);
        if (XPLMProbeTerrainXYZ(probe, (float)x, (float)y, (float)z, &info) != xplm_ProbeHitTerrain)
            return 0;
        XPLMLocalToWorld(info.locationX, info.locationY, info.locationZ, &x, &z, &alt);
        if (!(alt >= -1000 && alt <= 10000)) return 0;
        if (!pass) alt += 100;
    }
    *height = (float)alt;
    *wet = info.is_wet;
    return 1;
}

static void step_probe(void) {
    int i = probe_index++, wet;
    double lat = query.lat + (1 - 2.0*(i/GRID)/(GRID-1))*query.dlat;
    double lon = query.lon + (2.0*(i%GRID)/(GRID-1) - 1)*query.dlon;
    if (lon > 180) lon -= 360;
    if (lon < -180) lon += 360;
    float height;
    if (ground(lat, lon, &height, &wet)) {
        response.heights[i] = height;
        response.flags[i] = wet ? 2 : 1;
    }
    if (probe_index == SAMPLES) {
        send_packet(&response, sizeof(response));
        probing = 0;
    }
}

static void send_view(ULONGLONG now) {
    View v = {0};
    memcpy(v.magic, "APV1", 4);
    memcpy(v.token, endpoint.token, 16);
    v.seq = ++sequence;
    v.epoch = epoch;
    v.flags = valid_camera | (paused<<1) | (replay<<2);
    v.sim_time = seconds_ref ? XPLMGetDataf(seconds_ref) : now*.001;
    v.fov = fov_ref ? XPLMGetDataf(fov_ref) : 65;
    if (!(v.fov > 1 && v.fov < 179)) v.fov = 65;
    v.agl = -1;
    if (valid_camera) {
        v.lat = cam_lat;
        v.lon = cam_lon;
        v.altitude = cam_alt;
        v.heading = camera.heading;
        v.pitch = camera.pitch;
        v.roll = camera.roll;
        if (camera.zoom > .05 && camera.zoom < 64)
            v.fov = (float)fmax(1, fmin(179, 114.591559*atan(tan(v.fov*.00872664626)/camera.zoom)));
        float y;
        int wet;
        if (!paused && !replay && ground(cam_lat, cam_lon, &y, &wet))
            v.agl = (float)fmax(0, cam_alt-y);
    }
    if (ready && lat_ref && lon_ref && agl_ref && speed_ref && elevation_ref && track_ref) {
        v.aircraft_lat = XPLMGetDatad(lat_ref);
        v.aircraft_lon = XPLMGetDatad(lon_ref);
        v.aircraft_alt = (float)XPLMGetDatad(elevation_ref);
        v.aircraft_agl = XPLMGetDataf(agl_ref);
        v.speed = XPLMGetDataf(speed_ref);
        v.track = XPLMGetDataf(track_ref);
        if (fabs(v.aircraft_lat)<=90 && fabs(v.aircraft_lon)<=180 &&
            isfinite(v.aircraft_agl) && isfinite(v.speed) && isfinite(v.track) &&
            isfinite(v.aircraft_alt)) v.flags |= 8;
        else {
            v.aircraft_lat = v.aircraft_lon = 0;
            v.aircraft_alt = v.aircraft_agl = v.speed = v.track = 0;
        }
    }
    int w, h;
    XPLMGetScreenSize(&w, &h);
    v.width = w>0 ? (unsigned)w : 0;
    v.height = h>0 ? (unsigned)h : 0;
    v.frame_ms = frame_ms;
    v.over_50 = slow_frames;
    v.over_100 = very_slow;
    v.active = count;
    v.pending = pending;
    v.failures = failures;
    v.used_mb = (uint32_t)((bytes+1048575)>>20);
    v.applied = applied;
    v.snapshot = revision;
    v.frames = metrics.frames;
    v.covered = metrics.covered;
    v.elapsed_us = metrics.elapsed_us;
    v.frame_p95_ms = percentile(metrics.interval_ms, 95);
    v.frame_p99_ms = percentile(metrics.interval_ms, 99);
    v.frame_max_ms = metrics.frame_max_ms;
    v.loop_p95_us = percentile(metrics.tick_us, 95)*5;
    v.loop_p99_us = percentile(metrics.tick_us, 99)*5;
    v.placements = metrics.placements;
    v.last_load_ms = metrics.last_load_ms;
    v.pending_ms = pending && now > metrics.submitted ? (uint32_t)(now-metrics.submitted) : 0;
    send_packet(&v, sizeof(v));
    frame_ms = 0;
    sent = now;
    next_view = now + ((!valid_camera || paused || replay) ? 1000 : 250);
}

static void camera_state(void) {
    paused = pause_ref && XPLMGetDatai(pause_ref);
    replay = replay_ref && XPLMGetDatai(replay_ref);
    valid_camera = 0;
    if (!ready || paused || replay) return;
    XPLMReadCameraPosition(&camera);
    if (!(isfinite(camera.x) && isfinite(camera.y) && isfinite(camera.z) &&
          isfinite(camera.heading) && isfinite(camera.pitch) && isfinite(camera.roll))) return;
    XPLMLocalToWorld(camera.x, camera.y, camera.z, &cam_lat, &cam_lon, &cam_alt);
    if (!(fabs(cam_lat)<=90 && fabs(cam_lon)<=180 && cam_alt>-2000 && cam_alt<100000)) return;
    valid_camera = 1;
    if (previous_lat <= 90 && metres(previous_lat, previous_lon) > far_m) {
        new_epoch();
        next_view = 0;
    }
    previous_lat = cam_lat;
    previous_lon = cam_lon;
    if (!auto_shift && origin_lat && origin_lon) {
        float a = XPLMGetDataf(origin_lat), b = XPLMGetDataf(origin_lon);
        if (last_origin_lat != a || last_origin_lon != b) {
            last_origin_lat = a;
            last_origin_lon = b;
            cursor = 0;
            relocate = 1;
        }
    }
}

static float tick(float elapsed, float since_loop, int counter, void *context) {
    (void)since_loop; (void)counter; (void)context;
    LARGE_INTEGER began;
    QueryPerformanceCounter(&began);
    ULONGLONG now = GetTickCount64();
    if (now >= next_endpoint) {
        Endpoint next;
        next_endpoint = now + 1000;
        if (io_endpoint(&next) && memcmp(&endpoint, &next, sizeof(next))) {
            endpoint = next;
            peer.sin_port = htons(next.port);
            new_epoch();
            last_reply = 0;
            next_view = 0;
        }
    }
    if (!endpoint.port && !count && !pending) return .5f;
    int before = valid_camera;
    camera_state();
    int measure = before && valid_camera && endpoint.port &&
                  isfinite(elapsed) && elapsed > 0 && elapsed < 3600;
    if (measure && elapsed > .05f) {
        slow_frames++;
        if (elapsed > .10f) very_slow++;
        cooldown = now + 500;
    }
    if (measure && elapsed*1000 > frame_ms) frame_ms = elapsed*1000;
    if (before != valid_camera) next_view = 0;
    receive(now);
    refresh_catalog();
    if (probing && valid_camera && now >= cooldown && now-last_reply < 2000) {
        /* At most eight samples or 90 microseconds per frame, whichever comes first. */
        LARGE_INTEGER start, current;
        QueryPerformanceCounter(&start);
        for (int i=0; probing && i<8; ++i) {
            step_probe();
            QueryPerformanceCounter(&current);
            if ((current.QuadPart-start.QuadPart)*1000000 >= frequency.QuadPart*90) break;
        }
    }
    if (!valid_camera) allow = 0;
    for (int i=0; i<MAX_LOADS; ++i) {
        Load *l = &loads[i];
        if (l->busy && l->ready && (valid_camera || l->epoch != epoch ||
            (catalog && catalog->head.mode == CLEAR))) settle(l);
    }
    update_instances(valid_camera, now);
    if (valid_camera) admit(now);
    if (changed && endpoint.port) report();
    if (endpoint.port && now >= next_view) send_view(now);
    if (measure) {
        LARGE_INTEGER end;
        QueryPerformanceCounter(&end);
        uint64_t delta = (uint64_t)(end.QuadPart-began.QuadPart);
        uint64_t bin = (delta*200000 + frequency.QuadPart-1)/frequency.QuadPart;
        uint32_t ms = (uint32_t)ceil(elapsed*1000.);
        metrics.frames++;
        metrics.covered += count > 0;
        metrics.elapsed_us += (uint64_t)(elapsed*1000000.+.5);
        if (ms > metrics.frame_max_ms) metrics.frame_max_ms = ms;
        metrics.interval_ms[ms < 255 ? ms : 255]++;
        metrics.tick_us[bin < 255 ? bin : 255]++;
    }
    return -1;
}

static int credit(XPLMDrawingPhase phase, int before, void *unused) {
    (void)phase; (void)before; (void)unused;
    if (active_google) {
        float rgb[3] = {1,1,1};
        XPLMDrawTranslucentDarkBox(6, 30, 194, 5);
        XPLMDrawString(rgb, 12, 12, "3D imagery: Google Earth", NULL, xplmFont_Basic);
    }
    return 1;
}

static int drawing;
/* Keep a complete signature in the PE file for the local installer. */
static const char identity[] __attribute__((used)) = "org.autoortho4xplane.photogrammetry";
PLUGIN_API int XPluginStart(char *name, char *signature, char *description) {
    strcpy(name, "AutoOrtho Photogrammetry");
    strcpy(signature, identity);
    strcpy(description, "Camera-driven scenery for AutoOrtho4XPlane (protocol 1).");
    int sim_version, sdk_version;
    XPLMHostApplicationID host;
    XPLMGetVersions(&sim_version, &sdk_version, &host);
    if (host != xplm_Host_XPlane || sim_version < 12000 || sdk_version < 400) return 0;
    memset(&endpoint, 0, sizeof(endpoint));
    memset(loads, 0, sizeof(loads));
    memset(slot_map, 0, sizeof(slot_map));
    count = active_google = failures = pending = 0;
    revision = bytes = sequence = last_echo = 0;
    slow_frames = very_slow = 0;
    memset(&metrics, 0, sizeof(metrics));
    frame_ms = 0;
    ready = valid_camera = paused = replay = 0;
    cooldown = last_reply = 0;
    XPLMEnableFeature("XPLM_USE_NATIVE_PATHS", 1);
    char root[4096];
    XPLMGetSystemPath(root);
    QueryPerformanceFrequency(&frequency);
    WSADATA info;
    if (WSAStartup(MAKEWORD(2,2), &info)) return 0;
    if (!bind_socket() || !io_start(root)) {
        if (sock != INVALID_SOCKET) closesocket(sock);
        WSACleanup();
        return 0;
    }
    epoch = (uint32_t)GetTickCount64() | 1;
    return 1;
}

PLUGIN_API int XPluginEnable(void) {
    if (enabled) return 1;
    void *fn = XPLMFindSymbol("XPLMInstanceSetAutoShift");
    memcpy(&auto_shift, &fn, sizeof(auto_shift));
    lat_ref = XPLMFindDataRef("sim/flightmodel/position/latitude");
    lon_ref = XPLMFindDataRef("sim/flightmodel/position/longitude");
    elevation_ref = XPLMFindDataRef("sim/flightmodel/position/elevation");
    agl_ref = XPLMFindDataRef("sim/flightmodel/position/y_agl");
    speed_ref = XPLMFindDataRef("sim/flightmodel/position/groundspeed");
    track_ref = XPLMFindDataRef("sim/flightmodel/position/hpath");
    pause_ref = XPLMFindDataRef("sim/time/paused");
    replay_ref = XPLMFindDataRef("sim/time/is_in_replay");
    seconds_ref = XPLMFindDataRef("sim/time/total_running_time_sec");
    fov_ref = XPLMFindDataRef("sim/graphics/view/field_of_view_deg");
    origin_lat = XPLMFindDataRef("sim/flightmodel/position/lat_ref");
    origin_lon = XPLMFindDataRef("sim/flightmodel/position/lon_ref");
    probe = XPLMCreateProbe(xplm_ProbeY);
    if (!probe) return 0;
    drawing = XPLMRegisterDrawCallback(credit, xplm_Phase_Window, 0, NULL);
    if (!drawing) {
        XPLMDestroyProbe(probe);
        probe = NULL;
        return 0;
    }
    enabled = 1;
    new_epoch();
    previous_lat = 999;
    next_view = next_endpoint = 0;
    XPLMRegisterFlightLoopCallback(tick, -1, NULL);
    return 1;
}

PLUGIN_API void XPluginDisable(void) {
    if (!enabled) return;
    enabled = 0;
    XPLMUnregisterFlightLoopCallback(tick, NULL);
    if (drawing) XPLMUnregisterDrawCallback(credit, xplm_Phase_Window, 0, NULL);
    new_epoch();
    for (int i=0; i<MAX_LOADS; ++i)
        if (loads[i].busy && loads[i].ready) finished(&loads[i]);
    while (count) drop(count-1);
    memset(slot_map, 0, sizeof(slot_map));
    if (endpoint.port) report();
    XPLMDestroyProbe(probe);
    probe = NULL;
}

PLUGIN_API void XPluginStop(void) {
    XPluginDisable();
    io_stop();
    closesocket(sock);
    WSACleanup();
}

PLUGIN_API void XPluginReceiveMessage(XPLMPluginID sender, int message, void *param) {
    if (sender != XPLM_PLUGIN_XPLANE) return;
    if (message == XPLM_MSG_SCENERY_LOADED || message == XPLM_MSG_AIRPORT_LOADED ||
        (message == XPLM_MSG_PLANE_LOADED && !param)) {
        ready = 1;
        if (enabled) {
            new_epoch();
            next_view = 0;
        }
    }
}
