/* Off-thread OBJ8 additive night map. No renderer, simulator or network calls.
 * Dimensions and bytes are checked by night.render before this entry point.
 * X east, Y up relative to the object's origin, Z south. UV origin lower left.
 */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* The public build keeps the v5 interface and no material study paths.
 * Only the private Photo Lab build opts in. */
#ifndef AO_NIGHT_STUDY
#define AO_NIGHT_STUDY 0
#endif

#ifdef _WIN32
#define EXPORT __declspec(dllexport)
#else
#define EXPORT
#endif

typedef unsigned char byte;
#define MAX_TOWERS 8
#define SLICES 3456  /* 0.25 metre bins, covering a wall up to 864 m tall. */
#define MAX_MARKERS 32
typedef struct {
    float x,z,top,cornice,shoulder,roof;
    float sum[SLICES], weight[SLICES], ledge[SLICES];
    float base[SLICES], band[SLICES];  /* Wall area, then signed row contrast. */
    /* Upper structure dimensions, used only for unmarked, tapered masts. */
    float low,high,xmin,xmax,zmin,zmax,nx,nz;
    int marked, measured, freestanding;
    float tip, tx, tz, mast, left, right, front, back;
    int tip_faces, uplight, require_taper;
} Tower;
typedef struct {
    float wall, top, aligned_x, aligned_z;
    float stone, high, ordered, green, foliage, spire, arena, peak, statue, cliff;
    float copper, y, yy, nx, nz, dome;
    float leaves, surface, slopes, shade;
    float skylight, tilted, tilt_x, tilt_z;
    float tone, variation, samples; /* Survey totals, then wall mean and confidence. */
    byte panel, at_edge; /* 0 absent, 1 candidate, 2 curved neighbours. */
    byte broad_top;
    int tower;
} Block;
#define DECK_BINS 17
/* Matches the light of L16 models for each square metre of town. */
#define DISTANT(span) ((span)>2 ? 330.f : 130.f)
typedef struct { float x,z,h,dx,dz,slope,half,reach,rise[DECK_BINS]; } Span;
typedef struct {
    float nx, nz, offset, start, end, crest, width;
    float piers[512];
} Arcade;

typedef struct {
    const float *terrain;
    const byte *wet, *image;
    int grid, size, columns, rows;
    float dx, dz, altitude, left, north, scale, east, south, span, strength;
    Block *blocks;
    Tower *towers;
    int count;
    float bias;
    Span bridge;
    int sculpted, venue;
    Arcade arcade;
    float first_mast;
} Area;
typedef struct { byte r, g, b, state; } Light;
typedef struct { float x, y, z, length; } Normal;

/* All inputs to these helpers are finite. Model and atlas limits also
 * bound the integral coordinates. Avoid CRT calls in the texel loop. */
static inline float lower(float a, float b) { return a < b ? a : b; }
static inline float higher(float a, float b) { return a > b ? a : b; }
static inline int floor32(float f) { int i=(int)f; return i-(f<i); }
static inline int ceil32(float f) { int i=(int)f; return i+(f>i); }

static inline float clamp(float x, float lo, float hi) {
    return x < lo ? lo : x > hi ? hi : x;
}
static inline float ramp(float x, float start, float end) {
    return clamp((x-start)/(end-start), 0, 1);
}
static inline float fract(float x) { return x - floor32(x); }
static inline float mix(float a, float b, float v) { return a + v*(b-a); }

/* Hash the physical bay and storey. No random seed, atlas, LOD or frame
 * numbers enter it. Unsigned overflow here is intentional. */
static inline uint32_t noise(int x, int z, int floor) {
    uint32_t h = (uint32_t)x * 0x9e3779b1u ^ (uint32_t)z * 0x85ebca77u ^
                 (uint32_t)floor * 0xc2b2ae3du;
    h ^= h >> 16;
    h *= 0x7feb352du;
    h ^= h >> 15;
    return h;
}

static inline Normal normal(const float *a, const float *b, const float *c) {
    float x = b[0]-a[0], y = b[1]-a[1], z = b[2]-a[2];
    float u = c[0]-a[0], v = c[1]-a[1], w = c[2]-a[2];
    Normal n = {y*w-z*v, z*u-x*w, x*v-y*u, 0};
    n.length = sqrtf(n.x*n.x+n.y*n.y+n.z*n.z);
    return n;
}

static inline float above(const Area *a, float x, float y, float z, int *wet) {
    int m = a->grid-1;
    float u = clamp(((x*a->dx+.5f)*a->scale+a->left)*m, 0, m);
    float v = clamp(((z*a->dz+.5f)*a->scale+a->north)*m, 0, m);
    int i = (int)u, j = (int)v;
    if (i == m) --i;
    if (j == m) --j;
    *wet = a->wet[(int)(v+.5f)*a->grid+(int)(u+.5f)];
    const float *p = a->terrain + j*a->grid + i;
    float top = mix(p[0], p[1], u-i);
    float bottom = mix(p[a->grid], p[a->grid+1], u-i);
    return y+a->altitude-mix(top, bottom, v-j);
}

static inline int block(const Area *a, float x, float z) {
    int i = (int)clamp((x*a->dx+.5f)*a->columns, 0, a->columns-1);
    int j = (int)clamp((z*a->dz+.5f)*a->rows, 0, a->rows-1);
    return j*a->columns+i;
}

/* Estimate a road deck only where the probe grid reports water, a crossing
 * is catalogued, and high, near-horizontal faces form a long narrow strip.
 * Use overlapping 20 m elevation bands so piers and banks don't set the
 * deck height. Accumulate weighted moments instead of storing triangles. */
typedef struct { double w,x,z,y,xx,zz,xz,xy,zy; int n; } Moments;

static inline float deck_bin(const Span *v, float u) {
    return clamp((.5f+.5f*u/v->reach)*(DECK_BINS-1),0,DECK_BINS-1);
}

static void find_span(Area *a, const float *p, const int *indices, int count,
                      const float *marks, int markers) {
    int possible=0, water=0;
    for (int i=0;i<markers;++i) possible |= marks[5*i+2]==4;
    for (int i=0;i<a->grid*a->grid;++i) water |= a->wet[i];
    if (!possible || !water) return;
    Moments bands[40]={0};
    const int *first=indices;
    for (int i=0;i<count;++i,indices+=3) {
        const float *u=p+3*indices[0], *v=p+3*indices[1], *w=p+3*indices[2];
        Normal n=normal(u,v,w);
        if (n.length<.15f || fabsf(n.y)<.93f*n.length) continue;
        float x=(u[0]+v[0]+w[0])/3,z=(u[2]+v[2]+w[2])/3;
        int wet;
        float h=above(a,x,(u[1]+v[1]+w[1])/3,z,&wet);
        if (!wet || h<=6 || h>=154) continue;
        int bin=(int)(h*.25f);
        double weight=lower(80,.5f*n.length);
        for (int j=bin-2;j<=bin+2;++j) {
            if (j<0 || j>=40) continue;
            Moments *s=bands+j;
            s->n++;
            s->w+=weight;
            s->x+=weight*x; s->y+=weight*h; s->z+=weight*z;
            s->xx+=weight*x*x; s->zz+=weight*z*z; s->xz+=weight*x*z;
            s->xy+=weight*x*h; s->zy+=weight*z*h;
        }
    }
    double best=0;
    for (int j=0;j<40;++j) {
        Moments *s=bands+j;
        if (s->n<8 || s->w<175) continue;
        double x=s->x/s->w, z=s->z/s->w, h=s->y/s->w;
        double xx=s->xx/s->w-x*x, zz=s->zz/s->w-z*z, xz=s->xz/s->w-x*z;
        double delta=hypot(xx-zz,2*xz);
        double along=.5*(xx+zz+delta), across=.5*(xx+zz-delta);
        if (across<1.8 || across>256 || along<400 || along<8*across) continue;
        double angle=.5*atan2(2*xz,xx-zz), dx=cos(angle), dz=sin(angle);
        double slope=((s->xy/s->w-x*h)*dx+(s->zy/s->w-z*h)*dz)/along;
        double score=s->w*clamp((float)sqrt(along/across),0,11);
        if (fabs(slope)>.17 || score<=best) continue;
        best=score;
        a->bridge=(Span){x,z,h,dx,dz,slope,clamp((float)sqrt(across*3),4,25),
                         2*sqrt(along)+30,{0}};
    }
    /* Track the upper road surface of convex spans. A single best-fit
     * plane can miss the middle by several metres. The narrow deck fit
     * above is required first, so water and shore faces cannot seed it. */
    Span *v=&a->bridge;
    if (!v->half) return;
    float hist[DECK_BINS][13]={{0}}, mass[DECK_BINS]={0};
    indices=first;
    for (int i=0;i<count;++i,indices+=3) {
        const float *u=p+3*indices[0],*q=p+3*indices[1],*w=p+3*indices[2];
        Normal n=normal(u,q,w);
        if (n.length<.15f || fabsf(n.y)<.94f*n.length) continue;
        float x=(u[0]+q[0]+w[0])/3,z=(u[2]+q[2]+w[2])/3;
        float d=fabsf((x-v->x)*v->dz-(z-v->z)*v->dx);
        float t=(x-v->x)*v->dx+(z-v->z)*v->dz;
        if (d>v->half || fabsf(t)>v->reach) continue;
        int wet;
        float h=above(a,x,(u[1]+q[1]+w[1])/3,z,&wet);
        float shift=h-v->h-v->slope*t;
        if (!wet || h<6 || fabsf(shift)>12) continue;
        int j=(int)(deck_bin(v,t)+.5f);
        float weight=lower(n.length*.5f,70);
        hist[j][(int)(6.5f+.5f*shift)]+=weight;
        mass[j]+=weight;
    }
    for (int j=0;j<DECK_BINS;++j) {
        if (mass[j]<90) continue;
        float target=mass[j]*.72f;
        for (int k=0;k<13;k++) {
            target-=hist[j][k];
            if (target>0) continue;
            v->rise[j]=(float)(2*k-12);
            break;
        }
    }
    /* Limit the change between adjacent samples to a plausible grade. */
    float step=clamp(.19f*v->reach/(DECK_BINS-1),1,5);
    for (int j=1;j<DECK_BINS;j++)
        v->rise[j]=clamp(v->rise[j],v->rise[j-1]-step,v->rise[j-1]+step);
    for (int j=DECK_BINS-2;j>=0;j--)
        v->rise[j]=clamp(v->rise[j],v->rise[j+1]-step,v->rise[j+1]+step);
}

