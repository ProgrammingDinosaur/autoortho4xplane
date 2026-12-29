/* Camera safety checks for the scenery host. Only called from SDK
   callbacks. SDK data references are resolved once per enable. */
#ifndef AO_VISIBILITY_H
#define AO_VISIBILITY_H
#include "front.h"

/* Observe changes before X-Plane acts on them. The camera position available
   in a flight loop is the one drawn last frame, even after flight physics. */
#define REQUIRED_COMMANDS 9
static const char *const views[] = {
    /* These have existed throughout the supported X-Plane versions. */
    "sim/view/3d_cockpit_cmnd_look",
    "sim/view/forward_with_nothing",
    "sim/view/back",
    "sim/view/chase",
    "sim/view/circle",
    "sim/view/left_90",
    "sim/view/right_90",
    "sim/general/hat_switch_left",
    "sim/general/hat_switch_right",
    /* Optional commands vary by version and installed hardware. */
    "sim/view/ai_controls_views",
    "sim/view/free_camera",
    "sim/view/default_view",
    "sim/view/forward_with_2d_panel",
    "sim/view/forward_with_hud",
    "sim/view/linear_spot",
    "sim/view/still_spot",
    "sim/view/runway",
    "sim/view/tower",
    "sim/view/ridealong",
    "sim/view/track_weapon",
    "sim/view/wingman",
    "sim/view/3d_cockpit_toggle",
    "sim/view/lock_geo",
    "sim/view/cinema_verite",
    "sim/view/g_loaded_camera",
    "sim/view/g_loaded_camera_suspend",
    "sim/view/3d_path_toggle",
    "sim/view/glance_left",
    "sim/view/glance_right",
    "sim/view/up_left",
    "sim/view/up_right",
    "sim/view/straight_up",
    "sim/view/straight_down",
    "sim/view/left_45",
    "sim/view/right_45",
    "sim/view/left_135",
    "sim/view/right_135",
    "sim/view/rot_cockpit_left_45",
    "sim/view/rot_cockpit_right_45",
    "sim/view/rot_cockpit_up_30",
    "sim/view/rot_cockpit_down_30",
    "sim/view/track-ir_toggle",
    "sim/view/tobii_eyetracker_toggle",
    "sim/general/hat_switch_up",
    "sim/general/hat_switch_down",
    "sim/general/hat_switch_up_left",
    "sim/general/hat_switch_up_right",
    "sim/general/hat_switch_down_left",
    "sim/general/hat_switch_down_right",
    "sim/replay/replay_toggle",
    "sim/replay/replay_off",
    "sim/replay/rep_begin",
    "sim/replay/rep_end",
    "sim/map/show_current",
    "sim/map/show_low_enroute",
    "sim/map/show_high_enroute",
    "sim/map/show_sectional",
};
#define VIEW_COMMANDS (sizeof views/sizeof views[0]+20)
static XPLMCommandRef view_commands[VIEW_COMMANDS];
static uint64_t no_hide_until, last_command;
static int change_camera(XPLMCommandRef cmd, XPLMCommandPhase phase, void *context) {
    (void)cmd;
    (void)phase;
    (void)context;
    /* Includes the release of a temporary look. Never consume the command. */
    last_command=host_ms();
    no_hide_until=last_command+250;
    return 1;
}

static int watch_camera(int enable) {
    int complete=1;
    const unsigned names=sizeof views/sizeof views[0];
    for (unsigned i=0;i<VIEW_COMMANDS;i++) {
        if (enable) {
            char quick[48];
            if (i>=names) snprintf(quick,sizeof quick,"sim/view/quick_look_%u",i-names);
            view_commands[i]=XPLMFindCommand(i<names?views[i]:quick);
            if (view_commands[i]) XPLMRegisterCommandHandler(view_commands[i],change_camera,1,NULL);
            else if (i<REQUIRED_COMMANDS) complete=0;
        } else if (view_commands[i]) {
            XPLMUnregisterCommandHandler(view_commands[i],change_camera,1,NULL);
            view_commands[i]=NULL;
        }
    }
    return complete;
}

enum { VR, STRETCH, V_OFFSET, H_OFFSET, R_OFFSET, H_SHIFT, V_SHIFT, DOME_H, DOME_P,
       SUN_YAW, SUN_UP, VIEW_REFS };
