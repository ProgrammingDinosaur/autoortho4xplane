/* X-Plane 12 scenery host. All SDK calls run in simulator callbacks. */
#include "host.h"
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

#include "visibility.h"

#define MAX_LOADS 8
#define MAX_GRANT (16u<<20)
/* Models that take their place on one frame. Each is an instance to create. */
#define SETTLED 3
#define MAX_FAULTS 128
#define SLOT_COUNT 8192
/* X-Plane reads the texture of a new model from its smallest levels up, so
   for a moment a sharper successor looks worse than what it replaces. It
   spends that time this many metres below the terrain. */
#define DEPTH 600.
#define WARM_MS 500

/* next is out of sight. With an instance it is the successor of the same
   area, described by coming. Without one the slot is new and row describes
   it: a coarser or finer model still covers its ground. */
typedef struct {
    Row row, coming;
    XPLMInstanceRef instance, next;
    uint64_t since;
    Place place;
    XPLMDrawInfo_t draw;
    FrontBox box;
    int hidden, bounded;
} Slot;

typedef struct {
    Row row;
    uint32_t epoch;
    unsigned char token[16];
    int busy, ready;
    uint64_t submitted;
    XPLMObjectRef obj;
} Load;

typedef struct {
    Row row;
    int attempts;
    uint64_t until;
} Fault;

static Slot slots[SLOT_COUNT];
static int slot_map[SLOT_COUNT]; /* dense slot index+1, zero unused */
static Load loads[MAX_LOADS];
static Fault faults[MAX_FAULTS];
static Catalog *catalog;
static Endpoint endpoint;
static uint32_t epoch = 1, count, unseen, warming, pending, failures, active_google;
static uint64_t bytes, applied, requested, sequence, revision, last_echo;
static int enabled, ready, changed, valid_camera, paused, replay, allow, relocate;
static XPLMDataRef scenery_loading, on_ground;
static int pack_locked, refreshing, was_parked;
static uint32_t airport, parking;
static uint64_t still_since, moving_since;
static double last_refresh_lat, last_refresh_lon;

static void freeze_pack(void) {
    if (!pack_locked) {
        pack_locked = 1;
        io_pack_phase(PACK_LOCKED);
    }
}
static uint64_t sent, next_view, expiry, last_reply, cooldown, next_endpoint;
static uint32_t max_bytes, ceiling_mb, far_m = 12000;
static unsigned cursor;
static double cam_lat, cam_lon, cam_alt, previous_lat, previous_lon;
static float frame_ms;
static uint32_t slow_frames, very_slow;
/* Fixed histograms, independent of the camera sample interval. Never write
   logs, allocate samples or sort frame times on the simulator thread. */