#include "night_arcade.h"

/* In aerial imagery shaded leaves can be as blue as they are green.
 * Colour alone cannot distinguish them from glass or a painted wall. */
static inline int cool_leaves(int r, int g, int b) {
    return g<161 && g>r+6 && 2*g>r+b+3 && b<g+14;
}

#if AO_NIGHT_STUDY
static inline void lamp(Light *s, float r, float g, float b);
#include "night_usage.h"
#define STUDY_ARGS(...) , __VA_ARGS__
#else
#define STUDY_ARGS(...)
#endif

/* A large, consistent wall plane is better building evidence than a jagged
 * canopy or a cut hillside. Double-angle normals count both face windings. */
static void survey(Area *a, const float *p, const float *uv, const int *indices,
                   int count STUDY_ARGS(Usage *usage)) {
    double weight=0, mean_x=0, mean_z=0, square=0;
    for (int t=0; t<count; ++t, indices+=3) {
        const float *u = p+3*indices[0], *v = p+3*indices[1], *w = p+3*indices[2];
        Normal n = normal(u, v, w);
        if (n.length < .001f) continue;
        int canopy=a->venue && n.y<-.91f*n.length;
        if (!canopy && fabsf(n.y)>.92f*n.length) continue;
        float x = (u[0]+v[0]+w[0])/3, z = (u[2]+v[2]+w[2])/3;
        int wet;
        float h = above(a,x,higher(u[1], higher(v[1], w[1])),z,&wet);
#if AO_NIGHT_STUDY
        /* Wall evidence includes low triangles ignored by the colour survey.
         * Reuse the normal, centroid and terrain probe even on those faces. */
        if (wet || h<1) continue;
        int site=block(a,x,z);
        if (usage && usage->grid && h<=1100 && n.length>=.01f && fabsf(n.y)<=.28f*n.length) {
            int member=match_wall(usage,site,n,h,u,v,w);
            if (member) usage->faces[usage->count++]=(UseFace){t,member,site};
        }
        if (h<2.6f) continue;
        Block *b=a->blocks+site;
#else
        if (wet || h < 2.6f) continue;
        Block *b = a->blocks + block(a,x,z);
#endif
        float area = .5f*n.length;
        int i=indices[0]*2,j=indices[1]*2,l=indices[2]*2;
        int col=(int)clamp((uv[i]+uv[j]+uv[l])*(a->size/3.f),0,a->size-1);
        int row=(int)clamp(a->size-(uv[i+1]+uv[j+1]+uv[l+1])*(a->size/3.f),0,a->size-1);
        const byte *color=a->image+4*(row*a->size+col);
        /* A covered venue may have a broad, translucent skin. Only
         * raised, cool, upward-facing panels can vote, never a single
         * giant triangle or a flat, untinted roof. */
        if (canopy && h>=26 && h<105 && area<240 && area>.1f &&
            color[0]>88 && color[1]-color[0]>=13 && color[2]-color[0]>=32 &&
            color[2]-color[1]>9) {
            b->skylight+=area;
            if (a->span<1 && ((fabsf(x)+2)*a->dx>=.5f || (fabsf(z)+2)*a->dz>=.5f))
                b->at_edge=1;
            if (n.y>-.996f*n.length) b->tilted+=area;
            float tx=n.x/n.length, tz=n.z/n.length;
            b->tilt_x+=area*tx;
            b->tilt_z+=area*tz;
            weight+=area;
            mean_x+=area*tx;
            mean_z+=area*tz;
            square+=area*(tx*tx+tz*tz);
        }
        if (fabsf(n.y)>.92f*n.length) continue;
        /* Trees carry this cast over neighbouring sloped faces too.
         * Cap each vote so one large wall cannot paint an entire block. */
        float vote=lower(area,35);
        b->surface+=vote;
        if (fabsf(n.y)>.38f*n.length) b->slopes+=vote;
        if (cool_leaves(color[0],color[1],color[2]) ||
            (color[1]>=color[0]-3 && color[1]>=color[2]-5 &&
             color[0]+color[1]+color[2]<340 &&
             (color[1]>color[0]+1 || color[1]>color[2]+4))) b->leaves+=vote;
        if (h>14 && fabsf(n.y)>.22f*n.length &&
            color[0]>color[2]+34 && color[1]>color[2]+4) {
            float y=(u[1]+v[1]+w[1])/3;
            float radius=area/sqrtf(n.x*n.x+n.z*n.z);
            b->copper+=area;
            b->y+=area*y;
            b->yy+=area*y*y;
            b->nx+=n.x*radius;
            b->nz+=n.z*radius;
        }
        if (fabsf(n.y)>.5f*n.length) continue;
        if (color[1]>color[0]+1 && color[1]>color[2]+7) b->green+=area;
        /* Reuse the existing colour read. A few large triangles must
         * not masquerade as a well sampled wall. */
        float gray=(color[0]+2*color[1]+color[2])*.25f;
        b->tone += area*gray;
        b->variation += area*gray*gray;
        b->samples += 1;
        b->wall += area;
        b->top = higher(b->top, h);
        float k = area/(n.x*n.x+n.z*n.z);
        b->aligned_x += k*(n.x*n.x-n.z*n.z);
        b->aligned_z += k*2*n.x*n.z;
    }
    /* A single sloping plane (for example, a shed) has no curvature. */
    if (a->venue && (weight<1 || square*weight-mean_x*mean_x-mean_z*mean_z<.0025*weight*weight))
        a->venue=0;
}

static inline int luminance(const byte *p) {
    return (p[0]+2*p[1]+p[2]) >> 2;
}

/* Static building-type hints affect only nearby, matching materials. They
 * never supply meshes, cause transfers, or suppress other scenery. */
static int steep_terrain(const Area *a) {
    /* A bilinear gradient is bounded by the adjacent sample differences.
     * Skip the per-block probes on gentle ground. Terrain is always the
     * parent's grid, even for a narrow child of the same fitted model. */
    float limit=.15f/(a->scale*higher(a->dx,a->dz)*(a->grid-1));
    for (int j=0;j<a->grid*a->grid;j++) {
        float h=a->terrain[j];
        if (j%a->grid && fabsf(h-a->terrain[j-1])>limit) return 1;
        if (j>=a->grid && fabsf(h-a->terrain[j-a->grid])>limit) return 1;
    }
    return 0;
}

/* A whole canopy needs a broad area of tilted panels. A child can
 * contain just one corner. For smaller groups require a curved patch
 * that reaches the cut, with the same tint and clearance tests. */
static int canopy_visible(Area *a, int patches) {
    int clipped=patches<clamp(a->columns*a->rows*.32f,6,26);
    if (clipped && (a->span>=1 || patches<clamp(lower(a->columns,a->rows),3,13))) return 0;
    /* A qualifying patch needs neighbours on the same curved roof.
     * Several disconnected, uniformly inclined sheds within one
     * arena's radius must not qualify each other. */
    int adjacent=0, boundary=0;
    for (int j=0;j<a->rows-1;j++) for (int i=0;i<a->columns-1;i++) {
        Block *b=a->blocks+j*a->columns+i, *c=b+a->columns;
        Block *tiles[]={b,b+1,c,c+1};
        int hits=0, edge=0;
        float sx=0,sz=0,sq=0;
        for (int k=0;k<4;k++) if (tiles[k]->panel) {
            ++hits;
            edge+=tiles[k]->at_edge;
            float x=tiles[k]->tilt_x,z=tiles[k]->tilt_z;
            sx+=x; sz+=z; sq+=x*x+z*z;
        }
        /* The finest cells can contain just a corner. Qualify a
         * partial neighbourhood only at an observed cut through it. */
        if (hits<4 && !(a->span<=.125f && hits==3 && edge>=2)) continue;
        if (sq*hits-sx*sx-sz*sz<.0004f) continue;
        for (int k=0;k<4;k++) if (tiles[k]->panel) tiles[k]->panel=2;
        if (edge) ++boundary;
        ++adjacent;
    }
    return adjacent>=clamp(.22f*patches,1,9) && (!clipped || boundary);
}

/* Read only survey totals in adjacent blocks. Each block writes its own
 * weights, so neighbouring results do not depend on processing order. */
static void classify_wall(const Area *a, Block *b, int i) {
    if (b->wall>0 && b->top<43 && b->surface>0) {
        int col=i%a->columns,row=i/a->columns;
        float area=1, leaves=0, slopes=0;
        for (int z0=row-1;z0<=row+1;z0++) {
            if (z0<0 || z0>=a->rows) continue;
            for (int x0=col-1;x0<=col+1;x0++) {
                if (x0<0 || x0>=a->columns) continue;
                const Block *q=a->blocks+z0*a->columns+x0;
                leaves+=q->leaves;
                area+=q->surface;
                slopes+=q->slopes;
            }
        }
        /* Uniformly tinted glazing stays bright. A cluster of
         * sloping surfaces must corroborate the colour signal. */
        float wood=ramp(leaves/area,.18f,.45f)*ramp(area,1050,1800)*ramp(slopes/area,.38f,.52f);
        float local=ramp(b->leaves/b->surface,.04f,.26f);
        b->shade=wood*(1-ramp(b->top,27,43))*higher(local,1-ramp(b->ordered,.73f,1.16f));
    }
    if (b->wall>0) {
        b->tone/=b->wall;
        float variance=b->variation/b->wall-b->tone*b->tone;
        b->variation=ramp(variance,100,900);
        /* Require multiple wall samples and an orderly surface.
         * Contrasting openings can also occur on darker cladding. */
        b->samples=ramp(b->samples,3,12)*ramp(b->wall,22,88)*
                   ramp(b->ordered,.3f,.76f)*
                   higher(ramp(b->tone,118,173),b->variation*ramp(b->tone,78,150));
    }
}

/* Where two point radii overlap, keep the office out of both the
 * observation tower search and its floodlight. */