static XPLMDataRef optics[VIEW_REFS];
enum ViewReason {
    VIEW_ON, NO_COMMAND, NO_REFERENCE, VR_ON, MULTIPLE, SHIFTED,
    ADDON, REPLAYING, RELOCATING, CAMERA_MOVE, CAMERA_COMMAND, UNKNOWN_VIEW, REASONS
};
static enum ViewReason configured;
static const char *const reason_text[REASONS]={
    "on", "off, required command unavailable", "off, missing camera or sun data",
    "off, VR", "off, multiple simulator windows", "off, shifted or stretched",
    "off, another plugin controls the camera", "off, paused or in replay",
    "off, scenery changing", "off, rapid camera motion", "off, view command",
    "off, unknown camera"
};
static struct {
    unsigned frames[REASONS], with_hidden, peak;
    int last, candidate;
    uint64_t since;
} observation;
static void report_view(enum ViewReason reason) {
    char line[144];
    snprintf(line,sizeof line,"AutoOrtho Photo views: %s\n",reason_text[reason]);
    XPLMDebugString(line);
    observation.last=(int)reason;
}

static void observe_view(enum ViewReason reason, unsigned hidden, uint64_t now) {
    ++observation.frames[reason];
    observation.with_hidden+=hidden!=0;
    if (hidden>observation.peak) observation.peak=hidden;
    if (observation.candidate!=(int)reason) {
        observation.candidate=(int)reason;
        observation.since=now;
    } else if (observation.last!=(int)reason && now-observation.since>=2000) {
        report_view(reason);
    }
}

static void view_summary(void) {
    char line[512];
    unsigned *f=observation.frames;
    unsigned total=0;
    for (int i=0;i<REASONS;++i) total+=f[i];
    if (!total) return;
    snprintf(line,sizeof line,"AutoOrtho Photo view frames: on=%u hidden=%u peak=%u missing=%u vr=%u "
             "multi=%u offset=%u addon=%u replay_pause=%u relocate=%u move=%u command=%u unknown=%u\n",
             f[VIEW_ON],observation.with_hidden,observation.peak,f[NO_REFERENCE]+f[NO_COMMAND],f[VR_ON],
             f[MULTIPLE],f[SHIFTED],f[ADDON],f[REPLAYING],f[RELOCATING],f[CAMERA_MOVE],
             f[CAMERA_COMMAND],f[UNKNOWN_VIEW]);
    XPLMDebugString(line);
}
static XPLMFlightLoopID view_loop;
static XPLMProbeRef shadow_probe;
static struct {
    unsigned next, misses;
    int begun;
    double x, z, low;          /* current pass */
    double last_x, last_z, floor; /* last complete pass */
    double lat, lon, alt;         /* the same in the world */
    int complete;
} terrain;

static void reset_terrain(void) {
    terrain.begun=terrain.complete=0;
}

/* The last floor still holds in the new local axes, but they can tilt by
   300 m over 18 km. Allow for that until the next pass is complete. */
static void shift_terrain(void) {
    terrain.begun=0;
    if (!terrain.complete) return;
    XPLMWorldToLocal(terrain.lat,terrain.lon,terrain.alt,
                     &terrain.last_x,&terrain.floor,&terrain.last_z);
    terrain.floor-=400.;
}

static int far_from(const XPLMCameraPosition_t *c, double x, double z) {
    return !(fabs(c->x-x)<=2000. && fabs(c->z-z)<=2000.);
}

/* A 350 m drop carries a shadow 4 km at 5 degrees. Cover a 12 km
   district plus that reach and 2 km of camera travel in any direction.
   Keep 1 km spacing near the eye, up to 4 km on the outskirts. This
   samples broad valleys, not every ravine or distant receiver. */
