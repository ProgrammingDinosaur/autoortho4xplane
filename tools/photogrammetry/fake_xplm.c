/* SDK surrogate for testing the shipping .xpl in a private process.
   Never copy this test library to X-Plane or to a distribution. */
#include "../../autoortho/photogrammetry/plugin/host.h"
#include <stdint.h>
#include <math.h>
#include <string.h>
#define XPLM 1
#include "XPLMDefs.h"
#undef XPLM
#include "XPLMPlugin.h"
#include "XPLMUtilities.h"
#include "XPLMProcessing.h"
#include "XPLMDataAccess.h"
#include "XPLMInstance.h"
#include "XPLMCamera.h"
#include "XPLMGraphics.h"
#include "XPLMDisplay.h"
#include "XPLMScenery.h"

static char root[4000], path[1024];
static XPLMFlightLoop_f loop;
static XPLMDrawCallback_f paint;
static XPLMObjectLoaded_f callback;
static void *context;
static double lat, lon;
static float agl, yaw, seconds, speed;
static float next_tick, elapsed_tick;
static int paused, replay, water, terrain_miss, parked, refreshes;
static int dem_set, supports_shift, shifts;
static double base_lat, base_lon, span_lat, span_lon;
static float dem[225];
static double axes[9];
static float reference;
static XPLMDrawInfo_t placed;
static int loads, objects, instances, positions, peak, errors, credits, refused, probes, drops;
static HostThreadId main_thread;
static struct { char path[512]; XPLMObjectLoaded_f cb; void *ctx; int id; } queue[32];
static int waiting, head_id;
static int64_t probe_cost; /* Counter ticks. A real terrain probe is not free. */
XPLM_API int fake_head(void) { return head_id; }

static const char *decimal(const char *at, const char *end, double *value)
{
    double digits = 0, scale = 1;
    int negative = 0, found = 0, point = 0;
    while (at < end && *at == ' ') at++;
    if (at < end && *at == '-') { negative = 1; at++; }
    for (; at < end; at++) {
        if (*at == '.' && !point) point = 1;
        else if (*at >= '0' && *at <= '9') {
            digits = 10*digits+*at-'0';
            found = 1;
            if (point) scale *= 10;
        } else break;
    }
    *value = (negative ? -digits : digits)/scale;
    return found ? at : NULL;
}

/* X-Plane reads the text of a model in compiled code. The lab has to as well,
   or large models take many times as long as in a flight. */
XPLM_API int fake_obj8(const char *at, long long size, int points, int count, float *vertices, int *indices)
{
    const char *end = at+size;
    double value;
    for (int i=0; i<points; i++) {
        if (end-at < 3 || memcmp(at, "VT ", 3)) return 0;
        at += 2;
        for (int k=0; k<8; k++) {
            if (!(at = decimal(at, end, &value))) return 0;
            *vertices++ = (float)value;
        }
        if (at >= end || *at++ != '\n') return 0;
    }
    for (int i=0; i<count; i++) {
        int row = i < count/10*10 ? 10 : 1;
        if (i%row == 0) {
            const char *name = row == 10 ? "IDX10 " : "IDX ";
            int length = row == 10 ? 6 : 4;
            if (end-at < length || memcmp(at, name, length)) return 0;
            at += length-1;
        }
        if (!(at = decimal(at, end, &value)) || value < 0 || value >= points) return 0;
        *indices++ = (int)value;
        if (i%row == row-1 && (at >= end || *at++ != '\n')) return 0;
    }
    return end-at > 5 && !memcmp(at, "TRIS ", 5);
}
static void check(void) {
    if (!host_current(main_thread)) ++errors;
}

#include "fake_flight.h"

/* The lab supplies a controlled camera. Native views can be exercised by
   a test without the lab overriding the displayed instance set. */
