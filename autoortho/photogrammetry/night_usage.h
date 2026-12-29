/* Optional static room evidence for ao_night_v6. Coordinates and dimensions
 * are metres in the fitted object's east/south frame. All scratch belongs
 * to one bake. A zero wall number always means the original facade rule. */
#define MAX_USES 128
#define USE_FIELDS 9
#define NEAR_SIDES 24

enum UseKind {
    HOME=1, APARTMENTS, OFFICE, HOTEL, HOSPITAL, RETAIL, INDUSTRIAL, SCHOOL, PARKING, MIXED
};

typedef struct {
    /* Midpoint, tangent and inward normal of one oriented footprint edge. */
    float x,z,tx,tz,nx,nz,half,tolerance,confidence,height,ground;
    int id,kind,side;
    /* Evidence from the visible part of this wall, including partial cells. */
    float start,end,top,base;
    double area;
    unsigned coverage;
    int faces,accepted,landmark;
} UseWall;

typedef struct {
    int count;
    uint16_t sides[NEAR_SIDES];
} Nearby;

/* Only triangles that won a side need a record. Keep their original order
 * and the centroid block until the landmark survey has finished. */
typedef struct {
    int triangle;
    uint16_t member, site;
} UseFace;

/* Reuse the finished neighbourhood grid for exact UV samples. Negative
 * end means this face did not fit and must use the ordinary scan again. */
typedef struct {
    Normal n;
    float coarse, slope;
    int end;
} CachedFace;

typedef struct {
    float a1, a2;
    uint16_t i, j;
} UVHit;

typedef struct {
    UseWall walls[4*MAX_USES+1];
    Nearby *grid;
    UseFace *faces;
    int count;
    CachedFace *cache;
    UVHit *hits;
    int capacity;
    uint16_t *owners;
    byte *matched;
    float palette;
} Usage;

static inline int special_wall(const Block *b) {
    return b->stone || b->high || b->spire || b->statue || b->arena || b->panel;
}

static inline int valid_uses(const float *rows, int count, float palette) {
    if (count<0 || count>MAX_USES || (count && !rows) || !(palette>=-1 && palette<=1)) return 0;
    for (int i=0;i<count;i++) {
        const float *p=rows+USE_FIELDS*i;
        for (int j=0;j<USE_FIELDS;j++) if (!isfinite(p[j])) return 0;
        if (fabsf(p[0])>4000 || fabsf(p[1])>4000 || p[2]<.01f || p[2]>4000 ||
            p[3]<.01f || p[3]>4000 || fabsf(p[4])>360 || p[5]<0 || p[5]>1100 ||
            p[6]<HOME || p[6]>MIXED || p[6]!=(int)p[6] || p[7]<0 || p[7]>1 ||
            p[8]<1 || p[8]>16777215 || p[8]!=(int)p[8]) return 0;
        for (int j=0;j<i;j++) if (p[8]==rows[j*USE_FIELDS+8]) return 0;
    }
    return 1;
}

static void clip_edge(UseWall *w, float pos, float dir, float half) {
    if (fabsf(dir)<.00001f) {
        if (fabsf(pos)>half+w->tolerance) w->end=w->start;
        return;
    }
    float p=(-half-pos)/dir, q=(half-pos)/dir;
    w->start=higher(w->start,lower(p,q));
    w->end=lower(w->end,higher(p,q));
}

/* Index sides, not building centres. A quarter may contain only the middle
 * of one long facade, with its parent ID and origin well outside the cut. */
static void index_use(const Area *a, Usage *usage, int i, const float *p) {
    if (p[7]<.65f) return;  /* Cannot win or challenge a score of .80. */
    float angle=p[4]*.01745329252f, c=cosf(angle), s=sinf(angle);
    int wet;
    float ground=above(a,p[0],0,p[1],&wet);
    for (int side=0;side<4;side++) {
        int number=4*i+side+1;
        UseWall *w=usage->walls+number;
        float sign=(side&1)?-1:1, depth=.5f*p[side<2?3:2];
        w->tx=side<2?c:-s; w->tz=side<2?s:c;
        w->nx=sign*(side<2?-s:c); w->nz=sign*(side<2?c:s);
        w->x=p[0]-depth*w->nx; w->z=p[1]-depth*w->nz;
        w->half=.5f*p[side<2?2:3];
        w->tolerance=clamp(.05f*lower(p[2],p[3]),.8f,2.f);
        w->start=-w->half; w->end=w->half;
        clip_edge(w,w->x,w->tx,.5f/a->dx);
        clip_edge(w,w->z,w->tz,.5f/a->dz);
        if (w->end-w->start<3) continue;
        w->height=p[5]; w->confidence=p[7]; w->ground=ground;
        w->kind=(int)p[6]; w->id=(int)p[8]; w->side=side;
        w->base=20000;
        float x=w->x+.5f*(w->start+w->end)*w->tx, z=w->z+.5f*(w->start+w->end)*w->tz;
        float dx=.5f*(w->end-w->start)*fabsf(w->tx)+w->tolerance;
        float dz=.5f*(w->end-w->start)*fabsf(w->tz)+w->tolerance;
        int lo=block(a,x-dx,z-dz), hi=block(a,x+dx,z+dz);
        for (int row=lo/a->columns;row<=hi/a->columns;row++)
            for (int col=lo%a->columns;col<=hi%a->columns;col++) {
                Nearby *near=usage->grid+row*a->columns+col;
                if (near->count<NEAR_SIDES) near->sides[near->count]=number;
                near->count++;
            }
    }
}