static double shadow_floor(const XPLMCameraPosition_t *c, double bottom) {
    static const int km[]={-18,-14,-10,-6,-3,-1,0,1,3,6,10,14,18};
    enum { side=sizeof km/sizeof km[0] };
    if (!shadow_probe || !isfinite(bottom)) return -INFINITY;
    if (!terrain.begun || far_from(c,terrain.x,terrain.z)) {
        terrain.begun=1;
        terrain.next=terrain.misses=0;
        terrain.x=c->x;
        terrain.z=c->z;
        terrain.low=INFINITY;
    }
    unsigned i=terrain.next;
    float x=(float)(terrain.x+1000*km[i%side]);
    float z=(float)(terrain.z+1000*km[i/side]);
    XPLMProbeInfo_t hit={0};
    hit.structSize=sizeof hit;
    /* Ask again in the next frame after a miss, but not for ever. Some points
       never have ground, and nothing receives a shadow there. The last pass
       stays valid: showing every model for a moment costs a visible stutter. */
    if (XPLMProbeTerrainXYZ(shadow_probe,x,12000.f,z,&hit)==xplm_ProbeHitTerrain &&
        isfinite(hit.locationY)) {
        /* Boxes and hits already share local Y. Lower the estimate immediately,
           but never raise it on the evidence of an incomplete pass. */
        terrain.low=fmin(terrain.low,hit.locationY);
        ++terrain.next;
    } else if (++terrain.misses>60) ++terrain.next;
    if (terrain.next==side*side) terrain.begun=0;
    if (!terrain.begun && isfinite(terrain.low)) {
        terrain.complete=1;
        terrain.floor=terrain.low;
        terrain.last_x=terrain.x;
        terrain.last_z=terrain.z;
        XPLMLocalToWorld(terrain.x,terrain.low,terrain.z,&terrain.lat,&terrain.lon,&terrain.alt);
    }
    if (!terrain.complete || far_from(c,terrain.last_x,terrain.last_z))
        return -INFINITY;
    return fmin(bottom,fmin(terrain.floor,terrain.low))-100.;
}

static void view_guard(int enable) {
    static const char *const names[VIEW_REFS]={
        "sim/graphics/VR/enabled",
        "sim/graphics/settings/non_proportional_vertical_FOV",
        "sim/graphics/view/field_of_view_vertical_deg",
        "sim/graphics/view/field_of_view_horizontal_deg",
        "sim/graphics/view/field_of_view_roll_deg",
        "sim/graphics/view/field_of_view_horizontal_ratio",
        "sim/graphics/view/field_of_view_vertical_ratio",
        "sim/graphics/view/dome_offset_heading",
        "sim/graphics/view/dome_offset_pitch",
        "sim/graphics/scenery/sun_heading_degrees",
        "sim/graphics/scenery/sun_pitch_degrees"
    };
    configured=watch_camera(enable)?VIEW_ON:NO_COMMAND;
    if (!enable) {
        if (shadow_probe) XPLMDestroyProbe(shadow_probe);
        shadow_probe=NULL;
        view_summary();
        return;
    }
    shadow_probe=XPLMCreateProbe(xplm_ProbeY);
    memset(&observation,0,sizeof observation);
    for (int i=0;i<VIEW_REFS;i++) {
        optics[i]=XPLMFindDataRef(names[i]);
        /* Dome offsets are absent on some versions. If present, respect
           them in addition to the regular rotation and shift controls. */
        if (!optics[i] && i!=DOME_H && i!=DOME_P) configured=NO_REFERENCE;
    }
    last_command=0;
    no_hide_until=host_ms()+250;
    report_view(configured);
}

static void count_views(int monitor, int l, int t, int r, int b, void *context) {
    (void)monitor; (void)l; (void)t; (void)r; (void)b;
    ++*(int *)context;
}

static enum ViewReason view_mode(void) {
    if (configured!=VIEW_ON) return configured;
    if (XPLMGetDatai(optics[VR])) return VR_ON;
    if (XPLMGetDatai(optics[STRETCH])) return SHIFTED;
    for (int i=V_OFFSET;i<=DOME_P;i++)
        if (optics[i] && XPLMGetDataf(optics[i])!=0.f) return SHIFTED;
    /* Only full-screen windows are counted. A single windowed view reports 0. */
    int windows=0;
    XPLMGetAllMonitorBoundsGlobal(count_views,&windows);
    if (windows>1) return MULTIPLE;
    return XPLMIsCameraBeingControlled(NULL)?ADDON:VIEW_ON;
}

/* Give quick pans and unannounced position changes the entire scene.
   Stop comparing consecutive frames after a long pause. */
static int camera_steady(const XPLMCameraPosition_t *c, double dt, uint64_t now) {
    static XPLMCameraPosition_t previous;
    if (!(dt>0. && dt<=.2) ||
        fabs(remainder(c->heading-previous.heading,360.))>=60.*dt ||
        fabs(c->pitch-previous.pitch)>=60.*dt ||
        fabs(remainder(c->roll-previous.roll,360.))>=60.*dt ||
        fabs(c->zoom-previous.zoom)>.1 || fabs(c->y-previous.y)>100. ||
        hypot(c->x-previous.x,c->z-previous.z)>100.) {
        no_hide_until=now+250;
    }
    previous=*c;
    return now>=no_hide_until;
}
#endif