static int view_flags, watchers, view_messages;
static int sun_heading, sun_pitch, probe_calls;
XPLM_API void fake_sun(int heading, int pitch) {
    sun_heading=heading;
    sun_pitch=pitch;
}
XPLM_API int fake_view_messages(void) { return view_messages; }
void XPLMDebugString(const char *text) {
    check();
    if (strstr(text,"views:")) ++view_messages;
}
static XPLMFlightLoop_f after;
static struct {
    char name[80];
    XPLMCommandCallback_f handler;
    void *ref;
} commands[128];
static int ncommands;
XPLM_API void fake_view_flags(int value) { view_flags=value; }
XPLM_API int fake_watchers(void) { return watchers; }
XPLM_API int fake_command(const char *name, int phase) {
    for (int i=0; i<ncommands; ++i) {
        if (!strcmp(name,commands[i].name) && commands[i].handler)
            return commands[i].handler((XPLMCommandRef)&commands[i],phase,commands[i].ref);
    }
    return -1;
}
int XPLMIsCameraBeingControlled(XPLMCameraControlDuration *duration) {
    check();
    if (duration) *duration=xplm_ControlCameraForever;
    return flying || (view_flags&1);
}
void XPLMGetAllMonitorBoundsGlobal(XPLMReceiveMonitorBoundsGlobal_f cb, void *context) {
    check();
    if (view_flags&2) {
        cb(0,0,1080,1920,0,context);
        cb(1,1920,1080,3840,0,context);
    }
}
XPLMCommandRef XPLMFindCommand(const char *name) {
    check();
    if (view_flags&64) {
        const char *core[]={"sim/view/3d_cockpit_cmnd_look","sim/view/forward_with_nothing",
            "sim/view/back","sim/view/chase","sim/view/circle","sim/view/left_90","sim/view/right_90",
            "sim/general/hat_switch_left","sim/general/hat_switch_right"};
        unsigned i=0;
        while (i<sizeof core/sizeof core[0] && strcmp(core[i],name)) ++i;
        if (i==sizeof core/sizeof core[0]) return NULL;
    }
    if ((view_flags&32) && !strcmp(name,"sim/view/back")) return NULL;
    for (int i=0;i<ncommands;++i)
        if (!strcmp(commands[i].name,name)) return (XPLMCommandRef)&commands[i];
    if (ncommands>=128 || strlen(name)>=sizeof commands[0].name) {++errors;return NULL;}
    strcpy(commands[ncommands].name,name);
    return (XPLMCommandRef)&commands[ncommands++];
}
void XPLMRegisterCommandHandler(XPLMCommandRef cmd,XPLMCommandCallback_f handler,int before,void *ref) {
    check();
    for (int i=0;i<ncommands;++i) {
        if ((XPLMCommandRef)&commands[i]!=cmd) continue;
        if (commands[i].handler || !before) ++errors;
        commands[i].handler=handler;
        commands[i].ref=ref;
        ++watchers;
        return;
    }
    ++errors;
}
void XPLMUnregisterCommandHandler(XPLMCommandRef cmd,XPLMCommandCallback_f handler,int before,void *ref) {
    check();
    for (int i=0;i<ncommands;++i) {
        if ((XPLMCommandRef)&commands[i]!=cmd) continue;
        if (handler!=commands[i].handler || !before || commands[i].ref!=ref) ++errors;
        commands[i].handler=NULL;
        --watchers;
        return;
    }
    ++errors;
}
XPLMFlightLoopID XPLMCreateFlightLoop(XPLMCreateFlightLoop_t *config) {
    check();
    if (after || config->phase!=xplm_FlightLoop_Phase_AfterFlightModel || config->refcon) ++errors;
    after=config->callbackFunc;
    return (XPLMFlightLoopID)&after;
}
void XPLMScheduleFlightLoop(XPLMFlightLoopID id,float interval,int relative) {
    check();
    if (id!=(XPLMFlightLoopID)&after || interval!=-1.f || !relative) ++errors;
}
void XPLMDestroyFlightLoop(XPLMFlightLoopID id) {
    check();
    if (id!=(XPLMFlightLoopID)&after || !after) ++errors;
    after=NULL;
}


