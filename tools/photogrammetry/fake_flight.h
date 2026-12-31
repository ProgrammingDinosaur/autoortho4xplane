/* Extra state for the interactive SDK host only. No simulator DLL exports
   are patched. XPLM callbacks still run on the host's main thread. */
enum { A_LAT, A_LON, A_MSL, A_AGL, A_SPEED, A_TRACK, C_LAT, C_LON, C_MSL,
       C_HEADING, C_PITCH, C_ROLL, C_ZOOM, FOV, WIDTH, HEIGHT, CLOCK, FLAGS, BANK, PITCH,
       LENS_SX, LENS_SY, LENS_DX, LENS_DY, FRAME_SIZE };
static double flight[FRAME_SIZE];
static int flying, frame_no;
static double origin_lat, origin_lon, sin_lat, cos_lat, n0;
static const double rad = 0.017453292519943295, eccentricity = .0066943799901413165;

typedef struct { int id; float x, y, z, heading, pitch, roll; } Pose;
#define MOST_POSES 3501 /* MAX_ACTIVE of the plugin and one more */
static Pose poses[MOST_POSES]; /* the successor exists before the previous one goes */
static int placed_count;

static void remember_pose(int id, const XPLMDrawInfo_t *d) {
    int i = 0;
    while (i < placed_count && poses[i].id != id) i++;
    if (i >= MOST_POSES) { ++errors; return; }
    poses[i] = (Pose){id, d->x, d->y, d->z, d->heading, d->pitch, d->roll};
    if (i == placed_count) placed_count++;
}
static void forget_pose(int id) {
    for (int i=0; i<placed_count; ++i) {
        if (poses[i].id == id) {
            poses[i] = poses[--placed_count];
            return;
        }
    }
    ++errors;
}
XPLM_API int fake_poses(Pose *dst, int capacity) {
    check();
    if (capacity < placed_count) return -1;
    memcpy(dst, poses, placed_count*sizeof(Pose));
    return placed_count;
}

/* The same WGS84 tangent frame as geo.tangent, X east, Y up, Z south.
   Use a fixed origin through a local flight, independent of the camera. */
XPLM_API void fake_origin(double a, double b) {
    check();
    origin_lat = a; origin_lon = b;
    sin_lat = sin(a*rad); cos_lat = cos(a*rad);
    n0 = 6378137. / sqrt(1. - eccentricity*sin_lat*sin_lat);
}
static void to_local(double a, double b, double alt, double *x, double *y, double *z) {
    double s = sin(a*rad), c = cos(a*rad), delta = (b-origin_lon)*rad;
    double n = 6378137. / sqrt(1.-eccentricity*s*s);
    double radial = (n+alt)*c*cos(delta) - n0*cos_lat;
    double polar = (n*(1.-eccentricity)+alt)*s - n0*(1.-eccentricity)*sin_lat;
    *x = (n+alt)*c*sin(delta);
    *y = radial*cos_lat + polar*sin_lat;
    *z = radial*sin_lat - polar*cos_lat;
}
static void to_world(double x, double y, double z, double *a, double *b, double *alt) {
    double u = (n0+y)*cos_lat + z*sin_lat;
    double v = (n0*(1.-eccentricity)+y)*sin_lat - z*cos_lat;
    double p = hypot(u, x), phi = atan2(v, p*(1.-eccentricity));
    for (int i=0; i<3; ++i) {
        double s = sin(phi);
        double n = 6378137. / sqrt(1.-eccentricity*s*s);
        phi = atan2(v+eccentricity*n*s, p);
    }
    double s = sin(phi);
    *alt = p*cos(phi)+v*s - 6378137.*sqrt(1.-eccentricity*s*s);
    *a = phi/rad;
    *b = origin_lon + atan2(x,u)/rad;
    if (*b>180.) *b -= 360.;
    if (*b< -180.) *b += 360.;
}