static int nearer_office(const float *marks, int count, float x, float z, float distance) {
    for (int i=0;i<count;i++,marks+=5) {
        if (marks[2]!=2) continue;
        float dx=x-marks[0], dz=z-marks[1];
        if (dx*dx+dz*dz<lower(20*20,distance)) return 1;
    }
    return 0;
}

static void locate(Area *a, const float *marks, int count) {
    int steep=steep_terrain(a), patches=0;
    for (int i=0;i<a->rows*a->columns;i++) {
        Block *b=a->blocks+i;
        float x=((i%a->columns+.5f)/a->columns-.5f)/a->dx;
        float z=((i/a->columns+.5f)/a->rows-.5f)/a->dz;
        b->ordered=clamp((fabsf(b->aligned_x)+fabsf(b->aligned_z))/(b->wall+1),0,1);
        b->foliage=ramp(b->green/(b->wall+1),.055f,.30f)*(1-ramp(b->top,23,34));
        classify_wall(a,b,i);
        int panel=a->venue && b->skylight>=48 && b->tilted>=10;
        if (steep) {
            /* Terrain grade suppresses false windows on cut hillsides.
             * Use the same shared terrain coordinates as the fitted mesh. */
            int wet;
            float gx=above(a,x+6,0,z,&wet)-above(a,x-6,0,z,&wet);
            float gz=above(a,x,0,z+6,&wet)-above(a,x,0,z-6,&wet);
            b->cliff=ramp(gx*gx+gz*gz,9,57);
        }
        for (int j=0;j<count;++j) {
            const float *m=marks+5*j;
            float dx=x-m[0], dz=z-m[1], d=sqrtf(dx*dx+dz*dz)/m[3];
            float factor=m[4]*ramp(1-d,0,.46f);
            if (panel && m[2]==6 && d<3.5f) {
                b->tilt_x/=b->skylight;
                b->tilt_z/=b->skylight;
                b->panel=1;
                ++patches;
                panel=0;
            }
            if (m[2]==2) b->high=higher(b->high,factor);
            else if (m[2]==4 || m[2]==9) continue;
            else if (m[2]==5) continue;
            else if (m[2]==6 && d<1 && d>.21f) {
                /* A ring of substantial, outward-facing walls around
                 * the field. Avoid boosting nearby straight street walls
                 * at the outer edge or the centre of the stadium. */
                float radial=(b->aligned_x*(dx*dx-dz*dz)+b->aligned_z*2*dx*dz)/
                             ((b->wall+1)*(dx*dx+dz*dz));
                float front=ramp(radial,-.2f,.54f)*ramp(b->wall,15,85);
                float shell=m[4]*front*ramp(1-d,0,.125f);
                b->arena=higher(b->arena,higher(.66f*factor,shell)*ramp(d,.21f,.42f));
            }
            else if (m[2]==7) {
                b->statue=higher(b->statue,factor);
                if (factor>0) a->sculpted=1;
            }
            else if (m[2]==1 || m[2]==3 || m[2]==8) {
                /* For a large civic building the map point often falls in
                 * a courtyard. A substantial wall facing the point can be
                 * farther away than a neighbouring shop facing along it.
                 * Use the area-weighted normal tensor, ignoring winding. */
                float face=0;
                if (d>0 && d<1 && b->wall>30 && b->top>8) {
                    float alignment=(b->aligned_x*(dx*dx-dz*dz)+b->aligned_z*2*dx*dz)/
                                    ((b->wall+1)*(dx*dx+dz*dz));
                    face=ramp(alignment,.04f,.67f);
                }
                float edge=ramp(d,.30f,.64f);
                float spill=1-.30f*edge*(1-face);
                float facing=m[4]*face*ramp(1-d,0,.21f);
                b->stone=higher(b->stone,higher(facing,factor*spill)*(m[2]==3?.85f:1.f));
            }
        }
    }
    a->venue=canopy_visible(a,patches);
    /* Snap a mast to nearby high geometry, then taper its influence.
     * A nearby office cannot inherit the wash just because it shares a
     * tourist coordinate. For short masonry clock towers keep a tight core. */
    for (int j=0;j<count;++j) {
        const float *m=marks+5*j;
        if (m[2]!=5) continue;
        float best=0,peak=0,px=0,pz=0;
        for (int i=0;i<a->rows*a->columns;++i) {
            const Block *b=a->blocks+i;
            if (b->top<10 || b->wall<3) continue;
            float x=((i%a->columns+.5f)/a->columns-.5f)/a->dx;
            float z=((i/a->columns+.5f)/a->rows-.5f)/a->dz;
            float d=sqrtf((x-m[0])*(x-m[0])+(z-m[1])*(z-m[1]));
            float weight=b->top*ramp(46-d,0,30);
            if (weight<=best) continue;
            if (b->high>.1f && nearer_office(marks,count,x,z,d*d)) continue;
            best=weight;peak=b->top;px=x;pz=z;
        }
        if (!peak) continue;
        for (int i=0;i<a->rows*a->columns;++i) {
            Block *b=a->blocks+i;
            float x=((i%a->columns+.5f)/a->columns-.5f)/a->dx;
            float z=((i/a->columns+.5f)/a->rows-.5f)/a->dz;
            float r=clamp(12+.053f*peak,19,36);
            float d=sqrtf((x-px)*(x-px)+(z-pz)*(z-pz));
            float core=ramp(r-d,0,r*.46f);
            float taper=ramp(68-d,0,34)*ramp(peak,180,306)*(1-ramp(b->top,92,145));
            float value=m[4]*higher(core,taper);
            if (value>b->spire) {
                float dx=x-m[0], dz=z-m[1];
                if (b->high>.1f && nearer_office(marks,count,x,z,dx*dx+dz*dz)) continue;
                b->spire=value; b->peak=peak;
            }
        }
    }
    /* A compact, raised, warm roof with slopes in several directions.
     * Flat terracotta roofs and isolated red walls fail this test. */
    for (int i=0;i<a->rows*a->columns;i++) {
        Block *b=a->blocks+i;
        if (b->stone<.25f || a->span>1) continue;
        int x=i%a->columns,z=i/a->columns;
        float w=0,y=0,yy=0,nx=0,nz=0;
        for (int k=z-1;k<=z+1;k++)
            for (int j=x-1;j<=x+1;j++) {
                if (j<0 || k<0 || j>=a->columns || k>=a->rows) continue;
                const Block *p=a->blocks+k*a->columns+j;
                w+=p->copper; y+=p->y; yy+=p->yy; nx+=p->nx; nz+=p->nz;
            }
        if (w>106) {
            float variance=yy/w-(y/w)*(y/w);
            float curve=1-sqrtf(nx*nx+nz*nz)/w;
            b->dome=ramp(w,106,164)*ramp(variance,5,10)*ramp(curve,.13f,.31f);
        }
    }
    /* Find tall structures even outside the optional index. Group adjacent
     * strips for a common floor pattern; limit the number of estimates. */
    if (!a->towers) return;
    for (int marked=1;marked>=0;--marked) {
        for (int i=0;i<a->rows*a->columns;i++) {
            Block *b=a->blocks+i;
            if (b->top<25 || b->wall<42 || (b->high>.1f)!=marked) continue;
            float x=((i%a->columns+.5f)/a->columns-.5f)/a->dx;
            float z=((i/a->columns+.5f)/a->rows-.5f)/a->dz;
            int freestanding=marked && b->spire>.1f;
            float closest=marked?110*110:44*44;
            int which=-1;
            for (int j=0;j<a->count;++j) {
                Tower *t=a->towers+j;
                float d=(x-t->x)*(x-t->x)+(z-t->z)*(z-t->z);
                if (d<closest && t->marked==marked && t->freestanding==freestanding) { closest=d; which=j; }
            }
            if (which<0) {
                if (a->count>=MAX_TOWERS) continue;
                which=a->count++;
                a->towers[which].x=x;
                a->towers[which].z=z;
                a->towers[which].marked=marked;
                a->towers[which].freestanding=freestanding;
                a->towers[which].xmin=a->towers[which].zmin=20000;
                a->towers[which].xmax=a->towers[which].zmax=-20000;
            }
            b->tower=which+1;
            /* A peak on the boundary may cross two strips when the first
             * strip joined a distant profile. Keep its ledge and tip together. */
            if (marked && !freestanding && b->top>90 && !a->towers[which].top) {
                int col=i%a->columns, row=i/a->columns;
                int step=(col==0 || col==a->columns-1) && row ? a->columns :
                         (row==0 || row==a->rows-1) && col ? 1 : 0;
                Block *prev=b-step;
                if (step && prev->tower && prev->spire<=.1f &&
                    fabsf(prev->top-b->top)<.01f && fabsf(a->towers[prev->tower-1].top-b->top)<.01f &&
                    nearer_office(marks,count,x,z,10*10) &&
                    nearer_office(marks,count,x-(step==1 ? 1.f/a->columns/a->dx : 0),
                                  z-(step==1 ? 0 : 1.f/a->rows/a->dz),10*10))
                    prev->tower=b->tower;
            }
            a->towers[which].top=higher(a->towers[which].top,b->top);
        }
    }
}

/* Vertical brightness signal in physical metres, independent of UV chart
 * orientation. Keep actual measured floor bands only if they repeat. */
