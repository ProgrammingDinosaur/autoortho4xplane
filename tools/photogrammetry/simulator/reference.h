/* Optional calibration build only. The normal .xpl has no recorder.
   Fixed buffers, main thread only. No file operations in flight or draw callbacks.
   The little-endian layout is paired with reference.py. */
#define LAB_FRAMES 108000 /* 30 minutes at 60 callbacks/second */
#define LAB_EVENTS 65536

#pragma pack(push, 1)
typedef struct {
    char magic[8];
    uint32_t frame_size, event_size, frames, events, full;
} LabHeader;
typedef struct {
    double t, clock, lat, lon, alt, cam_lat, cam_lon, cam_alt;
    float dt, agl, speed, track, bank, pitch, yaw, tilt, roll, fov, zoom;
    float gpu, sx, sy, dx, dy;
    float camera_x, camera_y, camera_z, origin_lat, origin_lon;
    uint32_t flags, width, height, active, pending, placements, load_ms, epoch;
} LabFrame;
typedef struct {
    double at;
    uint32_t frame, action;
    uint64_t key;
    unsigned char asset[16];
    float x, y, z, heading, pitch, roll;
} LabEvent;
#pragma pack(pop)

static LabHeader lab;
static LabFrame *lab_frames;
static LabEvent *lab_events;
static XPLMDataRef lab_bank, lab_pitch, lab_gpu, lab_projection;
#ifdef _WIN32
static HANDLE lab_file = INVALID_HANDLE_VALUE;
#else
static FILE *lab_file;
#endif
static int64_t lab_start;
static int lab_draw;

static double lab_seconds(int64_t now) {
    return (double)(now-lab_start)/frequency;
}

