/* Camera and timing math shared by the native plugin and its tests.
   No XPLM state, allocation, file access or wall clock reads here. */
#ifndef AO_FRONT_H
#define AO_FRONT_H
#include <math.h>
#include <stdint.h>
#include <stdlib.h>

typedef struct {
    double previous, normal, first_time, next;
    int64_t frame, last_peak, first_peak, target;
    int gap, candidate, series, misses;
} FrontClock;

/* X-Plane periodically visits scenery in a group of four slow frames.
   The first is on a wall clock. Learn the spacing of the others in frames.
   A pause or a changed cadence costs a pass rather than extrapolating it. */
static inline int front_due(FrontClock *c, double now) {
    const double interval = 10.005;
    double dt = now-c->previous;
    if (!c->frame || dt <= 0. || dt > .25 || !isfinite(dt)) {
        *c = (FrontClock){.previous=now, .frame=1};
        return 0;
    }
    int64_t last = c->frame++;
    double start = c->previous;
    c->previous = now;
    if (!c->normal) c->normal = fmin(.04,dt);
    int peak = dt > fmax(.019, 1.6*c->normal);
    if (peak) {
        int64_t gap = last-c->last_peak;
        if (!c->last_peak || gap < 7 || gap > 22 ||
            (c->series >= 2 && llabs(gap-c->candidate)>2)) {
            c->first_peak = last;
            c->first_time = start;
            c->series = 1;
        } else {
            c->series++;
            c->candidate = (int)((last-c->first_peak+(c->series-1)/2)/(c->series-1));
            if (c->series == 3 || c->series == 4) {
                c->gap = c->candidate;
                c->target = c->first_peak;
                c->next = c->first_time+interval;
                c->misses = 0;
            }
        }
        c->last_peak = last;
    } else if (dt >= .002) {
        c->normal += .1*(dt-c->normal);
    }
    if (!c->gap) return 0;
    if (now >= c->next - 3.4*c->normal) {
        if (++c->misses > 2) {
            c->gap = 0;
            return 0;
        }
        c->target = c->frame + (int64_t)round((c->next-now)/c->normal);
        c->next += interval;
    }
    int64_t from = c->frame-c->target;
    /* A smaller, still measurable first frame can maintain the phase.
       Never count a second pass as the beginning of the next group. */
    if (llabs(last-c->target) <= 2 && dt > 1.3*c->normal) {
        c->target = last;
        c->next = start+interval;
        c->misses = 0;
        from = c->frame-last;
    }
    for (int i=0; i<4; ++i) {
        int64_t delta = from-i*c->gap;
        if (delta >= -3 && delta <= 1) return 1;
    }
    return 0;
}

typedef struct { double center[3], extent[3]; } FrontBox;
typedef struct { double eye[3], plane[4][3]; } FrontView;

/* Same angular footprint as geo.Cell. Each degree is at most 111,700 m
   before longitude scaling. Allow for overlap at edges. Without the heights
   of a model allow for tall buildings and slope too, which gives every house
   a shadow of several kilometres at low sun. A cell across a change of
   longitude scale stays visible. */
static inline int front_cell(FrontBox *b, unsigned level, double lat, double low, double high) {
    if (level<14 || level>20 || !(fabs(lat)<89.)) return 0;
    double half=ldexp(45.,2-(int)level);
    double scale=1.;
    for (double edge=45.; edge<90.; edge=(edge+90.)*.5) {
        if (fabs(lat)+half<edge) break;
        if (fabs(lat)-half<=edge) return 0;
        scale*=2.;
    }
    double extent=half*111700.*1.05;
    double dx=extent*scale*cos(fmax(0.,fabs(lat)-half)*.017453292519943295);
    *b=(FrontBox){{0.,400.,0.},{dx+15.,800.+extent,extent+15.}};
    if (high>low) {
        b->center[1]=(low+high)*.5;
        b->extent[1]=(high-low)*.5+15.;
    }
    return 1;
}

static inline void front_axes(double heading, double pitch, double roll,
                              double right[3], double up[3], double forward[3]) {
    const double rad = .017453292519943295;
    double h = heading*rad, p = pitch*rad, r = roll*rad;
    double sh=sin(h), ch=cos(h), sp=sin(p), cp=cos(p), sr=sin(r), cr=cos(r);
    forward[0]=sh*cp; forward[1]=sp; forward[2]=-ch*cp;
    right[0]=ch*cr+sh*sp*sr; right[1]=-cp*sr; right[2]=sh*cr-ch*sp*sr;
    up[0]=ch*sr-sh*sp*cr; up[1]=cp*cr; up[2]=sh*sr+ch*sp*cr;
}

/* OBJ coordinates are right, up and back. Enclose all eight transformed
   corners, including the tilt of the local tangent plane on the globe. */