static void analyse(Tower *p) {
    float signal[SLICES]={0}, total=0, spread=0;
    int samples=0, first=SLICES, last=0;
    /* A clipped deck can leave only a strip of its cornice too. */
    float best=p->mast && p->ledge[(int)(4*p->mast)]<26 ? 2 : 26;
    for (int i=0;i<SLICES;i++) {
        if (p->weight[i]>0) {
            if (i<first) first=i;
            last=i;
        }
        if (p->marked && i>p->top*2.5f && p->ledge[i]>best) {
            best=p->ledge[i]; p->cornice=(i+.5f)*.25f;
        }
    }
    p->shoulder=p->top;
    /* A narrow aerial may extend many storeys past the last occupied floor.
     * Find the end of the substantial wall, using the same samples as the
     * storey estimator. Only a tall mapped tower gets a crown. */
    if (p->marked && p->top>90 && last-first>80) {
        float wall=0;
        int mid=(int)(p->top*2);
        for (int i=last;i>=mid;i--) wall+=p->band[i];
        if (wall>520) {
            float tail=.0375f*wall;
            for (int i=last;i>=mid;i--) {
                tail-=p->band[i];
                if (tail>0) continue;
                p->shoulder=clamp(.25f*i,.721f*p->top,p->top);
                break;
            }
        }
    }
    /* The first substantial terrace in the crown is the roof, even if
     * a penthouse has a larger flat top. Ledge bins use the same vertical
     * origin as the floor samples, independent of terrain under each wall. */
    if (p->marked && p->top>85) {
        for (int i=(int)(.905f*p->shoulder*4);i<=last;i++) {
            if (p->ledge[i]<=26) continue;
            /* More than 20 m of wall above this shelf can be a landmark
             * spire. Keep its existing lighting if in doubt. */
            if (last-i<=80) p->roof=.25f*i;
            break;
        }
    }
    if (last-first<60) return;
    memset(p->band,0,sizeof p->band);
    for (int i=first;i<=last;++i) {
        float sum=0, weight=0;
        for (int j=i-8;j<=i+8;++j)
            if (j>=first && j<=last) { sum+=p->sum[j]; weight+=p->weight[j]; }
        if (weight<=0) continue;
        p->base[i]=sum/weight;
        if (p->weight[i]<=0) continue;
        float v=p->sum[i]/p->weight[i]-p->base[i];
        signal[i]=v*clamp(12*p->weight[i]/weight,0,1);
        total+=fabsf(signal[i]); ++samples;
    }
    if (samples<48 || total<2*samples) return;
    /* A short periodogram, only for tall, well-sampled facades. Do this
     * once per model. One recurrence per height, no trigonometry per texel. */
    float peak=0, pitch=0, phase=0;
    for (int step=0;step<=116;step++) {
        float period=2.55f+.02f*step;
        float angle=1.570796327f/period;
        float c=cosf(angle), s=sinf(angle), re=0, im=0;
        float a=cosf((first+.5f)*angle), b=sinf((first+.5f)*angle);
        for (int j=first;j<=last;j++) {
            re+=a*signal[j]; im+=b*signal[j];
            float next=a*c-b*s; b=b*c+a*s; a=next;
        }
        float power=re*re+im*im;
        if (power>peak) {
            peak=power; pitch=period; phase=atan2f(im,re)*.159154943f;
        }
    }
    if (sqrtf(peak)<.23f*total || sqrtf(peak)<1.15f*samples) return;
    /* Anchor the regular fit to the brightest real transoms. Adjacent
     * rows can have different storey heights, particularly in podiums.
     * The sample weights and sums are scratch after this point. */
    memset(p->sum, 0, sizeof p->sum);
    memset(p->weight, 0, sizeof p->weight);
    float period=pitch*4;
    float start=period*phase;
    int prev=-1;
    for (float pos=start-period; pos<=last+period; pos+=period) {
        float strength=0;
        int split=(int)roundf(pos);
        int window=(int)(period*.43f);
        for (int j=(int)pos-window;j<=(int)pos+window;j++) {
            if (j<=first || j>=last) continue;
            float d=fabsf(j-pos)/period;
            float response=(signal[j-1]+2*signal[j]+signal[j+1])*(1-1.7f*d);
            if (response>strength) { strength=response; split=j; }
        }
        if (prev>=0 && split>prev) {
            for (int j=prev; j<split && j<SLICES; j++) {
                p->sum[j]=(j-prev+.5f)/(split-prev);
                p->weight[j]=(prev+split)*.125f;
            }
        }
        if (split>=0) prev=split;
    }
    p->measured=1;
    for (int i=first;i<=last;++i) {
        float variation=0;
        for (int j=i-8;j<=i+8;++j)
            if (j>=first && j<=last) variation+=fabsf(signal[j]);
        spread=higher(5,variation/17);
        p->band[i]=clamp(signal[i]/spread,-2,2);
    }
}

/* A rooftop aerial needs a broad shelf on substantial walls and a long
 * narrow continuation. Work in the common height bins. The sum of band
 * divided by 16 is wall area (eight samples of twice the triangle area).
 * Accept a half section at a cut, but never a lone flat spire panel. */
static void find_aerial(Tower *t, const float *marks, int count, int cut) {
    if (t->tip_faces<6 || t->tip<90 || t->tip>=SLICES*.25f ||
        t->right-t->left>5 || t->back-t->front>5 ||
        higher(t->right-t->left,t->back-t->front)<.5f) return;
    float point=20*20, tower=46*46;
    for (int i=0;i<count;i++,marks+=5) {
        float dx=t->tx-marks[0], dz=t->tz-marks[1], d=dx*dx+dz*dz;
        if (marks[2]==2) point=lower(point,d);
        if (marks[2]==5) tower=lower(tower,d);
    }
    if (tower<46*46 && (point>=20*20 || tower<=point)) return;
    /* At a cut the missing half of an office may be in the next model.
     * Only a closely registered high-rise can support an edge mast. */
    if (cut && point>=12*12) return;
    /* The narrow tip of a closely mapped high-rise is stronger evidence
     * than a short office return, even where the foot itself is clipped. */
    int narrow=cut && point<10*10 && higher(t->right-t->left,t->back-t->front)<3.5f;
    int sliver=narrow && lower(t->right-t->left,t->back-t->front)<.5f;
    float above=0;
    int gap=0, collar=0;
    for (int i=(int)(4*t->tip);i>t->tip*2.f;i--) {
        /* A clipped wall and an unrelated roof may share a profile.
         * Never bridge more than eight metres of missing samples. */
        gap=t->band[i]>0?0:gap+1;
        if (gap>32) return;
        float length=t->tip-.25f*i;
        if (above>16*16*length+640) break;
        /* The far side of a cut can retain only a sliver of the deck.
         * Require a second horizontal step, a thin wall and a real flare
         * before accepting such a fragment without a full shelf. */
        if (sliver && length<=.2f*t->tip) {
            if (length>=10 && length<18 && t->ledge[i]>1) collar=1;
            if (collar && length>=18 && t->ledge[i]>.25f && t->ledge[i]<1 &&
                above>16*length && above<16*2.5f*length) {
                t->mast=.25f*i;
                t->uplight=t->require_taper=1;
                return;
            }
        }
        if (length>=10 && t->ledge[i]>26) {
            if (length<18 || (cut && length>.4f*t->tip) ||
                above<=16*length || above>16*12*length) return;
            float below=0;
            for (int j=i-48;j<i;j++) below+=t->band[j];
            if (below>16*12*12 && below*length>24*above) {
                t->mast=.25f*i;
                t->uplight=point<20*20;
                /* A short aerial can flare entirely below the sample band.
                 * Only a point on the roof can replace that evidence. */
                t->require_taper=cut && !(narrow && length<=.2f*t->tip);
                return;
            }
        }
        above+=t->band[i];
    }
}

/* Check above the shelf, including geometry in neighbouring blocks.
 * A roof edge pinched to a point can look like a pole from the tip alone. */
static int isolated_aerial(const Tower *t, const float *xyz, int vertices, float bias) {
    int samples=0, tapered=0;
    float base=t->mast+4-bias, tip=t->tip-bias;
    for (int i=0;i<vertices;i++,xyz+=3) {
        if (xyz[1]<=base || xyz[1]>tip+1) continue;
        float dx=xyz[0]-t->tx, dz=xyz[2]-t->tz, d=dx*dx+dz*dz;
        if (d<=16) {
            samples++;
            /* A cut corner keeps the same section down to the podium.
             * Look for a wider foot below the top eight metres. */
            if (t->require_taper && xyz[1]<tip-8 &&
                (xyz[0]<t->left-.5f || xyz[0]>t->right+.5f ||
                 xyz[2]<t->front-.5f || xyz[2]>t->back+.5f))
                tapered=1;
        } else if (d<81) return 0;
    }
    return samples>=24 && (!t->require_taper || tapered);
}