/* Match the whole final triangle to an edge. The OBJ8 cross product points
 * inward. A second lot on the back of a shared wall can veto a match but
 * can never claim the wall. Never break ties by record or triangle order. */
static int match_wall(Usage *usage, int site, Normal n, float top,
                      const float *u, const float *v, const float *w) {
    const Nearby *near=usage->grid+site;
    if (!near->count || near->count>NEAR_SIDES) return 0;
    const float *points[]={u,v,w};
    float best=0, second=0, start=0, end=0;
    int member=0;
    for (int j=0;j<near->count;j++) {
        int number=near->sides[j];
        const UseWall *edge=usage->walls+number;
        float dot=(n.x*edge->nx+n.z*edge->nz)/n.length;
        if (fabsf(dot)<.94f) continue;
        float d=0, lo=20000, hi=-20000;
        for (int k=0;k<3;k++) {
            const float *q=points[k];
            float dx=q[0]-edge->x, dz=q[2]-edge->z;
            float along=dx*edge->tx+dz*edge->tz;
            lo=lower(lo,along); hi=higher(hi,along);
            d=higher(d,fabsf(dx*edge->nx+dz*edge->nz));
        }
        /* A slightly displaced parallel outline can still challenge the
         * winner. Only one containing the face may receive a match. */
        float overhang=higher(0,higher(-lo,hi)-edge->half);
        if (d>edge->tolerance || overhang>edge->tolerance+1) continue;
        float score=edge->confidence-.16f*d/edge->tolerance-.06f*overhang-2*(1-lower(fabsf(dot),1));
        if (score>best) {
            second=best; best=score; member=dot>0 && overhang<=.25f?number:0;
            start=lo; end=hi;
        } else second=higher(second,score);
    }
    if (!member || best<.8f || best-second<.15f) return 0;
    UseWall *edge=usage->walls+member;
    float scale=16/(edge->end-edge->start);
    int left=(int)clamp((start-edge->start)*scale,0,15);
    int right=(int)clamp((end-edge->start)*scale,0,15);
    edge->coverage|=((2u<<right)-1) & ~((1u<<left)-1);
    edge->faces++;
    edge->area+=.5f*n.length;
    edge->top=higher(edge->top,top);
    edge->base=lower(edge->base,lower(u[1],lower(v[1],w[1]))+edge->ground);
    return member;
}

static int supported(const UseWall *w) {
    /* Reject a thin fence, a few isolated posts, a conflicting podium or
     * a displaced outline. Missing height supplies no positive evidence. */
    float rise=w->top-higher(0,w->base);
    if (w->landmark || w->faces<2 || w->top<3 || rise<2.4f || w->area<12 ||
        w->area<.18f*rise*(w->end-w->start)) return 0;
    if (w->height>0 && fabsf(w->height-w->top)>higher(2.5f,.22f*w->height)) return 0;
    /* Ten consecutive bins of the sixteen along the visible edge. */
    unsigned run=w->coverage;
    for (int j=1;j<10;j++) run&=w->coverage>>j;
    return run!=0;
}

static void free_usage(Usage *usage) {
    if (usage) {
        free(usage->grid);
        free(usage->faces);
        free(usage->owners);
        free(usage);
    }
}

static Usage *prepare_usage(const Area *a, int triangles, const float *rows, int count,
                            float palette, byte *matched) {
    Usage *usage=calloc(1,sizeof(Usage));
    if (!usage) return NULL;
    usage->palette=palette;
    usage->matched=matched;
    if (count) {
        usage->grid=calloc((size_t)a->columns*a->rows,sizeof(Nearby));
        /* One slot per validated triangle, at most 240000. Write only
         * winners. Failure still permits the independent palette pass. */
        if (usage->grid) usage->faces=malloc((size_t)triangles*sizeof(UseFace));
        if (usage->faces) {
            for (int i=0;i<count;i++) index_use(a,usage,i,rows+USE_FIELDS*i);
        } else if (palette) {
            free(usage->grid);
            usage->grid=NULL;
        } else {
            free_usage(usage);
            return NULL;
        }
    }
    return usage;
}

