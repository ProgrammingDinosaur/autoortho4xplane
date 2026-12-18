/* Windows-only SDK surrogate for testing the shipping .xpl in a private process.
   Never copy this test DLL to X-Plane or to a distribution. */
#include <windows.h>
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
static int paused, replay, water, terrain_miss;
static int dem_set;
static double base_lat, base_lon, span_lat, span_lon;
static float dem[225];
static int loads, objects, instances, positions, peak, errors, credits, refused, probes, drops;
static DWORD main_thread;
static void check(void) {
    if (GetCurrentThreadId() != main_thread) ++errors;
}

XPLM_API void fake_init(const char *directory) {
    main_thread = GetCurrentThreadId();
    strcpy(root, directory);
    loads = objects = instances = positions = peak = errors = credits = refused = probes = drops = 0;
    seconds = 0;
    callback = NULL;
    water = terrain_miss = dem_set = 0;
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
    loop(delta, delta, 1, NULL);
    if (paint) paint(xplm_Phase_Window, 0, NULL);
}
XPLM_API const char *fake_path(void) { return path; }
XPLM_API int fake_read(int key) {
    int fields[] = {loads, objects, instances, positions, peak, errors, !!callback,
                    credits, probes, drops};
    return fields[key];
}
XPLM_API void fake_finish(int result) {
    if (!callback) { ++errors; return; }
    XPLMObjectLoaded_f cb = callback;
    callback = NULL;
    refused = result == 2;
    if (result) ++objects;
    cb(result ? (XPLMObjectRef)(uintptr_t)loads : NULL, context);
}
void XPLMGetSystemPath(char value[512]) { check(); strcpy(value, root); }
void XPLMGetVersions(int *sim, int *sdk, XPLMHostApplicationID *app) {
    check(); *sim = 12400; *sdk = 420; *app = xplm_Host_XPlane;
}
void XPLMEnableFeature(const char *name, int value) { check(); }
void *XPLMFindSymbol(const char *name) { check(); return NULL; }
void XPLMReadCameraPosition(XPLMCameraPosition_t *value) {
    check();
    *value = (XPLMCameraPosition_t){.y=agl+15, .pitch=-12, .heading=yaw, .zoom=1};
}
XPLMDataRef XPLMFindDataRef(const char *key) { check(); return (XPLMDataRef)key; }
int XPLMGetDatai(XPLMDataRef ref) {
    check();
    return strstr((const char *)ref, "paused") ? paused : replay;
}
double XPLMGetDatad(XPLMDataRef ref) {
    check();
    const char *s = (const char *)ref;
    if (strstr(s, "latitude")) return lat;
    if (strstr(s, "longitude")) return lon;
    return agl+15;
}
float XPLMGetDataf(XPLMDataRef ref) {
    check();
    const char *s = (const char *)ref;
    if (strstr(s, "time")) return seconds;
    if (strstr(s, "field_of_view")) return 70;
    if (strstr(s, "y_agl")) return agl;
    if (strstr(s, "groundspeed")) return speed;
    if (strstr(s, "hpath")) return yaw;
    return 0;
}
int XPLMRegisterDrawCallback(XPLMDrawCallback_f cb, XPLMDrawingPhase phase, int before, void *ref) {
    check(); paint = cb; return 1;
}
int XPLMUnregisterDrawCallback(XPLMDrawCallback_f cb, XPLMDrawingPhase phase, int before, void *ref) {
    check(); paint = NULL; return 1;
}
void XPLMDrawTranslucentDarkBox(int l, int t, int r, int b) { check(); }
void XPLMDrawString(float rgb[3], int x, int y, const char *s, int *w, XPLMFontID font) {
    check(); if (strstr(s, "Google Earth")) credits++;
}
void XPLMGetScreenSize(int *w, int *h) { check(); *w = 1920; *h = 1080; }
void XPLMWorldToLocal(double a, double b, double alt, double *x, double *y, double *z) {
    check(); *x = (b-lon)*84000; *y = alt; *z = (lat-a)*111195;
}
void XPLMLocalToWorld(double x, double y, double z, double *a, double *b, double *alt) {
    check(); *b = x/84000+lon; *alt = y; *a = lat-z/111195;
}
XPLMInstanceRef XPLMCreateInstance(XPLMObjectRef obj, const char *refs[]) {
    check(); if (!obj || !refs || *refs || objects < 1) errors++;
    if (refused) { refused = 0; return NULL; }
    if (++instances > peak) peak = instances;
    return (XPLMInstanceRef)obj;
}
void XPLMDestroyInstance(XPLMInstanceRef instance) {
    check(); if (!instance || --instances < 0) errors++;
    drops++;
}
void XPLMInstanceSetPosition(XPLMInstanceRef instance, const XPLMDrawInfo_t *draw, const float data[]) {
    check();
    if (!instance || draw->structSize != sizeof(*draw) ||
        !isfinite(draw->x) || !isfinite(draw->y) || !isfinite(draw->z)) errors++;
    positions++;
}
void XPLMRegisterFlightLoopCallback(XPLMFlightLoop_f f, float interval, void *ref) {
    check(); loop = f;
}
void XPLMUnregisterFlightLoopCallback(XPLMFlightLoop_f f, void *ref) {
    check(); loop = NULL;
}
XPLMProbeRef XPLMCreateProbe(XPLMProbeType type) { check(); return (XPLMProbeRef)root; }
void XPLMDestroyProbe(XPLMProbeRef p) { check(); }
XPLMProbeResult XPLMProbeTerrainXYZ(XPLMProbeRef p, float x, float y, float z, XPLMProbeInfo_t *info) {
    check(); if (terrain_miss) return xplm_ProbeMissed;
    probes++;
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
    check(); if (callback || strlen(file) >= sizeof(path)) { errors++; return; }
    strcpy(path, file);
    callback = cb; context = ref;
    loads++;
}
void XPLMUnloadObject(XPLMObjectRef obj) {
    check(); if (!obj || --objects < 0) errors++;
}