static void sample_rows(Area *a, const float *xyz, const float *uv, const int *indices,
                        int count, const float *marks, int markers, int vertices) {
    if (!a->count) return;
    static const float weights[8][2]={
        {.73f,.08f},{.36f,.21f},{.1f,.19f},{.11f,.76f},
        {.25f,.49f},{.49f,.44f},{.26f,.04f},{.48f,.08f}};
    for (int t=0;t<count;t++,indices+=3) {
        const float *p=xyz+3*indices[0],*q=xyz+3*indices[1],*r=xyz+3*indices[2];
        float y=(p[1]+q[1]+r[1])/3;
        if (y+a->bias<13) continue;
        float x=(p[0]+q[0]+r[0])/3,z=(p[2]+q[2]+r[2])/3;
        Block *b=a->blocks+block(a,x,z);
        if (!b->tower) continue;
        Tower *tower=a->towers+b->tower-1;
        Normal n=normal(p,q,r);
        if (n.length<.05f) continue;
        if (!tower->marked && tower->top>29 && fabsf(n.y)<.46f*n.length &&
            a->strength>.44f && b->cliff<.12f && b->foliage<.25f) {
            float fraction=(y+a->bias)/tower->top;
            if (fraction>.5f && fraction<.94f) {
                tower->xmin=lower(x,tower->xmin); tower->xmax=higher(x,tower->xmax);
                tower->zmin=lower(z,tower->zmin); tower->zmax=higher(z,tower->zmax);
                if (fraction<.72f) tower->low+=n.length;
                else tower->high+=n.length;
                float f=n.length/(n.x*n.x+n.z*n.z);
                tower->nx+=f*(n.x*n.x-n.z*n.z);
                tower->nz+=f*2*n.x*n.z;
            }
        }
        if (fabsf(n.y)>n.length*.87f) {
            int j=(int)((y+a->bias)*4);
            if (j>=0 && j<SLICES) tower->ledge[j]+=n.length*.5f;
            continue;
        }
        if (fabsf(n.y)>.38f*n.length) continue;
        if (tower->top>85 && y+a->bias>tower->top-12) {
            for (int k=0;k<3;k++) {
                const float *v=xyz+3*indices[k];
                float height=v[1]+a->bias;
                if (height<tower->top-8) continue;
                if (!tower->tip) {
                    tower->left=tower->right=v[0];
                    tower->front=tower->back=v[2];
                }
                tower->left=lower(tower->left,v[0]); tower->right=higher(tower->right,v[0]);
                tower->front=lower(tower->front,v[2]); tower->back=higher(tower->back,v[2]);
                tower->tip=higher(tower->tip,height);
            }
            tower->tip_faces++;
        }
        const float *l=uv+2*indices[0],*m=uv+2*indices[1],*o=uv+2*indices[2];
        float size=fabsf((m[0]-l[0])*(o[1]-l[1])-(m[1]-l[1])*(o[0]-l[0]))*a->size*a->size;
        if (size<.3f) continue;
        float w=lower(n.length,16.f);
        for (int i=0;i<8;i++) {
            float u=weights[i][0], v=weights[i][1], k=1-u-v;
            int bin=(int)((p[1]*u+q[1]*v+r[1]*k+a->bias)*4);
            if (bin<0 || bin>=SLICES) continue;
            int col=(int)clamp((u*l[0]+v*m[0]+k*o[0])*a->size,0,a->size-1);
            int row=(int)clamp((1-u*l[1]-v*m[1]-k*o[1])*a->size,0,a->size-1);
            int value=luminance(a->image+4*(row*a->size+col));
            tower->sum[bin]+=w*value;
            tower->weight[bin]+=w;
            /* The contrast estimator caps large triangles. Keep their real
             * area for the crown so a thin antenna cannot outweigh a wall. */
            tower->band[bin]+=n.length;
        }
    }
    for (int i=0;i<a->count;i++) {
        Tower *t=a->towers+i;
        t->tx=.5f*(t->left+t->right);
        t->tz=.5f*(t->front+t->back);
        /* The whole six-metre shading radius needs neighbouring geometry. */
        int cut=(fabsf(t->tx)+6)*a->dx>=.5f || (fabsf(t->tz)+6)*a->dz>=.5f;
        find_aerial(t,marks,markers,cut);
        if (t->mast && !isolated_aerial(t,xyz,vertices,a->bias)) {
            t->mast=0;
            t->uplight=0;
        }
        if (t->mast) a->first_mast=lower(a->first_mast,t->mast);
        analyse(t);
        /* A needle narrows toward its tip and has sides in several
         * directions. Exclude cropped office walls, isolated poles, broad
         * towers and small detail that cannot establish a cross section. */
        float area=t->low+t->high;
        if (t->low<34 || t->high<16 || t->high>t->low*.93f ||
            area<t->top*2.4f || area>t->top*24 ||
            t->xmax-t->xmin<1.05f || t->zmax-t->zmin<1.05f ||
            t->xmax-t->xmin>11 || t->zmax-t->zmin>11 ||
            t->nx*t->nx+t->nz*t->nz>.56f*area*area) continue;
        float px=(t->xmin+t->xmax)*.5f,pz=(t->zmin+t->zmax)*.5f;
        float r=t->top>100 ? 26 : 13;
        for (int k=0;k<a->rows*a->columns;k++) {
            Block *b=a->blocks+k;
            if (b->high>.1f || b->foliage>.3f || b->cliff>.3f || b->top<t->top*.19f) continue;
            float x=((k%a->columns+.5f)/a->columns-.5f)/a->dx-px;
            float z=((k/a->columns+.5f)/a->rows-.5f)/a->dz-pz;
            float reach=ramp(r-sqrtf(x*x+z*z),0,r*.51f);
            float light=reach*mix(.52f,.84f,ramp(t->top,40,115));
            if (light>b->spire) {
                /* In a cut cell even an office setback can pass the
                 * centroid taper test. A broad tip rules out a needle.
                 * Leave mapped towers and masonry landmarks alone. */
                b->broad_top=!b->spire && !b->stone && t->top>=90 &&
                             higher(t->right-t->left,t->back-t->front)>9;
                b->spire=light; b->peak=t->top;
            }
        }
    }
}

/* Prefer real dark apertures in bright facades. A bounded, symmetric local
 * comparison also lets uniformly tinted office glazing use the bay model. */
static inline float contrast(const Area *a, int u, int v, int center) {
    const byte *pixel = a->image + 4*(v*a->size+u);
    int step = a->size>=1024 ? 3 : 2;
    if (u < step || v < step || u+step >= a->size || v+step >= a->size) return 0;
    int dx = 4*step, dy = dx*a->size;
    int h = luminance(pixel+dx)+luminance(pixel-dx), k = luminance(pixel+dy)+luminance(pixel-dy);
    return ramp((h+k)*.25f-center, 6, 48);
}

static inline void lamp(Light *s, float r, float g, float b) {
    /* Conservatively resolve repeated atlas coordinates, independent of
     * triangle order. A roof or a wet surface has the final veto. */
    if (r>=13) s->state=3;
    if (r > s->r) s->r = (byte)clamp(r,0,255);
    if (g > s->g) s->g = (byte)clamp(g,0,255);
    if (b > s->b) s->b = (byte)clamp(b,0,255);
}

/* State 3 records a bright original sample, even for a dimmed ornament. */
static inline void ornament(Light *s, float r, float g, float b, int roof) {
    if (roof) {
        if (r>=13) s->state=3;
    } else lamp(s,r,g,b);
}

static inline void span_light(const Area *a, const Normal *n, Light *s, float x, float z,
                              float h, int r, int g, int b) {
    const Span *v=&a->bridge;
    float u=(x-v->x)*v->dx+(z-v->z)*v->dz;
    float d=fabsf((x-v->x)*v->dz-(z-v->z)*v->dx);
    if (!v->half || fabsf(u)>v->reach || d>v->half*1.65f+2 || h<5) return;
    float bin=deck_bin(v,u);
    int j=(int)bin;
    if (j==DECK_BINS-1) j--;
    float above_deck=h-v->h-u*v->slope-mix(v->rise[j],v->rise[j+1],bin-j);
    float edge=ramp(d/v->half,.48f,.92f);
    float paint=ramp(r-(g+b)*.5f,9,52);
    float face=ramp(.96f-fabsf(n->y)/n->length,.02f,.63f);
    float period=(fabsf(v->dx)>fabsf(v->dz) ?
                 (a->east+x*a->dx*a->span):(a->south-z*a->dz*a->span))*17;
    float pool=ramp(.5f-fabsf(fract(period)-.5f),0,.49f);
    float deck=ramp(12-fabsf(above_deck),0,8);
    float white=deck*(26+edge*(141+102*pool));
    float warm=deck*edge*43+paint*62;
    float metal=face*ramp((float)r,5,113)*(155+paint*36);
    float glow=(1-deck)*(metal+warm)*(.63f+.37f*pool);
    lamp(s,white+glow,white*.76f+glow*(.87f-.39f*paint),
         white*.42f+glow*(.74f-.52f*paint));
}

/* An area of several kilometres holds blobs instead of buildings. No wall
 * is steep, square or large enough for the evidence that the closer models
 * use, and it would go dark. Spread the mean light of a block of real
 * facades over everything that stands up, also over its slanted top.
 * Flat roofs, trees and water stay dark. */
static inline void distant(const Area *a, const Normal *n, const Block *site, float x, float z,
                           float h, int r, int b, Light *s) {
    float slope=fabsf(n->y)/n->length;
    float side=ramp(.988f-slope,0,.14f)*ramp(h,1.6f,4.5f)*(1-site->foliage);
    float power=(.055f+.945f*a->strength)*side;
    if (power<.02f) { s->state=1; return; }
    int ix=(int)floor32((a->east+x*a->dx*a->span)*183.f);
    int iz=(int)floor32((a->south-z*a->dz*a->span)*183.f);
    /* Bright and dark blocks, then clusters of rooms within them. */
    float share=(noise(ix/22,iz/22,3)&255)/255.f;
    uint32_t seed=noise(ix/3,iz/3,(int)(h*.2f));
    float rooms=(seed&255)/255.f;
    float tall=ramp(h,18,45);
    float level=DISTANT(a->span)*power*(.30f+1.05f*share*share)*(.55f+.9f*rooms*rooms)*(1-.45f*tall);
    level=lower(level,150);
    float cool=clamp(tall*.45f+((seed>>8)&63)/210.f+ramp((float)b-r,-6,22)*.2f,0,1);
    lamp(s,level*mix(1,.81f,cool),level*mix(.69f,.93f,cool),level*mix(.41f,1,cool));
}