static Usage *finish_usage(const Area *a, Usage *usage, int count, int side) {
    if (!usage) return NULL;
    /* A mapped spire may cover only part of a wall. Check every winning
     * centroid after locate() and sample_rows() before accepting its side. */
    for (int i=0;i<usage->count;i++) {
        UseFace f=usage->faces[i];
        usage->walls[f.member].landmark|=special_wall(a->blocks+f.site);
    }
    for (int i=1;i<=4*count;i++) usage->walls[i].accepted=supported(usage->walls+i);
    if (!usage->palette) {
        int kept=0;
        for (int i=0;i<usage->count;i++) {
            UseFace f=usage->faces[i];
            if (usage->walls[f.member].accepted) usage->faces[kept++]=f;
        }
        usage->count=kept;
    }
    /* The neighbourhood index is dead. Reuse its single allocation for
     * face headers followed by a bounded list of texel hits. The palette
     * must still visit every face, including roofs. */
    size_t bytes=(size_t)a->columns*a->rows*sizeof(Nearby);
    size_t headers=(size_t)usage->count*sizeof(CachedFace);
    if (!usage->palette && usage->count && headers+sizeof(UVHit)<=bytes) {
        usage->cache=(void *)usage->grid;
        usage->hits=(void *)(usage->cache+usage->count);
        usage->capacity=(int)((bytes-headers)/sizeof(UVHit));
    } else {
        free(usage->grid);
        usage->grid=NULL;
    }
    if (usage->count || usage->palette) usage->owners=calloc((size_t)side*side,sizeof(uint16_t));
    if (usage->owners) return usage;
    free_usage(usage);
    return NULL;
}

/* On the first deferred hit, a previously shaded texel belongs to
 * another chart. Zero thereafter permits the same wall's shared edge. */
static inline const Usage *material_at(const Usage *usage, int at, const Light *s) {
    uint16_t *owner=usage->owners+at;
    if (*owner==UINT16_MAX) return NULL;
    if (*owner && s->state) {
        *owner=UINT16_MAX;
        return NULL;
    }
    *owner=0;
    return usage;
}

static inline float rank01(uint32_t value) {
    return (value>>8)*(1.f/16777216.f);
}

/* A representative static evening. The ID and footprint axes survive UV
 * packing, model origin changes and clipping. No date or camera state.
 * Change the probability and room grouping, leaving the photographic pane
 * mask, ambient intensity and ordinary colour calculation in charge. */
static inline void rooms(const Usage *usage, int member, float x, float y, float z, float measured,
                         float center_y, float *along, float *storey, float *share,
                         float *occupancy, float *test) {
    const UseWall *w=usage->walls+member;
    float here=(x-w->x)*w->tx+(z-w->z)*w->tz;
    if (fabsf(here)>w->half) return;
    if (usage->matched) usage->matched[(member-1)/4]|=1u<<w->side;
    float level=((measured ? center_y : y)+w->ground-.35f)/3.25f;
    int floor=floor32(level);
    if (!measured) *storey=level;
    *along=(here+w->half)/3.25f;
    int bay=floor32(*along);
    int facade=4*w->id+w->side;
    /* A common floor component, contiguous groups of bays and some
     * persistent vertical circulation. Different sides share the floor. */
    float activity=rank01(noise(w->id,0x136b,floor));
    float stack=rank01(noise(facade,bay,0x423a));
    float chance;
    int group=1;
    switch (w->kind) {
        case HOME:       group=2; chance=.20f; break;
        case APARTMENTS: group=2; chance=stack<.055f?.63f:.34f; break;
        case OFFICE:     group=3; chance=activity<.18f?.045f:(activity>.84f?.47f:.17f); break;
        case HOTEL:      chance=floor==0?.63f:(stack<.06f?.65f:.46f); break;
        case HOSPITAL:   group=3; chance=floor==0?.67f:.55f; break;
        case RETAIL:     group=2; chance=floor==0?.51f:.07f; break;
        case INDUSTRIAL: group=2; chance=floor==0?.17f:.065f; break;
        case SCHOOL:     chance=stack<.06f?.20f:.045f; break;
        case PARKING:    group=2; chance=.085f; break;
        case MIXED:      group=2; chance=floor==0?.50f:.28f; break;
        default: return;
    }
    *share=activity;
    *occupancy=lower(.75f,chance*(.80f+.40f*activity));
    *test=rank01(noise(facade,bay/group+0x2a56,floor));
}

/* Keep the same squared-channel approximation to linear light as the mip
 * chain. Limit the shift near saturation rather than clipping a channel. */
static inline void tinted_lamp(Light *s, float r, float g, float b, float palette) {
    /* Compare to what lamp() actually stores, including its truncation. */
    float red=(byte)lower(r,255), green=(byte)lower(g,255), blue=(byte)lower(b,255);
    float x=red*(1+.06f*palette), z=blue*(1-.12f*palette);
    float middle=.7152f*green*green;
    float before=.2126f*red*red+middle+.0722f*blue*blue;
    float after=.2126f*x*x+middle+.0722f*z*z;
    if (after<.01f) return;
    float scale=sqrtf(before/after);
    x*=scale; z*=scale;
    float y=green*scale;
    if (higher(x,higher(y,z))>255) lamp(s,red,green,blue);
    else lamp(s,x+.5f,y+.5f,z+.5f);
}