XPLM_API void fake_frame(const double *values) {
    check();
    memcpy(flight, values, sizeof(flight));
    int flags = (int)flight[FLAGS];
    paused = flags&1; replay = !!(flags&2); water = flags&4; terrain_miss = flags&8;
    flying = 1;
}

#define MAX_TERRAIN 4096
typedef struct {
    double lat, lon, height, width;
    float heights[225];
    unsigned char wet[225];
} Patch;
static Patch patches[MAX_TERRAIN];
static int patches_used, recent_patch, fallback_count;
static double default_ground;
XPLM_API void fake_ground(double floor_msl) {
    check();
    default_ground = floor_msl;
    patches_used = recent_patch = fallback_count = 0;
}
XPLM_API int fake_patch(double a, double b, double h, double w,
                        const float *values, const unsigned char *wet) {
    check();
    if (patches_used == MAX_TERRAIN || h <= 0 || w <= 0) return 0;
    Patch *p = patches+patches_used++;
    p->lat = a; p->lon = b; p->height = h; p->width = w;
    memcpy(p->heights, values, sizeof(p->heights));
    memcpy(p->wet, wet, sizeof(p->wet));
    return 1;
}
static double surface(double a, double b, int *wet) {
    *wet = !!water;
    for (int i=0; i<patches_used; ++i) {
        int j = (recent_patch+i)%patches_used;
        const Patch *p = patches+j;
        double r = 7.+14.*(p->lat-a)/p->height;
        if (r < -.001 || r > 14.001) continue;
        double c = 7.+14.*(b-p->lon)/p->width;
        if (c < -.001 || c > 14.001) continue;
        recent_patch = j;
        /* The second probe is within centimetres of the grid point.
           Snap there so an exported centimetre survives a round trip. */
        if (fabs(r-round(r)) < .001) r = round(r);
        if (fabs(c-round(c)) < .001) c = round(c);
        r = fmax(0., fmin(14.,r)); c = fmax(0., fmin(14.,c));
        int y = (int)fmin(13., r), x = (int)fmin(13., c);
        *wet |= p->wet[15*(int)round(r)+(int)round(c)];
        r -= y; c -= x;
        const float *f = p->heights+15*y+x;
        return (1.-r)*((1.-c)*f[0]+c*f[1]) + r*((1.-c)*f[15]+c*f[16]);
    }
    ++fallback_count;
    return default_ground;
}
static int below_ground(const XPLMDrawInfo_t *d) {
    double a, b, height;
    int wet, count = fallback_count;
    to_world(d->x, d->y, d->z, &a, &b, &height);
    double ground = surface(a, b, &wet);
    fallback_count = count;
    return height < ground-300.;
}
static XPLMProbeResult flight_probe(float x, float y, float z, XPLMProbeInfo_t *info) {
    double a,b,height,east,up,south;
    int wet;
    to_world(x,y,z,&a,&b,&height);
    double ground = surface(a,b,&wet);
    if (!isfinite(ground)) return xplm_ProbeMissed;
    to_local(a,b,ground,&east,&up,&south);
    info->locationX = x; info->locationY = (float)up; info->locationZ = z;
    info->is_wet = wet;
    return xplm_ProbeHitTerrain;
}

/* Optional diagnostic readback. One pass over the packed RGBA8 image.
   Counts are indexed by the original SDK load id, not by the upload order. */
XPLM_API int fake_pixels22(const unsigned char *rgba, int count, uint64_t *bins, int capacity) {
    check();
    if (!rgba || !bins || capacity < 1 || count < 0) return 0;
    for (int i=0; i<count; ++i, rgba+=4) {
        int id = rgba[0]+256*rgba[1];
        if (!id) continue;
        if (id >= capacity) return 0;
        uint64_t *row = bins+id*11;
        int level = rgba[3];
        if (level == 0) ++row[3]; /* mixed, no vertex ranges */
        else if (level >= 16 && level <= 22) ++row[level-12];
        else return 0;
        ++row[0];
        row[1] += rgba[2] < 64;
        if (rgba[2] > 64) row[2] += rgba[2]-64;
    }
    return 1;
}