static inline void surface_light(const Area *a, const Normal *n, int u, int v, float x, float y,
                         float z, float coarse, Light *s STUDY_ARGS(float slope, const Usage *usage, int member)) {
    int wet;
    float h=above(a,x,y,z,&wet);
    if (h<.9f || h>1100.f) { s->state=1; return; }
    const byte *p=a->image+4*(v*a->size+u);
    int r=p[0],g=p[1],b=p[2],gray=luminance(p);
    /* Green shadows on masonry and green-tinted glazing are common.
     * Use saturated colour everywhere, weaker colour only near ground
     * when the surrounding normals do not describe a building. */
    int green=(g>r+3 && g>b+3) || (g>b+17 && r<g+6);
    if (green && g>r+18 && g>b+20) { s->state=1; return; }

    if (wet) {
        Light deck={0};
        if (a->bridge.half) span_light(a,n,&deck,x,z,h,r,g,b);
        if (deck.r) lamp(s,deck.r,deck.g,deck.b);
        else s->state=1;
        return;
    }
    const Block *site=a->blocks+block(a,x,z);
    if (green && h<29 && site->statue<.2f && (site->ordered<.63f || site->wall<50)) {
        s->state=1;
        return;
    }
    if (a->arcade.width && h>1.35f && gray>16) {
        const Arcade *line=&a->arcade;
        float u=x*line->nz-z*line->nx;
        float d=fabsf(x*line->nx+z*line->nz-line->offset);
        float depth=line->crest-y;
        if (d<line->width+.55f && u>line->start && u<line->end &&
            depth>-.8f && depth<60) {
            /* With the exported clockwise winding the cross product
             * points into the stone. A horizontal soffit faces down
             * above the opening. Keep the top and low clutter dark. */
            if (n->y<-.946f*n->length || (n->y>=.946f*n->length &&
                (h<9 || depth<.9f || depth>.50f*h || d>line->width))) {
                s->state=1;
                return;
            }
            int j=pier_at(u);
            float post=line->piers[j]+.32f*(line->piers[j-1]+line->piers[j+1]);
            float high=ramp(h/(h+depth),.48f,.73f);
            float solid=ramp(post,.2f,3.2f);
            float face=fabsf(line->nx*n->x+line->nz*n->z)/n->length;
            float narrow=ramp(line->width+.28f-d,0,.68f);
            /* Light from below reaches both the inner pier faces and
             * the curved intrados. On the outside it fades toward the
             * upper course. Require a support beneath the lower walls. */
            float inside=ramp(.89f-face,.06f,.67f)*ramp(depth,.65f,2.45f);
            float low=solid*narrow*ramp(h,2,5)*(.68f+.32f*ramp(face,.35f,.85f));
            float up=mix(low,ramp(line->width+.55f-d,0,.75f),high);
            /* Retain the warm mineral tint of sunlit stone and compensate
             * for the blue daylight cast inside shadowed openings. */
            float red=ramp(r-.7f*g-.3f*b,0,19);
            float shade=ramp(b-r,3,19)*ramp(132-gray,5,65);
            float warm=higher(red,.76f*shade);
            float relief=.19f+.81f*ramp(gray,20,158);
            relief=mix(relief,.63f+.24f*ramp(gray,20,100),shade);
            float arch=inside*ramp(h/(h+depth),.27f,.66f);
            float light=(.20f+.80f*a->strength)*up*relief*
                        (56+163*ramp(depth,1,16)+185*arch+32*solid);
            lamp(s,light*(1+.13f*warm),light*(.84f-.18f*warm),light*(.66f-.215f*warm));
            return;
        }
    }
    /* A raised stone sculpture can have folds in all orientations. Keep
     * its silhouette continuous but never illuminate a flat roof or base. */
    if (site->statue>.02f && h>2.4f && h<105 && gray>45 &&
        fabsf(n->y)<.999f*n->length && (site->foliage<.6f || h>15)) {
        float exposure=(.17f+.83f*a->strength)*site->statue*ramp(h,2.4f,8.5f);
        float relief=.33f+.67f*sqrtf(ramp(gray,40,218));
        float glow=exposure*relief*(152+66*ramp(h,10,25));
        lamp(s,glow,glow*.95f,glow*.92f);
        return;
    }
    if (a->venue && site->panel==2 && n->y<-.91f*n->length && h>26 && h<105 &&
        r>60 && b>r+13 && g>r+4 && b>g+4) {
        /* Transmitted light follows the visible panels. No event imagery. */
        float power=a->strength*ramp(gray,69,178)*ramp(b-r,13,34);
        lamp(s,power*35,power*62,power*116);
        return;
    }
    if (a->span>1) { distant(a,n,site,x,z,h,r,b,s); return; }
    if (fabsf(n->y)>=.946f*n->length || site->foliage>=.92f) { s->state=1; return; }
#if !AO_NIGHT_STUDY
    float slope=fabsf(n->y)/n->length;
#endif
    float flat=ramp(.63f-slope,0,.42f);
    float mass=higher(n->length*.5f,site->wall);
    float built=ramp(mass,10,70)*(.35f+.65f*ramp(site->ordered,.16f,.68f));
    float top=higher(h,site->top);
    float tall=ramp(top,18,38);
    float score=flat*higher(built,tall*.77f);
    float ambient=(.055f+.945f*a->strength)*ramp(h,.95f,2.1f)*(1-site->foliage);

    /* Floodlighting reveals the photographed relief. Preserve dark arches
     * and recesses. Only a warm, elevated, sloping surface can be a dome. */
    float civic=site->stone*ramp(92-top,0,44);
    if (civic>.03f && gray>21) {
        float dome=site->dome*ramp(h,12,21)*ramp((float)r-b,4,31)*ramp((float)g-b,-8,8);
        float red=ramp((float)r-g,18,52)*ramp(slope,.15f,.46f);
        float masonry=ramp(.93f-slope,0,.32f)*ramp(mass,3,27)*ramp(top,3,10);
        float distance=(a->east+a->south+x*a->dx*a->span-z*a->dz*a->span)*74.f;
        float pool=.59f+.41f*ramp(.5f-fabsf(fract(distance)-.5f),0,.42f);
        /* Keep the relief of the masonry without baking daytime shadow
         * a second time into the floodlight. Keep black voids dark. */
        float material=ramp(gray,21,48)*(.42f+.58f*sqrtf(ramp(gray,29,192)));
        float wash=civic*ambient*material*masonry*pool*(181+75*ramp(h,2,16));
        float gold=civic*ambient*dome*(68+186*ramp(r,59,189));
        /* Tall pale shells and clerestories above the main roofline. */
        float shell=civic*ambient*ramp(h,14,28)*ramp(gray,117,205)*
                    ramp(.97f-slope,0,.24f)*ramp(slope,.12f,.6f);
        wash=higher(wash,shell*182);
        float warm=clamp(.08f+(r-b)*.0065f,-.08f,.36f);
        wash*=(1-.93f*dome)*(1-.85f*red);
        lamp(s,higher(wash,gold),higher(wash*(.96f-warm*.45f),gold*.67f),
             higher(wash*(.94f-warm),gold*.22f));
    }
    /* Glazing is wrong for open steelwork. Recover warm metal, white
     * masonry or cool silver from the photographed material, using the
     * nearest real ledges and relief. Never apply this to flat terrain. */
    if (site->spire>.05f && h>4 && gray>16) {
        float iron=ramp((float)r-b,-4,23);
        float red=ramp((float)r-g,33,79);
        float silver=ramp((float)b-r,-2,10)*ramp(site->peak,108,210);
        float trim=.68f+.32f*ramp(.5f-fabsf(fract(h/13)-.5f),.15f,.48f);
        float frame=ramp(h,4,27)*ramp(.98f-slope,0,.36f);
        float light=site->spire*ambient*frame*trim*(132+196*ramp(gray,21,157));
        if (site->broad_top) {
            if (light*(1-.38f*silver)>=13) s->state=3;
            light*=.8f*ramp(h/site->peak,.75f,.90f);
        }
        lamp(s,light*(1-.38f*silver),light*(.92f-.23f*iron-.21f*red),
             light*(.87f-.52f*iron-.16f*red+.18f*silver));
    }
    if (site->arena>.03f && h>7) {
        /* The seating bowl and grass are dark outside special events. */
        float edge=site->arena*ambient*ramp(h,7,19)*ramp(69-h,0,16);
        float material=ramp(gray,17,42)*(.43f+.57f*sqrtf(ramp(gray,28,171)));
        float ring=edge*material*ramp(.98f-slope,0,.25f);
        lamp(s,ring*185,ring*192,ring*202);
    }
    if (site->high>.12f && site->tower && h>85) {
        const Tower *t=a->towers+site->tower-1;
        float crown=ramp(h/t->shoulder,.905f,1.022f);
        float trim=crown*site->high*ambient*ramp(1-slope,.04f,.35f);
        float light=trim*(41+208*ramp(gray,32,135));
        float warmth=ramp((float)r-b,-3,19);
        /* Stop only the decorative wash. Inset floors still get windows. */
        int roof=t->roof && y+a->bias>=t->roof;
        ornament(s,light*(.83f+.17f*warmth),light*.935f,light*(1-.25f*warmth),roof);
    }
    if (score<.12f || (gray<12 && tall<.3f)) return;
    /* Only reduce ordinary room lighting. A verified landmark, span or
     * arcade keeps its own treatment among trees. */
    float likelihood=score*ambient*(1-site->cliff)*(1-site->statue)*(1-site->shade);
    if (likelihood<.015f) return;
    float east=(a->east+x*a->dx*a->span)*183.f;
    float north=(a->south-z*a->dz*a->span)*183.f;
    int ix=(int)floor32(east),iz=(int)floor32(north);
    int axis=fabsf(n->x)>fabsf(n->z);
    float along=axis?north:east;
    float storey=(h-.35f)/3.25f;
    float center=y+a->altitude+(0.5f-fract(storey))*3.25f;
    float measured=0, opening=0;
    if (site->tower) {
        Tower *t=a->towers+site->tower-1;
        float height=y+a->bias;
        int j=(int)(4*height);
        if (t->measured && j>=0 && j<SLICES && t->base[j]>8 && t->weight[j]>0) {
            storey=t->sum[j];
            center=t->weight[j]+a->altitude-a->bias;
            float dark=ramp(t->base[j]-gray,-9,13);
            float stripe=ramp(1-t->band[j],.04f,1.44f);
            opening=dark*stripe;
            measured=ramp(h,13,25);
        }
        if (t->cornice && site->high>.08f) {
            float trim=ramp(1.12f-fabsf(height-t->cornice+.65f),0,.75f);
            float edge=trim*likelihood*site->high*168;
            ornament(s,edge*.82f,edge*.91f,edge,t->roof && height>=t->roof);
            if (t->uplight && t->cornice<=t->mast && height<=t->cornice &&
                t->cornice-height<3 && (x-t->tx)*(x-t->tx)+(z-t->tz)*(z-t->tz)<21*21) {
                byte vote=s->state;
                lamp(s,137*ambient,178*ambient,220*ambient);
                s->state=vote;
            }
        }
    }
    int floor=(int)floor32(center/3.25f);
    uint32_t seed=noise(ix,iz,floor), group=noise(ix/4,iz/4,floor);
    float office=tall*(.66f+.34f*ramp((float)b-r,-16,15));
    uint32_t block_floor=noise(ix/22,iz/22,floor);
    float share=(block_floor&255)/255.f;
    float occupancy=mix(.19f+.145f*a->strength,.19f+.53f*share*share,office);
    float test=mix((seed&255)/255.f,(group&255)/255.f,.8f*office);
    float pane_along=along;
#if AO_NIGHT_STUDY
    float palette=0;
    if (usage && slope<.28f && !green && !cool_leaves(r,g,b) &&
        !site->shade && !site->foliage && !site->cliff && !special_wall(site)) {
        palette=usage->palette;
        if (member) rooms(usage,member,x,y,z,measured,center-a->altitude,
                          &pane_along,&storey,&share,&occupancy,&test);
    }
#endif
    float chance=occupancy*(1-.77f*civic)*(1-.85f*site->spire)*(1-.72f*site->arena);
    /* At close range prefer photographed recesses to invented windows on
     * pale masonry. Uniform cladding gets fewer lit rooms. The low-detail
     * fallback, glass towers and measured storeys keep their own signal. */
    float surface=0, aperture=0;
    if (site->samples>0 && !measured && coarse<1 && top<38) {
        surface=site->samples*(1-tall)*ramp(1-slope,.59f,.89f)*(1-civic)*
                (1-site->arena)*(1-coarse);
        /* Do not treat uniformly blue glazing like an opaque white shed. */
        surface*=1-ramp(b-r,12,32)*ramp(g-r,3,15)*(1-site->variation);
        aperture=ramp(site->tone-gray,10,49)*site->variation;
        float ground=1-ramp(h,2.7f,4.8f);
        chance=clamp(chance*(1+surface*(.22f*aperture-.4f*(1-site->variation)))+
                     .13f*surface*aperture*ground,0,1);
    }
    /* A large undersampled texel can cover an entire floor. Fade a single
     * resolved window towards the mean of a room group on these surfaces.
     * Leave the unused part of a dark wall black. */
    if (test<chance || (coarse>.02f && test<chance+.24f*coarse)) {
        /* Group-only light starts at zero and needs no pane or contrast. */
        float light=0;
        if (test<chance) {
            float row=ramp(.336f-fabsf(fract(storey)-.51f),0,.115f);
            float bay=ramp(.355f+office*.06f-fabsf(fract(pane_along)-.5f),0,.11f);
            float local=contrast(a,u,v,gray);
            float glass=higher(local,ramp(176.f-gray,0,104));
            light=(.35f+.65f*glass)*higher(row*bay,local*.73f);
            if (surface>0) {
                float pane=higher(aperture,local);
                float opening_light=higher(light*(.14f+.98f*pane),pane*(.30f+.57f*row));
                light=mix(light,opening_light,surface);
            }
            if (measured>0) {
                /* Glazing texture and actual floor contrast take precedence over
                 * the generic bay mask when mullions are visible. */
                light=mix(light,opening*(.82f+.18f*row)*(.86f+.14f*bay),measured);
            }
        }
        if (coarse>.0f) {
            float group_light=chance*(.56f+.56f*share);
            light=mix(light,group_light,coarse*.91f);
        }
        float level=(147+((seed>>8)&63)+office*61)*likelihood*light;
        float cool=clamp(office*.58f+((group>>8)&63)/233.f+((seed>>16)&31)/170.f,0,1);
        float red=level*mix(1,.81f,cool), green_light=level*mix(.67f,.93f,cool);
        float blue=level*mix(.38f,1,cool);
#if AO_NIGHT_STUDY
        if (palette) tinted_lamp(s,red,green_light,blue,palette);
        else
#endif
        {
            /* Give some upper floors warmer rooms. Use independent bits
             * for the two facade axes, stable across atlas and cell cuts.
             * Leave dim samples alone so no light-map vote can change. */
            if (level>20 && level<255 && office>.5f && !civic && !site->spire && !site->arena) {
                float district=(noise(ix/64,iz/64,0)&255)/255.f;
                float rank=((block_floor>>(axis?8:16))&255)/255.f;
                float warm=ramp(.18f+.20f*district+.14f*ramp(h,24,110)-rank,0,.24f);
                float shift=lower(255-red,.26f*level)*warm;
                /* Compensate in green for the change in squared red and
                 * blue, using the same energy approximation as the mips. */
                if (shift>0) {
                    float r2=red+shift, b2=blue-1.5f*shift;
                    green_light=sqrtf(green_light*green_light+
                        (.2126f*(red*red-r2*r2)+.0722f*(blue*blue-b2*b2))/.7152f);
                    red=r2;
                    blue=b2;
                }
            }
            lamp(s,red,green_light,blue);
        }
    }
    /* The ground glow ends at 8 m. The stone wash ends at a texel
     * height of 34 m or a block top of 47 m, whichever applies first. */
    if (h>=8 && (gray<=126 || r-b<=-9 || h>=34 || top>=47 || mass<=42)) return;
    float pale=ramp(gray,126,193)*ramp((float)r-b,-9,10);
    float stone=pale*ramp(mass,42,155)*ramp(top,6,13)*(1-ramp(top,25,47));
    float pool=ramp(.48f-fabsf(fract(along*.265f)-.5f),0,.42f);
    float wash=likelihood*(20*ramp(8-h,0,7)+stone*(25+53*pool)*ramp(34-h,0,22));
    wash*=1-.72f*surface*(1-site->variation)*ramp(h,2,5);
    lamp(s,wash,wash*.735f,wash*.445f);
}