static void lab_open(void) {
    if (!lat_ref || !lon_ref || !elevation_ref || !agl_ref ||
        !speed_ref || !track_ref || !seconds_ref || !fov_ref) return;
#ifdef _WIN32
    wchar_t dir[1024], path[1200];
    DWORD n = GetEnvironmentVariableW(L"AO_PHOTO_REFERENCE_DIR", dir, 1024);
    if (!n || n >= 1024) return;
    if (swprintf(path, 1200, L"%ls\\flight-%lu-%lld.aoref", dir,
                 (unsigned long)GetCurrentProcessId(), (long long)host_counter()) < 0) return;
#else
    const char *dir = getenv("AO_PHOTO_REFERENCE_DIR");
    char path[1200];
    if (!dir || !*dir || strlen(dir) >= 1024) return;
    snprintf(path, sizeof(path), "%s/flight-%d-%lld.aoref", dir, (int)getpid(), (long long)host_counter());
#endif
    lab_frames = calloc(LAB_FRAMES, sizeof(LabFrame));
    lab_events = calloc(LAB_EVENTS, sizeof(LabEvent));
#ifdef _WIN32
    if (lab_frames && lab_events)
        lab_file = CreateFileW(path, GENERIC_WRITE, 0, NULL, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, NULL);
    if (lab_file == INVALID_HANDLE_VALUE) {
#else
    if (lab_frames && lab_events) lab_file = fopen(path, "wbx");
    if (!lab_file) {
#endif
        free(lab_frames); free(lab_events);
        lab_frames = NULL; lab_events = NULL;
        return;
    }
    lab = (LabHeader){{'A','O','L','A','B','0','0','2'}, sizeof(LabFrame), sizeof(LabEvent), 0, 0, 0};
    lab_start = 0;
    lab_draw = 0;
    lab_bank = XPLMFindDataRef("sim/flightmodel/position/phi");
    lab_pitch = XPLMFindDataRef("sim/flightmodel/position/theta");
    lab_gpu = XPLMFindDataRef("sim/time/gpu_time_per_frame_sec_approx");
    lab_projection = XPLMFindDataRef("sim/graphics/view/projection_matrix_3d");
}

static void lab_close(void) {
    if (!lab_frames) return;
#ifdef _WIN32
    DWORD written;
    WriteFile(lab_file, &lab, sizeof(lab), &written, NULL);
    WriteFile(lab_file, lab_frames, lab.frames*sizeof(LabFrame), &written, NULL);
    WriteFile(lab_file, lab_events, lab.events*sizeof(LabEvent), &written, NULL);
    CloseHandle(lab_file);
    lab_file = INVALID_HANDLE_VALUE;
#else
    fwrite(&lab, sizeof(lab), 1, lab_file);
    fwrite(lab_frames, sizeof(LabFrame), lab.frames, lab_file);
    fwrite(lab_events, sizeof(LabEvent), lab.events, lab_file);
    fclose(lab_file);
    lab_file = NULL;
#endif
    free(lab_frames); free(lab_events);
    lab_frames = NULL; lab_events = NULL;
}

/* Order events by the next callback in which the change is visible. */
static void lab_event(unsigned action, const Row *r, const XPLMDrawInfo_t *p) {
    if (!lab_frames || lab.full) return;
    if (lab.events >= LAB_EVENTS) { lab.full = 1; return; }
    LabEvent *e = &lab_events[lab.events++];
    e->at = lab_start ? lab_seconds(host_counter()) : 0.;
    e->frame = lab.frames;
    e->action = action;
    e->key = r->key;
    memcpy(e->asset, r->asset, 16);
    if (p) {
        e->x = p->x; e->y = p->y; e->z = p->z;
        e->heading = p->heading; e->pitch = p->pitch; e->roll = p->roll;
    }
}

static void lab_frame(int64_t start, float dt) {
    lab_draw = 0;
    if (!lab_frames || lab.full || (!valid_camera && !lab.frames)) return;
    if (lab.frames >= LAB_FRAMES) { lab.full = 1; return; }
    if (!lab_start) lab_start = start;
    LabFrame *f = &lab_frames[lab.frames++];
    f->t = lab_seconds(start);
    f->dt = dt;
    f->clock = XPLMGetDataf(seconds_ref);
    f->lat = XPLMGetDatad(lat_ref); f->lon = XPLMGetDatad(lon_ref);
    f->alt = XPLMGetDatad(elevation_ref);
    f->agl = XPLMGetDataf(agl_ref); f->speed = XPLMGetDataf(speed_ref);
    f->track = XPLMGetDataf(track_ref);
    f->bank = lab_bank ? XPLMGetDataf(lab_bank) : 0;
    f->pitch = lab_pitch ? XPLMGetDataf(lab_pitch) : 0;
    f->flags = paused | (replay<<1) | (!valid_camera<<4);
    f->cam_lat = cam_lat; f->cam_lon = cam_lon; f->cam_alt = cam_alt;
    f->yaw = camera.heading; f->tilt = camera.pitch; f->roll = camera.roll;
    f->fov = XPLMGetDataf(fov_ref); f->zoom = camera.zoom;
    f->camera_x = camera.x; f->camera_y = camera.y; f->camera_z = camera.z;
    f->origin_lat = origin_lat ? XPLMGetDataf(origin_lat) : 0;
    f->origin_lon = origin_lon ? XPLMGetDataf(origin_lon) : 0;
    f->gpu = lab_gpu ? XPLMGetDataf(lab_gpu) : 0.f;
    int w, h;
    XPLMGetScreenSize(&w, &h);
    f->width = w; f->height = h;
    f->active = count; f->pending = pending;
    f->placements = metrics.placements; f->load_ms = metrics.last_load_ms;
    f->epoch = epoch;
    lab_draw = 1;
}

static void lab_draw_info(void) {
    if (!lab_draw || !lab_projection || !lab_frames) return;
    lab_draw = 0;
    float p[16];
    /* Only the perspective scales and lens offsets are portable across depth conventions. */
    if (XPLMGetDatavf(lab_projection, p, 0, 16) == 16 && fabsf(p[11]+1.f)<.001f &&
            p[0]>0.f && p[5]>0.f && fabsf(p[15])<.001f) {
        LabFrame *f = &lab_frames[lab.frames-1];
        f->sx = p[0]; f->sy = p[5]; f->dx = p[8]; f->dy = p[9];
    }
}