XPLM_API void fake_init(const char *directory) {
    flying = frame_no = placed_count = patches_used = fallback_count = 0;
    parked = refreshes = 0;
    view_flags=1;
    fake_sun(0,75);
    probe_calls=0;
    view_messages=0;
    main_thread = host_self();
    if (strlen(directory) >= 512) { errors = 1; return; }
    strcpy(root, directory);
    loads = objects = instances = positions = peak = errors = credits = refused = probes = drops = 0;
    seconds = reference = next_tick = elapsed_tick = 0;
    memset(axes, 0, sizeof(axes));
    axes[0] = axes[4] = axes[8] = 1.;
    memset(&placed, 0, sizeof(placed));
    callback = NULL; waiting = head_id = 0;
    water = terrain_miss = dem_set = supports_shift = shifts = 0;
}
XPLM_API void fake_probe_cost(double us) {
    probe_cost = (int64_t)(us*host_frequency()/1e6);
}
/* Rotate the geographic tangent frame into a different local SDK frame. */
XPLM_API void fake_axes(const double *matrix) {
    memcpy(axes, matrix, sizeof(axes));
    reference++;
}
XPLM_API void fake_angles(float *out) {
    out[0] = placed.heading; out[1] = placed.pitch; out[2] = placed.roll;
}
XPLM_API void fake_dem(double a, double b, double height, double width, float *values) {
    base_lat = a; base_lon = b; span_lat = height; span_lon = width;
    memcpy(dem, values, sizeof(dem));
    dem_set = 1;
}
XPLM_API void fake_view(double a, double b, float altitude, float heading, float gs, int flags) {
    lat = a; lon = b; agl = altitude; yaw = heading; speed = gs;
    paused = flags & 1; replay = flags & 2; water = flags & 4; terrain_miss = flags & 8;
}
XPLM_API void fake_step(float delta) {
    if (!loop) { ++errors; return; }
    if (!paused) seconds += delta;
    ++frame_no;
    elapsed_tick += delta;
    /* XPLM dispatches negative intervals by frame count and positive ones
       by elapsed time. tick() sleeps when there is no worker endpoint. */
    if (!flying || (next_tick < 0.f && (next_tick += 1.f) >= 0.f) ||
            (next_tick > 0.f && (next_tick -= delta) <= .000001f)) {
        next_tick = loop(elapsed_tick, delta, frame_no, NULL);
        elapsed_tick = 0.f;
    }
    if (after) after(delta,delta,frame_no,NULL);
    if (paint) paint(xplm_Phase_Window, 0, NULL);
}
/* Isolate the after-flight callback from camera AGL and worker grid probes. */
XPLM_API int fake_protect(int frames) {
    int start=probe_calls;
    if (!after) return -1;
    for (int i=0; i<frames; ++i) {
        int before=probe_calls;
        after(1.f/60,1.f/60,++frame_no,NULL);
        if (probe_calls-before>1) ++errors;
    }
    return probe_calls-start;
}
XPLM_API const char *fake_path(void) { return path; }
XPLM_API int fake_read(int key) {
    int fields[] = {loads, objects, instances, positions, peak, errors, !!callback+waiting,
                    credits, probes, drops, shifts, fallback_count};
    return fields[key];
}
/* Loaded objects that the plugin has not given back yet. */
static unsigned char held[65536], sunk[65536];
XPLM_API int fake_held(int number) { return number > 0 && number < 65536 && held[number]; }
static int hidden;
XPLM_API int fake_hidden(void) { return hidden; }
XPLM_API void fake_finish(int result) {
    if (!callback) { ++errors; return; }
    XPLMObjectLoaded_f cb = callback;
    void *ctx = context;
    int number = head_id;
    callback = NULL;
    if (waiting) {
        strcpy(path, queue[0].path); callback = queue[0].cb; context = queue[0].ctx; head_id = queue[0].id;
        memmove(queue, queue+1, --waiting*sizeof(queue[0]));
    }
    refused = result == 2;
    if (result) ++objects;
    if (number < 65536) held[number] = !!result;
    cb(result ? (XPLMObjectRef)(uintptr_t)number : NULL, ctx);
}
void XPLMGetSystemPath(char value[512]) { check(); strcpy(value, root); }
void XPLMGetVersions(int *sim, int *sdk, XPLMHostApplicationID *app) {
    check(); *sim = 12400; *sdk = 420; *app = xplm_Host_XPlane;
}
void XPLMEnableFeature(const char *name, int value) { check(); }
XPLM_API void fake_supports_shift(int value) { supports_shift = value; }
static void set_shift(XPLMInstanceRef instance) {
    check();
    if (!instance) ++errors;
    ++shifts;
}
void *XPLMFindSymbol(const char *name) {
    check();
    if (supports_shift && !strcmp(name, "XPLMInstanceSetAutoShift")) return (void *)set_shift;
    return NULL;
}
void XPLMReadCameraPosition(XPLMCameraPosition_t *value) {
    check();
    if (flying) {
        double x, y, z;
        to_local(flight[C_LAT], flight[C_LON], flight[C_MSL], &x, &y, &z);
        *value = (XPLMCameraPosition_t){.x=x, .y=y, .z=z, .heading=flight[C_HEADING],
                                      .pitch=flight[C_PITCH], .roll=flight[C_ROLL], .zoom=flight[C_ZOOM]};
        return;
    }
    *value = (XPLMCameraPosition_t){.x=axes[1]*(agl+15), .y=axes[4]*(agl+15),
                                    .z=axes[7]*(agl+15), .pitch=-12, .heading=yaw, .zoom=1};
}
/* -1 simulates a simulator with no loading marker, 1 an in-progress load. */
static int scenery_state;
static const char scenery_ref[] = "sim/graphics/scenery/async_scenery_load_in_progress";
XPLM_API void fake_scenery_state(int state) { scenery_state = state; }
XPLM_API void fake_parked(int state) { parked = state; }
XPLM_API int fake_refreshes(void) { return refreshes; }