/* Preserve the old material's admission vote even on a shared atlas.
 * A single red texel must never allocate a new texture. */
static inline void shade(const Area *a, const Normal *n, int u, int v, float x, float y,
                         float z, float coarse, Light *s STUDY_ARGS(float slope, const Usage *usage, int member)) {
    const Tower *t=NULL;
    float height=y+a->bias;
    if (height>=a->first_mast) {
        int index=a->blocks[block(a,x,z)].tower;
        if (index) t=a->towers+index-1;
    }
    if (!t || !t->mast || height<t->mast || height>t->tip+1 ||
        (x-t->tx)*(x-t->tx)+(z-t->tz)*(z-t->tz)>6*6) {
        surface_light(a,n,u,v,x,y,z,coarse,s STUDY_ARGS(slope,usage,member));
        return;
    }
    Light old={0,0,0,s->state};
    surface_light(a,n,u,v,x,y,z,coarse,&old STUDY_ARGS(slope,usage,member));
    if (old.state==1) { s->state=1; return; }
    float length=t->tip-t->mast;
    float foot=t->uplight?1-ramp(height-t->mast,0,.62f*length):0;
    /* Shared world elevations keep the 18 m spacing through cuts.
     * 120 m is a visual threshold for tall skyline features. */
    float step=fabsf(fract((y+a->altitude)/18+.5f)-.5f)*18;
    if (t->top>=120 && (t->tip-height<1.6f ||
        (step<.85f && t->tip-height>7 && height-t->mast>3)))
        lamp(s,248,26,15);
    else lamp(s,56*foot,69*foot,84*foot);
    s->state=old.state;
}

/* Shade ordinary faces immediately. Only a triangle receiving a new
 * material needs its UV ownership checked first. Resolve deferred faces
 * against the untouched state of the ordinary material, including vetoes.
 * This avoids rasterising a whole city twice to change a few windows. */