static inline FrontBox front_place(const FrontBox *local, double x, double y, double z,
                                   double heading, double pitch, double roll) {
    FrontBox world = {{x,y,z},{0}};
    double right[3], up[3], forward[3];
    front_axes(heading,pitch,roll,right,up,forward);
    for (int i=0; i<3; ++i) {
        world.center[i] += right[i]*local->center[0]+up[i]*local->center[1]-forward[i]*local->center[2];
        world.extent[i] = fabs(right[i])*local->extent[0]+fabs(up[i])*local->extent[1]+
                          fabs(forward[i])*local->extent[2]+.1;
    }
    return world;
}

static inline int front_view(FrontView *v, double x, double y, double z, double heading,
                              double pitch, double roll, double fov, double zoom,
                              int width, int height, double margin) {
    const double rad = .017453292519943295;
    if (!isfinite(x+y+z+heading+pitch+roll) || !(fov>1. && fov<179. && zoom>.05 && zoom<64.)
        || width <= 0 || height <= 0 || !(margin>=0. && margin<90.)) return 0;
    double right[3], up[3], forward[3];
    front_axes(heading,pitch,roll,right,up,forward);
    double tangent = tan(fov*rad*.5)/zoom;
    v->eye[0]=x; v->eye[1]=y; v->eye[2]=z;
    for (int pair=0; pair<2; ++pair) {
        double a = atan(tangent*(pair ? (double)height/width : 1.))+margin*rad;
        if (a>=89.*rad) return 0;
        for (int i=0; i<3; ++i) {
            double f=sin(a)*forward[i], side=cos(a)*(pair ? up[i] : right[i]);
            v->plane[2*pair][i]=f+side;
            v->plane[2*pair+1][i]=f-side;
        }
    }
    return 1;
}

static inline int front_close(const FrontBox *b, double x, double z) {
    double dx=fmax(0.,fabs(x-b->center[0])-b->extent[0]);
    double dz=fmax(0.,fabs(z-b->center[2])-b->extent[2]);
    return dx*dx+dz*dz <= 1500.*1500.;
}

/* Reject only when the entire box lies outside one plane. Buildings
   behind other buildings are still inside the view. */
static inline int front_outside(const FrontView *v, const FrontBox *b, double ax, double az) {
    if (!(b->extent[0]>0 && b->extent[1]>0 && b->extent[2]>0) ||
        front_close(b,ax,az) || front_close(b,v->eye[0],v->eye[2])) return 0;
    for (int p=0; p<4; ++p) {
        double farthest = 0.;
        for (int i=0; i<3; ++i) {
            double n=v->plane[p][i];
            farthest += n*(b->center[i]-v->eye[i])+fabs(n)*b->extent[i];
        }
        if (farthest < 0.) return 1;
    }
    return 0;
}

typedef struct { int lit; double slope[4], down, floor; } FrontShadow;

/* A shadow travels opposite the sun. Test the entire swept box against
   the camera planes, not the length on an assumed flat ground plane. */
static inline int front_sun(FrontShadow *s, const FrontView *v, double heading, double pitch) {
    if (!(fabs(heading)<=360. && fabs(pitch)<=90.)) return 0;
    s->lit=pitch>=0.;
    s->floor=-INFINITY;
    s->down=0.;
    if (s->lit) {
        double right[3], up[3], sun[3];
        front_axes(heading,pitch,0.,right,up,sun);
        s->down=sun[1];
        for (int i=0; i<4; ++i) {
            const double *n=v->plane[i];
            s->slope[i]=-(n[0]*sun[0]+n[1]*sun[1]+n[2]*sun[2]);
        }
    }
    return 1;
}

static inline void front_ground(FrontShadow *s, double bottom) {
    if (isfinite(bottom)) s->floor=bottom;
}

static inline int front_casts(const FrontShadow *s, const FrontView *v, const FrontBox *b) {
    if (!s->lit) return 0;
    double begin=0., end=INFINITY;
    if (s->down>0. && isfinite(s->floor)) {
        double top=b->center[1]+b->extent[1];
        if (top>s->floor) end=(top-s->floor)/s->down;
    }
    for (int p=0; p<4; ++p) {
        double d=0.;
        for (int i=0; i<3; ++i) {
            double n=v->plane[p][i];
            d+=n*(b->center[i]-v->eye[i])+fabs(n)*b->extent[i];
        }
        double slope=s->slope[p];
        if (d<0.) {
            if (slope<=0.) return 0;
            begin=fmax(begin,-d/slope);
        } else if (slope<0.) {
            end=fmin(end,-d/slope);
        }
        if (end<begin) return 0;
    }
    return 1;
}
#endif