static struct {
    uint64_t elapsed_us;
    uint64_t submitted;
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
static HostSocket sock = HOST_INVALID;
static struct sockaddr_in peer;
static Snapshot state;
static XPLMProbeRef probe;
static Area query, wanted[MAX_GRIDS];
static unsigned wanted_count, done_next;
static Heights response, done[MAX_GRIDS]; /* finished ones repeat a lost reply */
/* Recent completed grids in the same scenery epoch. Never copy an
   interpolated value or propagate a reused sample to a third request. */
#define BORDER_HISTORY 8
static struct {
    Area q;
    Heights samples;
    uint64_t began;
} recent[BORDER_HISTORY];
static unsigned recent_count, recent_next;
static uint64_t probe_began;
static uint8_t copied[SAMPLES];
static int probing, probe_index, probe_limit, steady_frames;
static float previous_interval;
static int64_t frequency;
static XPLMCameraPosition_t camera;
static void (*auto_shift)(XPLMInstanceRef);
static XPLMDataRef lat_ref, lon_ref, elevation_ref, agl_ref, speed_ref, track_ref;
static XPLMDataRef pause_ref, replay_ref, seconds_ref, fov_ref, origin_lat, origin_lon;

/* Only the separate Photo Lab calibration build links these hooks. */
#ifdef AO_LAB_REFERENCE
#include "reference.h"
#define LAB_CALL(func) func
#else
#define LAB_CALL(func) ((void)0)
#endif

static uint64_t weight(const Row *r) {
    return (uint64_t)r->texture + r->geometry;
}

static int same(const Row *r, const Row *other) {
    return other && !memcmp(r->asset, other->asset, 16);
}

/* The same model from a newer list. Its size can be a new estimate. */
static void refresh_row(Slot *s, const Row *r) {
    bytes -= weight(&s->row);
    bytes += weight(r);
    s->row = *r;
}

static int find_slot(uint64_t key, int *available) {
    unsigned h = mix_key(key) >> 19;  /* SLOT_COUNT places */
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

/* The successor of a shown model is no longer wanted. */
static void forget(Slot *s) {
    if (!s->instance || !s->next) return;
    XPLMDestroyInstance(s->next);
    s->next = NULL;
    bytes -= weight(&s->coming);
    warming--;
    changed = 1;
}

static void drop(unsigned i) {
    Slot *s = slots + i;
    int pos;
    find_slot(s->row.key, &pos);
    if (pos >= 0) {
        /* Close the hole so long flights cannot accumulate tombstones. */
        unsigned hole = (unsigned)pos;
        for (unsigned j=(hole+1)%SLOT_COUNT; slot_map[j]; j=(j+1)%SLOT_COUNT) {
            unsigned home = mix_key(slots[slot_map[j]-1].row.key) >> 19;
            if ((hole-home)%SLOT_COUNT < (j-home)%SLOT_COUNT) {
                slot_map[hole] = slot_map[j];
                hole = j;
            }
        }
        slot_map[hole] = 0;
    }
    if (s->instance) {
        LAB_CALL(lab_event('D', &s->row, NULL));
        XPLMDestroyInstance(s->instance);
        forget(s);
    } else {
        XPLMDestroyInstance(s->next);
        unseen--;
    }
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

static XPLMDrawInfo_t position(XPLMInstanceRef instance, const Row *r, double depth) {
    double x, y, z;
    XPLMWorldToLocal(r->lat, r->lon, r->altitude-depth, &x, &y, &z);
    XPLMDrawInfo_t draw = {0};
    draw.structSize = sizeof(draw);
    draw.x = (float)x; draw.y = (float)y; draw.z = (float)z;
    /* OBJ vertices are east/up/south at the cell centre. The simulator's
       local up is only parallel to that frame at the local origin. Get the
       local vertical from an altitude change and make north tangent to it. */
    const double degrees = 57.29577951308232;
    const double direction = r->lat > 89.9999 ? -1. : 1.;
    double nx, ny, nz, ux, uy, uz;
    XPLMWorldToLocal(r->lat + direction*.0001, r->lon, r->altitude-depth, &nx, &ny, &nz);
    XPLMWorldToLocal(r->lat, r->lon, r->altitude-depth + 100., &ux, &uy, &uz);
    nx = direction*(nx-x); ny = direction*(ny-y); nz = direction*(nz-z);
    ux -= x; uy -= y; uz -= z;
    double up = sqrt(ux*ux + uy*uy + uz*uz);
    if (isfinite(up) && up > .001) {
        ux /= up; uy /= up; uz /= up;
        double radial = nx*ux + ny*uy + nz*uz;
        nx -= radial*ux; ny -= radial*uy; nz -= radial*uz;
        double horizontal = hypot(nx, nz);
        double north = hypot(horizontal, ny);
        if (isfinite(north) && horizontal > .001) {
            draw.heading = (float)(atan2(nx, -nz)*degrees);
            draw.pitch = (float)(atan2(ny, horizontal)*degrees);
            /* Right wing down is positive. East = north cross up. */
            draw.roll = (float)(atan2(nx*uz - nz*ux, north*uy)*degrees);
        }
    }
    XPLMInstanceSetPosition(instance, &draw, NULL);
    if (!depth) LAB_CALL(lab_event('P', r, &draw));
    return draw;
}

/* Remember the normal placement, including its local tangent frame.
   Replacements warming beneath a visible model have no saved pose yet. */
static void remember_view(Slot *s, XPLMDrawInfo_t draw) {
    FrontBox box;
    s->hidden=0;
    s->draw=draw;
    s->bounded=front_cell(&box,s->place.level,s->row.lat);
    if (s->bounded)
        s->box=front_place(&box,draw.x,draw.y,draw.z,draw.heading,draw.pitch,draw.roll);
}

static void place_visible(Slot *s) {
    remember_view(s,position(s->instance,&s->row,0.));
}

/* Only update positions from a flight callback, never while X-Plane is
   drawing. Keep all objects loaded, including textures and successors.
   The periodic scenery pass visits even models behind the camera. */
static float protect_view(float elapsed, float since_loop, int counter, void *context) {
    (void)elapsed; (void)since_loop; (void)counter; (void)context;
    if (!count || !enabled) return -1.f;
    static double previous;
    double now=(double)host_counter()/frequency;
    double dt=now-previous;
    previous=now;
    FrontView view, light;
    FrontShadow sun = {0};
    XPLMCameraPosition_t c;
    XPLMReadCameraPosition(&c);
    uint64_t stamp=host_ms();
    int steady=camera_steady(&c,dt,stamp);
    enum ViewReason reason=view_mode();
    if (reason==VIEW_ON) {
        if (!ready || !valid_camera || !fov_ref || !lat_ref || !lon_ref || !elevation_ref)
            reason=UNKNOWN_VIEW;
        else if (relocate || refreshing) reason=RELOCATING;
        else if (paused || replay) reason=REPLAYING;
        else if (!steady) reason=stamp-last_command<250 ? CAMERA_COMMAND : CAMERA_MOVE;
    }
    int use=reason==VIEW_ON;
    double x=0., y, z=0.;
    if (use) {
        int width, height;
        XPLMGetScreenSize(&width,&height);
        double fov=XPLMGetDataf(fov_ref);
        XPLMWorldToLocal(XPLMGetDatad(lat_ref),XPLMGetDatad(lon_ref),
                         XPLMGetDatad(elevation_ref),&x,&y,&z);
        use=isfinite(x+y+z) &&
            front_view(&view,c.x,c.y,c.z,c.heading,c.pitch,c.roll,fov,c.zoom,width,height,30.) &&
            front_view(&light,c.x,c.y,c.z,c.heading,c.pitch,c.roll,fov,c.zoom,width,height,8.) &&
            front_sun(&sun,&light,XPLMGetDataf(optics[SUN_YAW]),XPLMGetDataf(optics[SUN_UP]));
    }
    if (!use && reason==VIEW_ON) reason=UNKNOWN_VIEW;
    if (use && sun.lit) {
        double bottom=INFINITY;
        for (unsigned i=0; i<count; ++i) {
            const Slot *s=slots+i;
            if (!s->instance) continue;
            if (!s->bounded) { bottom=-INFINITY; break; }
            double low=s->box.center[1]-s->box.extent[1];
            if (low<bottom) bottom=low;
        }
        front_ground(&sun,bottom-100.);
    }
    unsigned moved=0, hidden=0;
    for (unsigned i=0; i<count; ++i) {
        Slot *s=slots+i;
        if (!s->instance) continue;
        /* Moving away is optional and spread over frames. A model near
           the new picture always comes back on the first opportunity. */
        int hide=use && s->bounded && (s->hidden || moved<95) &&
                 front_outside(&view,&s->box,x,z) && !front_casts(&sun,&light,&s->box);
        hidden+=hide;
        if (hide==s->hidden) continue;
        if (!hide && relocate) {
            place_visible(s);
        } else {
            XPLMDrawInfo_t draw=s->draw;
            if (hide) draw.y-=200000.f;
            XPLMInstanceSetPosition(s->instance,&draw,NULL);
            s->hidden=hide;
        }
        ++moved;
    }
    observe_view(reason,hidden,stamp);
    return -1.f;
}

/* Another shown model shares ground with this one, at any other level. A
   few hundred models take a microsecond or two. */
static int covered(uint64_t key) {
    Place p = place_of(key);
    for (unsigned i=0; i<count; ++i)
        if (slots[i].instance && overlaps(&p, &slots[i].place) && slots[i].row.key != key) return 1;
    return 0;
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
    for (unsigned i=0; i<count; i++) {
        put_ref(&slots[i].row, slots[i].instance ? ACTIVE : WAITING);
        if (slots[i].instance && slots[i].next) put_ref(&slots[i].coming, WARMING);
    }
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
    f->until = f->attempts < 3 ? host_ms()+delays[f->attempts] : UINT64_MAX;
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
    LAB_CALL(lab_event(obj ? 'L' : 'F', &l->row, NULL));
    l->obj = obj;
    l->ready = 1;
    if (!enabled || l->epoch != epoch || memcmp(l->token, endpoint.token, 16))
        finished(l);
}

static XPLMInstanceRef instantiate(XPLMObjectRef obj, const Row *r, double depth,
                                    XPLMDrawInfo_t *draw) {
    const char *refs[] = {NULL};
    XPLMInstanceRef inst = XPLMCreateInstance(obj, refs);
    if (inst) {
        if (auto_shift) auto_shift(inst);
        *draw = position(inst, r, depth);
    }
    return inst;
}

/* A new model takes its place. Nothing covers that ground any longer. */
static void reveal(Slot *s) {
    s->instance = s->next;
    place_visible(s);
    s->next = NULL;
    unseen--;
    changed = 1;
}

static int warm(const Slot *s) {
    return host_ms()-s->since >= WARM_MS;
}

/* Exchange the models of one area once the next one is ready to be seen. */
static void advance(void) {
    for (unsigned i=0; i<count && warming; ++i) {
        Slot *s = slots + i;
        if (!s->instance || !s->next) continue;
        const Row *r = lookup(catalog, s->row.key);
        if (catalog && !same(&s->coming, r)) {
            forget(s);
        } else if (warm(s)) {
            XPLMDrawInfo_t draw = position(s->next, &s->coming, 0);
            XPLMDestroyInstance(s->instance);
            bytes -= weight(&s->row);
            s->row = s->coming;
            s->instance = s->next;
            remember_view(s,draw);
            s->next = NULL;
            warming--;
            changed = 1;
        }
    }
}

/* A shown model left the catalog. If the catalog has others for the same
   ground, keep it until all of them are in memory, then exchange them
   within this callback. Returns 0 if there is nothing to wait for. */
static int exchange(unsigned i) {
    static unsigned successor[MAX_ROWS];
    Place p = slots[i].place;
    unsigned found = 0;
    for (unsigned k=0; k<catalog->head.count; ++k) {
        if (!overlaps(&p, &catalog->places[k])) continue;
        int slot = find_slot(catalog->rows[k].key, NULL);
        if (slot < 0 || (!slots[slot].instance &&
                (!same(&slots[slot].row, catalog->rows+k) || !warm(slots+slot)))) return 1;
        successor[found++] = k;
    }
    if (!found) return 0;
    /* Every other model on this ground that the catalog gave up. Go from the
       end, because drop() moves the last slot into the gap. */
    for (unsigned s=count; s-- > 0;) {
        for (unsigned f=0; f<found; ++f) {
            if (!overlaps(&slots[s].place, &catalog->places[successor[f]])) continue;
            if (!lookup(catalog, slots[s].row.key)) drop(s);
            break;
        }
    }
    for (unsigned f=0; f<found; ++f) {
        uint64_t key = catalog->rows[successor[f]].key;
        int slot = find_slot(key, NULL);
        if (slot >= 0 && !slots[slot].instance && !covered(key)) reveal(slots+slot);
    }
    return 1;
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
    if (previous < 0 && count >= MAX_ROWS) {
        finished(l);
        return;
    }
    /* Keep it out of sight while this or another level shows the ground.
       Bare ground gets its first model at once. */
    int shown = previous >= 0 && slots[previous].instance;
    int hold = !shown && covered(r->key);
    XPLMDrawInfo_t draw;
    XPLMInstanceRef inst = l->obj ? instantiate(l->obj, desired, shown || hold ? DEPTH : 0., &draw) : NULL;
    if (!inst) {
        fail(r);
    } else {
        Slot *s;
        if (previous >= 0) {
            s = slots + previous;
            if (shown) forget(s);
            else {
                XPLMDestroyInstance(s->next);
                bytes -= weight(&s->row);
                unseen--;
            }
        } else {
            s = slots + count++;
            slot_map[pos] = (int)count;
            if (!(r->key & 0x80000000u)) active_google++;
        }
        s->since = host_ms();
        if (shown) {
            s->coming = *desired;
            s->next = inst;
            warming++;
        } else {
            s->row = *desired;
            s->place = place_of(desired->key);
            s->instance = hold ? NULL : inst;
            if (!hold) remember_view(s,draw);
            s->next = hold ? inst : NULL;
            unseen += hold;
        }
        bytes += weight(desired);
        metrics.placements++;
        metrics.last_load_ms = (uint32_t)(host_ms()-l->submitted);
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
        metrics.submitted = l->submitted = host_ms();
        bytes += weight(r);
        changed = 1;
        allow--;
        max_bytes -= r->texture;
        LAB_CALL(lab_event('R', r, NULL));
        XPLMLoadObjectAsync(path, loaded, l);
        return;
    }
}

static int loading(uint64_t key) {
    for (int i=0; i<MAX_LOADS; i++)
        if (loads[i].busy && loads[i].row.key == key) return 1;
    return 0;
}

static int loadable(const Row *r, uint64_t now) {
    if (pending && loading(r->key)) return 0;
    if (weight(r)+bytes > ((uint64_t)ceiling_mb << 20) || r->texture > max_bytes) return 0;
    if (metres(r->lat, r->lon) > 1.5*far_m) return 0;
    Fault *f = fault_for(r);
    return !(f && same(r, &f->row) && f->until > now);
}

/* An exchange needs all its models in memory. With every place taken, several
   half-loaded ones would wait for each other for ever. Finish one at a time,
   for a moment past the limit. */
static void finish_exchange(uint64_t now) {
    static unsigned next;
    static uint64_t again;
    if (pending || now < again) return;
    again = now + 50;
    for (unsigned looked=0; looked<count; ++looked, ++next) {
        if (next >= count) next = 0;
        const Slot *s = slots + next;
        if (!s->instance || lookup(catalog, s->row.key)) continue;
        for (unsigned i=0; i<catalog->head.count; ++i) {
            const Row *r = catalog->rows + i;
            if (!overlaps(&s->place, catalog->places+i) || find_slot(r->key, NULL) >= 0 || !loadable(r, now)) continue;
            submit(r);
            if (allow <= 0 || pending >= MAX_LOADS || count + pending >= MAX_ROWS) return;
        }
        if (pending) return;
    }
}

/* One grant covers a number of loads and their total texture size. The
   worker raises both only while frames stay even. */
static void admit(uint64_t now) {
    if (!catalog || catalog->head.mode != SHOW || !allow || pending >= MAX_LOADS ||
        requested != applied || now >= expiry || now < cooldown) return;
    int full = 0;
    for (unsigned i=0; i<catalog->head.count; ++i) {
        const Row *r = catalog->rows + i;
        int old = find_slot(r->key, NULL);
        /* One successor at a time. It takes its place within half a second. */
        if (old >= 0 && (same(r, &slots[old].row) || (slots[old].instance && slots[old].next))) continue;
        if (old < 0 && count + pending >= MAX_ACTIVE) {
            full = 1;
            continue;
        }
        if (!loadable(r, now)) continue;
        submit(r);
        if (allow <= 0 || pending >= MAX_LOADS) break;
    }
    if (full) finish_exchange(now);
}

static void new_epoch(void) {
    no_hide_until=host_ms()+500;
    if (++epoch == 0) epoch = 1;
    allow = 0;
    applied = requested = 0;
    steady_frames = 0;
    previous_interval = 0;
    probe_limit = 8;
    probing = 0;
    recent_count = wanted_count = 0;
    memset(done, 0, sizeof(done));
    catalog = NULL;
    changed = 1;
    cursor = 0;
    relocate = count != 0;
    memset(faults, 0, sizeof(faults));
}

static void refresh_catalog(void) {
    Catalog *next = io_take(catalog);
    if (next && next != catalog && next->head.epoch == epoch &&
        !memcmp(next->head.token, endpoint.token, 16) && next->head.seq > applied) {
        catalog = next;
        applied = next->head.seq;
        changed = 1;
        /* Never restart the pass here. Several catalogs arrive per second. The
           newest models, those ahead of the aircraft, are the last in the table
           of a large city. They would stay in memory and never be shown. */
    } else if (next != catalog) {
        /* Once io_take advances, the helper may recycle the previous buffer. */
        catalog = NULL;
    }
}

/* Shown models to look at in one frame. The whole table then takes a fraction
   of a second, and one exchange still ends the work of a frame. */
#define PASS_STEPS 96

static void update_instances(int moving, uint64_t now) {
    int clear = catalog && catalog->head.mode == CLEAR;
    if (!moving && !clear) return;
    int reconciled = catalog && catalog->head.mode == SHOW && now-last_reply < 5000;
    /* Before AutoShift, X-Plane leaves every object behind when the origin
       moves. A pass over several frames would show them in two places. */
    if (relocate && !auto_shift) {
        for (unsigned i=0; i<count; ++i) {
            Slot *s = slots + i;
            if (s->next) position(s->next, s->instance ? &s->coming : &s->row, DEPTH);
            if (s->instance) place_visible(s);
        }
        relocate = 0;
    }
    /* A scenery reset invalidates the old approval. Hold both revisions
       until the worker confirms which one is safe on the new terrain. */
    if (warming && reconciled) advance();
    for (int steps=0; count && steps<PASS_STEPS; ++steps) {
        if (cursor >= count) {
            cursor = 0;
            relocate = 0;
        }
        Slot *s = &slots[cursor];
        const Row *r = lookup(catalog, s->row.key);
        int distant = metres(s->row.lat, s->row.lon) > 1.5*far_m;
        if (!clear && reconciled && !r && !distant && s->instance) {
            uint64_t key = s->row.key;
            if (exchange(cursor)) {
                /* Gone with its group, or still waiting for the rest of it. */
                int slot = find_slot(key, NULL);
                if (slot < 0) {
                    /* Other slots moved into the gaps of the group. */
                    if (relocate) cursor = 0;
                    break;
                }
                if (relocate) place_visible(slots+slot);
                if (++cursor >= count) {
                    cursor = 0;
                    relocate = 0;
                    break;
                }
                continue;
            }
        }
        if (clear || (reconciled && !r) || distant) {
            drop(cursor);
            if (clear || steps < 3) continue;
            break;
        }
        if (relocate && s->next) position(s->next, s->instance ? &s->coming : &s->row, DEPTH);
        if (!s->instance) {
            if (same(&s->row, r)) refresh_row(s, r);
            if (reconciled && same(&s->row, r) && !covered(s->row.key)) reveal(s);
        } else if (relocate || (same(&s->row, r) && fabs(s->row.altitude - r->altitude) > .01)) {
            if (same(&s->row, r)) refresh_row(s, r);
            place_visible(s);
        }
        if (++cursor >= count) {
            cursor = 0;
            relocate = 0;
            break;
        }
    }
}

static float last_origin_lat, last_origin_lon;

static int bind_socket(void) {
    struct sockaddr_in local = {0};
    local.sin_family = AF_INET;
    local.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (sock == HOST_INVALID) return 0;
    if (bind(sock, (struct sockaddr *)&local, sizeof(local)) ||
        !host_nonblocking(sock)) {
        host_close(sock);
        sock = HOST_INVALID;
        return 0;
    }
    peer = local;
    return 1;
}

static void send_packet(const void *data, int size) {
    sendto(sock, data, size, 0, (struct sockaddr *)&peer, sizeof(peer));
}

/* Only equal geographic coordinates are reusable. Date line and
   latitude-band changes can miss the fast path safely. */
static void start_grid(uint64_t now) {
    probe_began = now;
    probe_index = 0;
    probing = 1;
    memset(copied, 0, sizeof(copied));
    memset(&response, 0, sizeof(response));
    memcpy(response.magic, "APH1", 4);
    memcpy(response.token, endpoint.token, 16);
    response.id = query.id;
    response.epoch = epoch;
    for (unsigned j=0; j<recent_count; ++j) {
        unsigned k = (recent_next+BORDER_HISTORY-1-j)%BORDER_HISTORY;
        const Area *q = &recent[k].q;
        if (now-recent[k].began > 2000 || recent[k].samples.epoch != epoch ||
            q->dlat != query.dlat || q->dlon != query.dlon) continue;
        int to, from, stride;
        if (q->lon == query.lon && fabs(q->lat-query.lat) == 2*query.dlat) {
            to = q->lat > query.lat ? 0 : SAMPLES-GRID;
            from = SAMPLES-GRID-to;
            stride = 1;
        } else if (q->lat == query.lat && fabs(q->lon-query.lon) == 2*query.dlon) {
            to = q->lon < query.lon ? 0 : GRID-1;
            from = GRID-1-to;
            stride = GRID;
        } else continue;
        const Heights *previous = &recent[k].samples;
        for (int i=0; i<GRID; ++i, to+=stride, from+=stride) {
            if (!copied[to] && previous->flags[from]) {
                copied[to] = 1;
                response.flags[to] = previous->flags[from];
                response.heights[to] = previous->heights[from];
            }
        }
    }
    while (probe_index < SAMPLES && copied[probe_index]) ++probe_index;
}

static void next_grid(uint64_t now) {
    probing = 0;
    if (!wanted_count) return;
    query = wanted[0];
    memmove(wanted, wanted+1, --wanted_count*sizeof(*wanted));
    start_grid(now);
}

static void queue_grids(const Query *q, uint64_t now) {
    int keep = 0;
    wanted_count = 0;
    for (unsigned i=0; i<q->count; ++i) {
        const Area *a = q->areas + i;
        if (!(a->id && fabs(a->lat) < 90 && fabs(a->lon) <= 180 &&
              a->dlat > 0 && a->dlat <= .0111 && a->dlon > 0 && a->dlon <= 45 &&
              metres(a->lat, a->lon) <= 1.5*far_m + 1000)) continue;
        if (probing && a->id == query.id) {
            keep = 1;
            continue;
        }
        unsigned k = 0;
        while (k < MAX_GRIDS && done[k].id != a->id) ++k;
        if (k < MAX_GRIDS) send_packet(&done[k], sizeof(*done));
        else wanted[wanted_count++] = *a;
    }
    /* A grid that left the list is of no use to the current view. */
    if (!keep) next_grid(now);
}

static void remember_grid(void) {
    for (int i=0; i<SAMPLES; ++i)
        if (!response.flags[i]) return;
    recent[recent_next].q = query;
    recent[recent_next].began = probe_began;
    Heights *samples = &recent[recent_next].samples;
    *samples = response;
    for (int i=0; i<SAMPLES; ++i)
        if (copied[i]) samples->flags[i] = 0;
    recent_next = (recent_next+1)%BORDER_HISTORY;
    if (recent_count < BORDER_HISTORY) ++recent_count;
}

/* Airport placement (103) is different from camera movement, an ordinary
   scenery change (104), or a landing. A moving aircraft cannot regain a
   refresh window merely by stopping on the taxiway. */
static void visit(void) {
    if (++airport == 0) airport = 1;
    parking = SETTLING;
    was_parked = 0;
    still_since = moving_since = 0;
}

static int near_aircraft(double lat, double lon) {
    if (!lat_ref || !lon_ref || !(fabs(lat) <= 90 && fabs(lon) <= 180)) return 0;
    double dy = XPLMGetDatad(lat_ref) - lat;
    double dx = remainder(XPLMGetDatad(lon_ref)-lon, 360.) * cos(lat*0.0174532925199433);
    return hypot(dx, dy)*111195. <= 30.;
}

static int stationary(void) {
    if (!scenery_loading || !on_ground || !speed_ref || !pause_ref || !replay_ref ||
        XPLMGetDatai(scenery_loading) || XPLMGetDatai(pause_ref) ||
        XPLMGetDatai(replay_ref) || XPLMGetDatai(on_ground) != 1) return 0;
    return fabsf(XPLMGetDataf(speed_ref)) < .35f;
}

static void watch_visit(uint64_t now) {
    if (!airport || parking == DEPARTED) return;
    if (parking == REFRESHED) {
        /* Debounce a duplicate airport message, but allow a later return
           to the same start after leaving it. Never arm on a landing. */
        if (now-still_since >= 1000 && !refreshing) {
            still_since = now;
            if (scenery_loading && !XPLMGetDatai(scenery_loading) &&
                !near_aircraft(last_refresh_lat, last_refresh_lon)) {
                last_refresh_lat = 999.;
                parking = DEPARTED;
            }
        }
        return;
    }
    if (!on_ground || !scenery_loading || !speed_ref || !pause_ref || !replay_ref) {
        parking = DEPARTED;
        return;
    }
    if (XPLMGetDatai(scenery_loading) || XPLMGetDatai(pause_ref) || XPLMGetDatai(replay_ref)) {
        still_since = moving_since = 0;
        parking = SETTLING;
    } else if (!stationary()) {
        if (!moving_since) moving_since = now;
        /* Allow initial aircraft placement to settle, never taxi after arming. */
        if (was_parked || now-moving_since >= 1500) parking = DEPARTED;
        still_since = 0;
    } else {
        moving_since = 0;
        if (!still_since) still_since = now;
        if (now-still_since >= 900) {
            /* A reload can generate another airport message, including after
               the SDK call returns. Never reload the same placement again. */
            if (near_aircraft(last_refresh_lat, last_refresh_lon)) {
                parking = REFRESHED;
            } else {
                last_refresh_lat = 999.;
                was_parked = 1;
                parking = PARKED;
            }
        }
    }
}

static int can_refresh(const Refresh *r, size_t size, uint64_t now) {
    if (parking != PARKED || !valid_camera || !catalog || catalog->head.mode != SHOW ||
        pending || !count || r->airport != airport || r->epoch != epoch ||
        r->echo != sequence || now-sent > 850 || now-last_reply > 850 ||
        !r->count || r->count > MAX_REPLACEMENTS ||
        size != sizeof(*r) - (MAX_REPLACEMENTS-r->count)*sizeof(Replacement) ||
        memcmp(r->token, endpoint.token, 16) || !stationary() || !near_aircraft(r->lat, r->lon)) return 0;
    for (unsigned i=0; i<r->count; ++i) {
        const Replacement *m = &r->models[i];
        int s = find_slot(m->key, NULL);
        if (s < 0 || !slots[s].instance || (m->key & 0x80000000u) ||
            memcmp(m->asset, slots[s].row.asset, 16)) return 0;
    }
    last_refresh_lat = r->lat;
    last_refresh_lon = r->lon;
    return 1;
}

static int receive(uint64_t now) {
    for (int i=0; i<8; ++i) {
        struct sockaddr_in sender;
        HostAddressSize size = sizeof(sender);
        /* POSIX recvfrom truncates a long datagram. Never accept its prefix. */
        union { Grant g; Query q; Refresh r; char raw[sizeof(Refresh)+1]; } packet;
        int n = recvfrom(sock, packet.raw, sizeof(packet.raw), 0, (struct sockaddr *)&sender, &size);
        if (n < 0 || n > (int)sizeof(Refresh)) break;
        if (sender.sin_addr.s_addr != peer.sin_addr.s_addr || sender.sin_port != peer.sin_port) continue;
        Grant *g = &packet.g;
        Query *q = &packet.q;
        if (n == sizeof(Grant) && !memcmp(g->magic, "APG1", 4) &&
            !memcmp(g->token, endpoint.token, 16) && g->epoch == epoch &&
            g->echo == sequence && g->echo > last_echo && now-sent <= 850 &&
            g->far_m >= 500 && g->far_m <= 30000 && g->allowed <= MAX_LOADS &&
            g->ceiling_mb <= 262144 && g->bytes <= MAX_GRANT && g->catalog >= requested) {
            last_echo = g->echo;
            last_reply = now;
            far_m = g->far_m;
            ceiling_mb = g->ceiling_mb;
            max_bytes = g->bytes;
            expiry = sent+850;
            allow = (int)g->allowed;
            requested = g->catalog;
            if (requested > applied) io_request(requested);
        } else if (n == sizeof(Query) && !memcmp(q->magic, "APQ2", 4) &&
                   !memcmp(q->token, endpoint.token, 16) && q->epoch == epoch &&
                   q->count && q->count <= MAX_GRIDS && valid_camera) {
            queue_grids(q, now);
        } else if (n >= 56 && !memcmp(packet.r.magic, "APR1", 4) &&
                   can_refresh(&packet.r, (size_t)n, now)) return 1;
    }
    return 0;
}

/* Return the ground height in MSL metres. Converting the hit back to world
   coordinates is essential because the local Y origin is movable. */
static int ground(double lat, double lon, double guess, float *height, int *wet) {
    if (!probe) return 0;
    XPLMProbeInfo_t info = {0};
    info.structSize = sizeof(info);
    double x, y, z, alt = guess;
    /* The vertical is tilted against the local Y axis far from the origin.
       Starting within 250 m of the ground, that shifts the point by less
       than a metre at 20 km. Only a poor guess needs a second probe. */
    for (int pass=0; pass<2; ++pass) {
        double from = alt;
        XPLMWorldToLocal(lat, lon, alt, &x, &y, &z);
        if (XPLMProbeTerrainXYZ(probe, (float)x, (float)y, (float)z, &info) != xplm_ProbeHitTerrain)
            return 0;
        XPLMLocalToWorld(info.locationX, info.locationY, info.locationZ, &x, &z, &alt);
        if (!(alt >= -1000 && alt <= 10000)) return 0;
        if (fabs(alt-from) < 250) break;
        if (!pass) alt += 100;
    }
    *height = (float)alt;
    *wet = info.is_wet;
    return 1;
}

static void step_probe(uint64_t now) {
    int i = probe_index++, wet;
    double lat = query.lat + (1 - 2.0*(i/GRID)/(GRID-1))*query.dlat;
    double lon = query.lon + (2.0*(i%GRID)/(GRID-1) - 1)*query.dlon;
    if (lon > 180) lon -= 360;
    if (lon < -180) lon += 360;
    float height;
    /* The neighbour on the same row, or the one a row before. */
    int last = i%GRID ? i-1 : i-GRID;
    double guess = last >= 0 && response.flags[last] ? response.heights[last] : 12000.;
    if (ground(lat, lon, guess, &height, &wet)) {
        response.heights[i] = height;
        response.flags[i] = wet ? 2 : 1;
    }
    while (probe_index < SAMPLES && copied[probe_index]) ++probe_index;
    if (probe_index == SAMPLES) {
        remember_grid();
        send_packet(&response, sizeof(response));
        done[done_next] = response;
        done_next = (done_next+1)%MAX_GRIDS;
        next_grid(now);
    }
}

static void send_view(uint64_t now) {
    View v = {0};
    memcpy(v.magic, "APV1", 4);
    memcpy(v.token, endpoint.token, 16);
    v.seq = ++sequence;
    v.epoch = epoch;
    v.airport = airport;
    v.parking = parking;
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
        if (ground(cam_lat, cam_lon, 12000., &y, &wet))
            v.agl = (float)fmax(0, cam_alt-y);
    }
    if (ready && lat_ref && lon_ref && agl_ref && speed_ref && elevation_ref && track_ref) {
        v.aircraft_lat = XPLMGetDatad(lat_ref);
        v.aircraft_lon = XPLMGetDatad(lon_ref);
        v.aircraft_alt = (float)XPLMGetDatad(elevation_ref);
        v.aircraft_agl = XPLMGetDataf(agl_ref);
        /* The dataref keeps its last value while nothing moves. */
        v.speed = paused ? 0 : XPLMGetDataf(speed_ref);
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
    v.active = count; /* Same total as the published state. */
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
    v.pending_ms = 0;
    for (int i=0; i<MAX_LOADS; ++i)
        if (loads[i].busy && now-loads[i].submitted > v.pending_ms)
            v.pending_ms = (uint32_t)(now-loads[i].submitted);
    send_packet(&v, sizeof(v));
    frame_ms = 0;
    sent = now;
    next_view = now + (valid_camera ? 250 : 1000);
}

static void camera_state(void) {
    paused = pause_ref && XPLMGetDatai(pause_ref);
    replay = replay_ref && XPLMGetDatai(replay_ref);
    valid_camera = 0;
    if (!ready) return;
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
    /* Auto-shift moves the position. Refresh orientation as well, using
       the same bounded relocation pass as older SDKs. */
    if (origin_lat && origin_lon) {
        float a = XPLMGetDataf(origin_lat), b = XPLMGetDataf(origin_lon);
        if (last_origin_lat != a || last_origin_lon != b) {
            last_origin_lat = a;
            last_origin_lon = b;
            recent_count = 0;
            if (probing) start_grid(host_ms());
            cursor = 0;
            relocate = count != 0;
        }
    }
}

static float tick(float elapsed, float since_loop, int counter, void *context) {
    (void)since_loop; (void)counter; (void)context;
    int64_t began = host_counter();
    uint64_t now = host_ms();
    if (!pack_locked && XPLMGetDatai(scenery_loading)) freeze_pack();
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
    watch_visit(now);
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
    if (measure && elapsed < .040f && fabsf(elapsed-previous_interval) <= .003f && now >= cooldown) {
        if (steady_frames < 12) ++steady_frames;
    } else steady_frames = 0;
    previous_interval = measure ? elapsed : 0;
    if (before != valid_camera) {
        next_view = 0;
        recent_count = 0;
        if (probing) start_grid(now);
    }
    if (receive(now)) {
        /* Consume the visit before calling out. The SDK can dispatch plugin
           messages synchronously. Never perform file work in this callback. */
        parking = REFRESHED;
        still_since = now;
        allow = 0;
        refreshing = 1;
        send_view(now); /* Tell the worker before a possibly synchronous load. */
        XPLMReloadScenery();
        refreshing = 0;
        next_view = 0;
        return -1;
    }
    refresh_catalog();
    if (probing && valid_camera && now >= cooldown && now-last_reply < 2000) {
        /* A queue only forms while the view has empty ground, and nothing can
           appear there before its grid is complete. Work through it with a
           share of the frame, whatever its rate: 6 % up to a millisecond
           while frames are even, half of that otherwise. A single grid is
           for later and takes a third. A terrain call cannot be interrupted.
           Leave extra room when the view packet is due on this frame. */
        int even = steady_frames >= 12;
        int queue = wanted_count > 0;
        int ceiling = queue || even ? SAMPLES : 64;
        float frame = measure ? elapsed*1e6f : 10000.f;
        int extra = (int)fminf(1000.f, frame*(queue ? .06f : .02f)*(even ? 1.f : .5f));
        int budget = (now >= next_view ? 40 : 65) + extra;
        /* Each stable frame already has a measured microsecond budget.
           Do not throttle a quiet callback because the previous one had
           to send a view packet or handle an isolated expensive hit. */
        if (even || probe_limit > ceiling) probe_limit = ceiling;
        int64_t start = host_counter();
        for (int i=1; probing && i<=probe_limit; ++i) {
            step_probe(now);
            int64_t current = host_counter();
            int64_t cost = (current-start)*1000000;
            if (cost*(i+1) >= frequency*budget*i ||
                (current-began)*1000000 >= frequency*(80+extra)) {
                probe_limit = i > 8 ? i-1 : 8;
                break;
            }
            if (i == probe_limit && cost < frequency*budget*3/4 && probe_limit < ceiling) {
                probe_limit += 4;
                if (probe_limit > ceiling) probe_limit = ceiling;
                break;
            }
        }
    }
    if (!valid_camera) allow = 0;
    for (int i=0, settled=0; i<MAX_LOADS && settled<SETTLED; ++i) {
        Load *l = &loads[i];
        if (l->busy && l->ready && (valid_camera || l->epoch != epoch ||
            (catalog && catalog->head.mode == CLEAR))) {
            settle(l);
            ++settled;
        }
    }
    update_instances(valid_camera, now);
    if (valid_camera) admit(now);
    if (changed && endpoint.port) report();
    /* Shorten the next acknowledgement only while actively filling a
       healthy scene, with room for another SDK load. */
    if (endpoint.port && valid_camera && pending < MAX_LOADS &&
        steady_frames >= 12 && now-last_reply < 850 && next_view > sent+125 &&
        (probing || (catalog && catalog->head.mode == SHOW &&
         (catalog->head.count > count || now-metrics.submitted < 400))))
        next_view = sent+125;
    if (endpoint.port && now >= next_view) send_view(now);
    if (measure) {
        uint64_t delta = (uint64_t)(host_counter()-began);
        uint64_t bin = (delta*200000 + frequency-1)/frequency;
        uint32_t ms = (uint32_t)ceil(elapsed*1000.);
        metrics.frames++;
        metrics.covered += count > unseen;
        metrics.elapsed_us += (uint64_t)(elapsed*1000000.+.5);
        if (ms > metrics.frame_max_ms) metrics.frame_max_ms = ms;
        metrics.interval_ms[ms < 255 ? ms : 255]++;
        metrics.tick_us[bin < 255 ? bin : 255]++;
    }
    LAB_CALL(lab_frame(began, elapsed));
    return -1;
}

static int credit(XPLMDrawingPhase phase, int before, void *unused) {
    (void)phase; (void)before; (void)unused;
    LAB_CALL(lab_draw_info());
    if (active_google) {
        float rgb[3] = {1,1,1};
        XPLMDrawTranslucentDarkBox(6, 30, 194, 5);
        XPLMDrawString(rgb, 12, 12, "3D imagery: Google Earth", NULL, xplmFont_Basic);
    }
    return 1;
}

static int drawing;
/* Keep a complete signature in the binary for the local installer. */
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
    count = unseen = warming = active_google = failures = pending = 0;
    revision = bytes = sequence = last_echo = 0;
    slow_frames = very_slow = 0;
    memset(&metrics, 0, sizeof(metrics));
    frame_ms = 0;
    ready = valid_camera = paused = replay = 0;
    pack_locked = refreshing = 0;
    airport = parking = 0;
    last_refresh_lat = 999.;
    cooldown = last_reply = 0;
    probe_limit = 8;
    XPLMEnableFeature("XPLM_USE_NATIVE_PATHS", 1);
    char root[4096];
    XPLMGetSystemPath(root);
    frequency = host_frequency();
    if (!host_network()) return 0;
    if (!bind_socket() || !io_start(root)) {
        if (sock != HOST_INVALID) host_close(sock);
        host_cleanup();
        return 0;
    }
    epoch = (uint32_t)host_ms() | 1;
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
    on_ground = XPLMFindDataRef("sim/flightmodel/failures/onground_any");
    scenery_loading = XPLMFindDataRef("sim/graphics/scenery/async_scenery_load_in_progress");
    if (!scenery_loading || ready || XPLMGetDatai(scenery_loading)) pack_locked = 1;
    io_pack_phase(pack_locked ? PACK_LOCKED : PACK_STARTING);
    new_epoch();
    previous_lat = 999;
    next_view = next_endpoint = 0;
    LAB_CALL(lab_open());
    XPLMRegisterFlightLoopCallback(tick, -1, NULL);
    const char *views_enabled=getenv("AO_PHOTO_VIEWS");
    if (!views_enabled || strcmp(views_enabled,"0")) {
        view_guard(1);
        XPLMCreateFlightLoop_t config={sizeof(config),xplm_FlightLoop_Phase_AfterFlightModel,
                                       protect_view,NULL};
        view_loop=XPLMCreateFlightLoop(&config);
        if (view_loop) XPLMScheduleFlightLoop(view_loop,-1.f,1);
    } else XPLMDebugString("AutoOrtho Photo views: off, test control\n");
    return 1;
}

PLUGIN_API void XPluginDisable(void) {
    if (!enabled) return;
    enabled = 0;
    pack_locked = 1;
    io_pack_phase(PACK_OFF);
    XPLMUnregisterFlightLoopCallback(tick, NULL);
    if (view_loop) XPLMDestroyFlightLoop(view_loop);
    view_loop=NULL;
    view_guard(0);
    LAB_CALL(lab_close());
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
    host_close(sock);
    host_cleanup();
}

PLUGIN_API void XPluginReceiveMessage(XPLMPluginID sender, int message, void *param) {
    if (sender != XPLM_PLUGIN_XPLANE) return;
    if (message == XPLM_MSG_SCENERY_LOADED || message == XPLM_MSG_AIRPORT_LOADED ||
        (message == XPLM_MSG_PLANE_LOADED && !param)) {
        if (enabled && !refreshing && (!ready || message == XPLM_MSG_AIRPORT_LOADED))
            visit();
        ready = 1;
        if (enabled) {
            freeze_pack();
            new_epoch();
            next_view = 0;
        }
    }
}