static int raster(const Area *a, const float *xyz, const float *uv,
                  const int *idx, int count, Light *lights, int side STUDY_ARGS(const Usage *usage, int deferred)) {
    int stride=a->size/side;
    int64_t budget = (int64_t)side*side*64+count*16;
    int plain_roofs=!a->venue && !a->bridge.half && !a->sculpted && !a->arcade.width;
#if AO_NIGHT_STUDY
    const int *indices=idx;
    int sparse=deferred && !usage->palette;
    int next=0, hits=0, total=sparse?usage->count:count;
    for (int f=0;f<total;f++) {
        int t=sparse?usage->faces[f].triangle:f;
        idx=indices+3*t;
        int member=0;
        CachedFace *cache=NULL;
        if (usage && next<usage->count && usage->faces[next].triangle==t) {
            member=usage->faces[next].member;
            if (usage->cache) cache=usage->cache+next;
            next++;
        }
        int accepted=member && usage->walls[member].accepted;
        int survey=accepted || (usage && usage->palette);
#else
    for (int t=0; t<count; ++t,idx+=3) {
#endif
        const float *p=xyz+3*idx[0], *q=xyz+3*idx[1], *r=xyz+3*idx[2];
#if AO_NIGHT_STUDY
        /* A cached face is an accepted wall (slope <= .28), never a roof.
         * The first pass already charged its entire box to the UV budget. */
        if (cache && deferred && cache->end>=0) {
            while (hits<cache->end) {
                UVHit hit=usage->hits[hits++];
                int at=hit.j*side+hit.i;
                Light *s=lights+at;
                const Usage *material=material_at(usage,at,s);
                if (s->state==1) continue;
                s->state|=2;
                float a1=hit.a1, a2=hit.a2, a0=1-a1-a2;
                shade(a,&cache->n,hit.i*stride+stride/2,hit.j*stride+stride/2,
                      a0*p[0]+a1*q[0]+a2*r[0], a0*p[1]+a1*q[1]+a2*r[1],
                      a0*p[2]+a1*q[2]+a2*r[2],cache->coarse,s,cache->slope,material,member);
            }
            continue;
        }
        if (deferred) cache=NULL;  /* Uncached face, rescan below. */
        if (cache) cache->end=hits;  /* Includes empty UVs. */
#endif
        float x0=uv[2*idx[0]]*side, y0=(1-uv[2*idx[0]+1])*side;
        float x1=uv[2*idx[1]]*side, y1=(1-uv[2*idx[1]+1])*side;
        float x2=uv[2*idx[2]]*side, y2=(1-uv[2*idx[2]+1])*side;
        int l=(int)higher(0,ceil32(lower(x0,lower(x1,x2))-.5f));
        int b=(int)higher(0,ceil32(lower(y0,lower(y1,y2))-.5f));
        int h=(int)lower(side-1,floor32(higher(x0,higher(x1,x2))-.5f));
        int k=(int)lower(side-1,floor32(higher(y0,higher(y1,y2))-.5f));
        if (l>h || b>k) continue;
        x1-=x0; y1-=y0; x2-=x0; y2-=y0;
        float det = x1*y2-x2*y1;
        if (fabsf(det)<.000001f) continue;
        /* On a small atlas many faces cannot reach a texel centre.
         * Only compute their 3D normals once there is a box to scan. */
        Normal n=normal(p,q,r);
        if (n.length < .00001f) continue;
        int roof=fabsf(n.y) >= (a->span>1 ? .988f : .946f)*n.length;
        budget-=(h-l+1)*(k-b+1);
        if (budget<0) return 0;
        float d=1.f/det;
#if AO_NIGHT_STUDY
        int reserved=member && usage->walls[member].landmark;
        if (!deferred && usage && usage->palette && !reserved)
            reserved=special_wall(a->blocks+block(a,(p[0]+q[0]+r[0])/3,(p[2]+q[2]+r[2])/3));
        if (!accepted) member=0;
#endif
        /* Square metres represented by one light texel on this triangle. */
        float coarse=ramp(n.length*fabsf(d),1.65f,16.f);
#if AO_NIGHT_STUDY
        /* One division per face instead of one per shaded texel. */
        float slope=fabsf(n.y)/n.length;
        if (cache) {
            /* Reserve for the worst case before recording any of this face.
             * A later, smaller face can still use the remaining space. */
            if ((h-l+1)*(k-b+1)>usage->capacity-hits) {
                cache->end=-1;
                cache=NULL;
            } else {
                cache->n=n;
                cache->coarse=coarse;
                cache->slope=slope;
            }
        }
#endif
        for (int j=b; j<=k; ++j) {
            float v=j+.5f-y0;
            for (int i=l; i<=h; ++i) {
                float u=i+.5f-x0;
                float a1=(u*y2-v*x2)*d, a2=(v*x1-u*y1)*d, a0=1-a1-a2;
                if (a0<-.00001f || a1<-.00001f || a2<-.00001f) continue;
                Light *s=lights+j*side+i;
#if AO_NIGHT_STUDY
                int at=j*side+i;
                if (survey && !deferred) {
                    /* Only v6 surveys chart ownership. Shared triangle edges
                     * on the same wall are fine. Overlapping interiors or
                     * conflicting uses retain the original material rules. */
                    uint16_t *owner=usage->owners+at;
                    int inside=a0>.00001f && a1>.00001f && a2>.00001f;
                    int tag=reserved?UINT16_MAX:member+1;
                    if (*owner && (*owner!=tag || inside)) *owner=UINT16_MAX;
                    else *owner=tag | (inside || *owner ? 0x8000:0);
                    if (cache) usage->hits[hits++]=(UVHit){a1,a2,i,j};
                    continue;
                }
                const Usage *material=deferred?material_at(usage,at,s):NULL;
#endif
                if (roof && plain_roofs) { s->state=1; continue; }
                if (s->state==1) continue;
                s->state|=2;
                shade(a,&n,i*stride+stride/2,j*stride+stride/2,
                      a0*p[0]+a1*q[0]+a2*r[0], a0*p[1]+a1*q[1]+a2*r[1],
                      a0*p[2]+a1*q[2]+a2*r[2],coarse,s STUDY_ARGS(slope,material,member));
            }
        }
#if AO_NIGHT_STUDY
        if (cache) cache->end=hits;
#endif
    }
    return 1;
}

static int resolve(const Light *samples, int side, byte *dst) {
    int bright=0;
    for (int i=0; i<side*side; i++,dst+=4) {
        dst[3]=255;
        const Light *p=samples+i;
        if (p->state>=2) {
            dst[0]=p->r; dst[1]=p->g; dst[2]=p->b;
            bright+=p->state==3;
        } else if (!p->state && i>=side && i<side*(side-1) && (i&(side-1)) && (i&(side-1))!=side-1) {
            /* One texel beyond the chart, never onto a vetoed surface.
             * In particular, never fill from an already padded texel. */
            int offsets[]={1,-1,side,-side};
            int r=0,g=0,b=0,count=0;
            for (int j=0;j<4;j++) {
                const Light *q=p+offsets[j];
                if (!q->state) continue;
                if (q->state>=2) { r+=q->r; g+=q->g; b+=q->b; }
                ++count;
            }
            if (count) { dst[0]=r/count; dst[1]=g/count; dst[2]=b/count; }
        }
    }
    return bright>=2?side:0;
}

/* Filter in approximate linear energy: one lit window in a 2x2 footprint
 * is half as bright in display space. Keep precision at low intensities,
 * including in the last levels where a linear 8-bit LUT loses the glow.
 * The checked output buffer has room for a half-size map and all mips. */
static void mip_chain(byte *level, int side) {
    while (side>1) {
        byte *next=level+4*side*side;
        for (int y=0;y<side;y+=2) {
            const byte *src=level+y*side*4;
            byte *out=next+y*side;
            for (int x=0;x<side;x+=2,src+=8,out+=4) {
                const byte *bottom=src+side*4;
                for (int k=0;k<3;k++) {
                    int a=src[k], b=src[k+4], c=bottom[k], d=bottom[k+4];
                    out[k]=(byte)(.5f*sqrtf((float)(a*a+b*b+c*c+d*d))+.5f);
                }
                out[3]=255;
            }
        }
        level=next;
        side/=2;
    }
}

#if AO_NIGHT_STUDY
static int bake_map(const float *xyz, const float *uv, int vertices, const int *idx, int triangles,
                    const byte *rgb, int size, const float *heights, const byte *wet, int grid,
                    const float *layout, float strength, byte *out, const float *marks, int count,
                    const float *uses, int use_count, float palette, byte *matched) {
#else
EXPORT int ao_night_v5(const float *xyz, const float *uv, int vertices, const int *idx, int triangles,
                       const byte *rgb, int size, const float *heights, const byte *wet, int grid,
                       const float *layout, float strength, byte *out, const float *marks, int count) {
#endif
    if (count<0 || count>MAX_MARKERS || (count && !marks)) return -1;
    for (int i=0;i<count*5;i++) if (!isfinite(marks[i]) || fabsf(marks[i])>4000) return -1;
    for (int i=0;i<count;i++) if (marks[5*i+3]<1) return -1;
    if (!xyz || !uv || !idx || !rgb || !heights || !wet || !layout || !out ||
        vertices<3 || vertices>340000 || triangles<1 || triangles>240000 ||
        (size!=512 && size!=1024 && size!=2048) || (grid!=3 && grid!=15) ||
        !(strength>=0 && strength<=1)) return -1;
    for (int i=0;i<9;i++)
        if (!isfinite(layout[i]) || fabsf(layout[i])>20000) return -1;
    if (layout[0]<1 || layout[1]<1 || layout[5]<=0 || layout[5]>1 ||
        layout[8]<=0 || layout[8]>4) return -1;
    for (int i=0;i<grid*grid;i++)
        if (!isfinite(heights[i]) || fabsf(heights[i])>20000) return -1;
    for (int i=0;i<vertices*3;i++)
        if (!isfinite(xyz[i]) || fabsf(xyz[i])>20000) return -1;
    for (int i=0;i<vertices*2;i++)
        if (!(uv[i]>=-.001f && uv[i]<=1.001f)) return -1;
    for (int i=0;i<triangles*3;i++) if ((unsigned)idx[i]>=(unsigned)vertices) return -1;

    Area a = {heights, wet, rgb, grid, size,
              (int)clamp(layout[0]/12,3,160), (int)clamp(layout[1]/12,3,160),
              1.f/layout[0],1.f/layout[1],layout[2],layout[3],layout[4],layout[5],
              layout[6],layout[7],layout[8],strength,NULL,NULL,0,layout[2]-10*floor32(heights[grid*grid/2]*.1f),{.half=0},0,0,{.width=0},20000};
    int side=size/2;
    a.blocks=calloc((size_t)a.columns*a.rows,sizeof(Block));
    Light *samples=NULL;
    int result=-1;
    if (a.blocks) {
        a.towers=calloc(MAX_TOWERS,sizeof(Tower));
        if (a.span<=1) {
            for (int j=0;j<count;j++) if (marks[j*5+2]==6) a.venue=1;
        }
#if AO_NIGHT_STUDY
        Usage *usage=NULL;
        if ((use_count || palette) && a.span<=1)
            usage=prepare_usage(&a,triangles,uses,use_count,palette,matched);
#endif
        survey(&a,xyz,uv,idx,triangles STUDY_ARGS(usage));
        locate(&a,marks,count);
        find_span(&a,xyz,idx,triangles,marks,count);
        a.arcade=find_arcade(&a,xyz,idx,triangles,marks,count);
        sample_rows(&a,xyz,uv,idx,triangles,marks,count,vertices);
        int landmark=(a.bridge.half>0 || a.arcade.width>0) && size>512 && a.span<=1;
        if ((count || a.count) && size>512 && a.span<=1) {
            for (int i=0;i<a.rows*a.columns;++i) {
                Block *b=a.blocks+i;
                if (b->wall>50 && b->foliage<.4f && ((b->stone>.52f && b->top>9) ||
                    (b->high>.34f && b->top>32) || (b->spire>.24f && b->top>7) || (b->statue>.33f && b->top>7))) { landmark=1; break; }
            }
        }
        if (!landmark) side/=2;
        samples=calloc((size_t)side*side,sizeof(Light));
#if AO_NIGHT_STUDY
        if (samples) usage=finish_usage(&a,usage,use_count,side);
        if (samples && raster(&a,xyz,uv,idx,triangles,samples,side,usage,0) &&
            (!usage || raster(&a,xyz,uv,idx,triangles,samples,side,usage,1)))
            result=resolve(samples,side,out);
        free_usage(usage);
#else
        if (samples && raster(&a,xyz,uv,idx,triangles,samples,side))
            result=resolve(samples,side,out);
#endif
    }
    if (result>0) mip_chain(out,result);
    free(a.towers);
    free(samples);
    free(a.blocks);
    return result;
}

#if AO_NIGHT_STUDY
EXPORT int ao_night_v5(const float *xyz, const float *uv, int vertices, const int *idx, int triangles,
                       const byte *rgb, int size, const float *heights, const byte *wet, int grid,
                       const float *layout, float strength, byte *out, const float *marks, int count) {
    return bake_map(xyz,uv,vertices,idx,triangles,rgb,size,heights,wet,grid,layout,strength,
                    out,marks,count,NULL,0,0,NULL);
}

/* v5 followed by use_count rows of nine float32s, a signed palette and an
 * optional byte per row. Each bit marks one side used at least once. */
EXPORT int ao_night_v6(const float *xyz, const float *uv, int vertices, const int *idx, int triangles,
                       const byte *rgb, int size, const float *heights, const byte *wet, int grid,
                       const float *layout, float strength, byte *out, const float *marks, int count,
                       const float *uses, int use_count, float palette, byte *matched, int capacity) {
    if (!valid_uses(uses,use_count,palette) ||
        (matched ? capacity<use_count || capacity>MAX_USES : capacity!=0)) return -1;
    if (matched) memset(matched,0,use_count);
    return bake_map(xyz,uv,vertices,idx,triangles,rgb,size,heights,wet,grid,layout,strength,
                    out,marks,count,uses,use_count,palette,matched);
}
#endif