void XPLMReloadScenery(void) {
    check();
    if (paused || replay || parked != 1 || scenery_state || fabsf(speed) >= .35f || callback) ++errors;
    ++refreshes;
}

XPLMDataRef XPLMFindDataRef(const char *key) {
    check();
    if (!strcmp(key, scenery_ref) && scenery_state < 0) return NULL;
    if ((view_flags&64) && strstr(key,"dome_offset")) return NULL;
    if ((view_flags&128) && strstr(key,"sun_pitch")) return NULL;
    return (XPLMDataRef)key;
}
int XPLMGetDatai(XPLMDataRef ref) {
    check();
    const char *s = (const char *)ref;
    if (!strcmp(s,"sim/graphics/VR/enabled")) return view_flags&4;
    if (!strcmp(s,"sim/graphics/settings/non_proportional_vertical_FOV")) return view_flags&8;
    if (!strcmp(s, "sim/time/paused")) return paused;
    if (!strcmp(s, "sim/time/is_in_replay")) return replay;
    if (!strcmp(s, scenery_ref)) return scenery_state;
    if (!strcmp(s, "sim/flightmodel/failures/onground_any")) return parked;
    ++errors;
    return 0;
}
double XPLMGetDatad(XPLMDataRef ref) {
    check();
    const char *s = (const char *)ref;
    if (flying) {
        if (strstr(s, "latitude")) return flight[A_LAT];
        if (strstr(s, "longitude")) return flight[A_LON];
        if (strstr(s, "elevation")) return flight[A_MSL];
        errors++;
        return 0;
    }
    if (strstr(s, "latitude")) return lat;
    if (strstr(s, "longitude")) return lon;
    return agl+15;
}
float XPLMGetDataf(XPLMDataRef ref) {
    check();
    const char *s = (const char *)ref;
    if (flying) {
        if (strstr(s, "lat_ref")) return origin_lat;
        if (strstr(s, "lon_ref")) return origin_lon;
        if (strstr(s, "total_running_time_sec")) return flight[CLOCK];
        if (strstr(s, "field_of_view_deg")) return flight[FOV];
        /* A shifted view keeps the whole scene for the lab's pictures. */
        if (strstr(s, "/view/field_of_view_") || strstr(s, "/view/dome_offset_")) return 1.f;
        if (strstr(s, "y_agl")) return flight[A_AGL];
        if (strstr(s, "groundspeed")) return flight[A_SPEED];
        if (strstr(s, "hpath")) return flight[A_TRACK];
        if (!strcmp(s, "sim/flightmodel/position/phi")) return flight[BANK];
        if (!strcmp(s, "sim/flightmodel/position/theta")) return flight[PITCH];
        if (!strcmp(s, "sim/time/gpu_time_per_frame_sec_approx")) return 0.f;
        errors++;
        return 0;
    }
    if (strstr(s, "lat_ref")) return reference;
    if (strstr(s, "time")) return seconds;
    if (!strcmp(s,"sim/graphics/view/field_of_view_deg")) return 70;
    if (!strcmp(s,"sim/graphics/view/vertical_field_of_view_deg")) return 43.;
    if (!strcmp(s,"sim/graphics/view/field_of_view_horizontal_ratio")) return (view_flags&16)?1.f:0.f;
    if (!strcmp(s,"sim/graphics/scenery/sun_pitch_degrees")) return sun_pitch;
    if (!strcmp(s,"sim/graphics/scenery/sun_heading_degrees")) return sun_heading;
    if (strstr(s, "y_agl")) return agl;
    if (strstr(s, "groundspeed")) return speed;
    if (strstr(s, "hpath")) return yaw;
    return 0;
}
int XPLMGetDatavf(XPLMDataRef ref, float values[], int offset, int limit) {
    check();
    if (!flying || strcmp((const char *)ref, "sim/graphics/view/projection_matrix_3d")) return 0;
    if (!values) return 16;
    if (offset != 0 || limit < 16) return 0;
    memset(values, 0, 16*sizeof(float));
    if (flight[LENS_SX] > 0. && flight[LENS_SY] > 0.) {
        values[0] = flight[LENS_SX]; values[5] = flight[LENS_SY];
        values[8] = flight[LENS_DX]; values[9] = flight[LENS_DY];
    } else {
        values[0] = flight[C_ZOOM]/tan(flight[FOV]*rad*.5);
        values[5] = values[0]*flight[WIDTH]/flight[HEIGHT];
    }
    values[11] = -1;
    return 16;
}
int XPLMRegisterDrawCallback(XPLMDrawCallback_f cb, XPLMDrawingPhase phase, int before, void *ref) {
    check(); paint = cb; return 1;
}
int XPLMUnregisterDrawCallback(XPLMDrawCallback_f cb, XPLMDrawingPhase phase, int before, void *ref) {
    check(); paint = NULL; return 1;
}
void XPLMDrawTranslucentDarkBox(int l, int t, int r, int b) { check(); }
void XPLMDrawString(float rgb[3], int x, int y, const char *s, int *w, XPLMFontID font) {
    check(); credits++;
}
void XPLMGetScreenSize(int *w, int *h) { check(); *w = flying ? (int)flight[WIDTH] : 1920; *h = flying ? (int)flight[HEIGHT] : 1080; }
void XPLMWorldToLocal(double a, double b, double alt, double *x, double *y, double *z) {
    check();
    if (flying) { to_local(a,b,alt,x,y,z); return; }
    const double east = (b-lon)*84000, south = (lat-a)*111195;
    *x = axes[0]*east + axes[1]*alt + axes[2]*south;
    *y = axes[3]*east + axes[4]*alt + axes[5]*south;
    *z = axes[6]*east + axes[7]*alt + axes[8]*south;
}
void XPLMLocalToWorld(double x, double y, double z, double *a, double *b, double *alt) {
    check();
    if (flying) { to_world(x,y,z,a,b,alt); return; }
    *b = (axes[0]*x + axes[3]*y + axes[6]*z)/84000+lon;
    *alt = axes[1]*x + axes[4]*y + axes[7]*z;
    *a = lat-(axes[2]*x + axes[5]*y + axes[8]*z)/111195;
}
XPLMInstanceRef XPLMCreateInstance(XPLMObjectRef obj, const char *refs[]) {
    check(); if (!obj || !refs || *refs || objects < 1) errors++;
    if (refused) { refused = 0; return NULL; }
    if (++instances > peak) peak = instances;
    return (XPLMInstanceRef)obj;
}
void XPLMDestroyInstance(XPLMInstanceRef instance) {
    check(); if (!instance || --instances < 0) errors++;
    int id = (int)(uintptr_t)instance;
    if (id < 65536 && sunk[id]) { sunk[id] = held[id] = 0; --hidden; }
    else forget_pose(id);
    drops++;
}
void XPLMInstanceSetPosition(XPLMInstanceRef instance, const XPLMDrawInfo_t *draw, const float data[]) {
    check();
    if (!instance || draw->structSize != sizeof(*draw) ||
        !isfinite(draw->x) || !isfinite(draw->y) || !isfinite(draw->z)) errors++;
    int id = (int)(uintptr_t)instance;
    /* The plugin keeps a successor far below the terrain at first. */
    if (id < 65536) {
        /* Outside a flight the ground is at 15 m or a little above. */
        double msl = axes[1]*draw->x + axes[4]*draw->y + axes[7]*draw->z;
        int below = flying ? below_ground(draw) : msl < -300.;
        hidden += below-sunk[id];
        held[id] = sunk[id] = (unsigned char)below;
    }
    if (id >= 65536 || !sunk[id]) remember_pose(id, draw);
    placed = *draw;
    positions++;
}
void XPLMRegisterFlightLoopCallback(XPLMFlightLoop_f f, float interval, void *ref) {
    check(); loop = f; next_tick = interval; elapsed_tick = 0;
}
void XPLMUnregisterFlightLoopCallback(XPLMFlightLoop_f f, void *ref) {
    check(); loop = NULL;
}
XPLMProbeRef XPLMCreateProbe(XPLMProbeType type) { check(); return (XPLMProbeRef)root; }
void XPLMDestroyProbe(XPLMProbeRef p) { check(); }
XPLMProbeResult XPLMProbeTerrainXYZ(XPLMProbeRef p, float x, float y, float z, XPLMProbeInfo_t *info) {
    check();
    ++probe_calls;
    if (probe_cost) {
        int64_t from = host_counter();
        while (host_counter()-from < probe_cost) {}
    }
    if (terrain_miss) return xplm_ProbeMissed;
    probes++;
    if (flying) return flight_probe(x,y,z,info);
    info->locationX = x; info->locationY = 15; info->locationZ = z;
    if (dem_set) {
        int row = (int)round(7 + 14*(base_lat-(lat-z/111195))/span_lat);
        int col = (int)round(7 + 14*((lon+x/84000)-base_lon)/span_lon);
        if (row >= 0 && row < 15 && col >= 0 && col < 15)
            info->locationY = dem[15*row+col];
    }
    info->is_wet = !!water;
    return xplm_ProbeHitTerrain;
}
void XPLMLoadObjectAsync(const char *file, XPLMObjectLoaded_f cb, void *ref) {
    check(); if (waiting >= 32 || strlen(file) >= sizeof(path)) { errors++; return; }
    loads++;
    if (callback) {
        strcpy(queue[waiting].path, file); queue[waiting].cb = cb; queue[waiting].ctx = ref; queue[waiting++].id = loads;
        return;
    }
    strcpy(path, file);
    callback = cb; context = ref; head_id = loads;
}
void XPLMUnloadObject(XPLMObjectRef obj) {
    check(); if (!obj || --objects < 0) errors++;
    if ((uintptr_t)obj < 65536) held[(uintptr_t)obj] = sunk[(uintptr_t)obj];
}
