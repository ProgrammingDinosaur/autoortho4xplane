/* Geometric confirmation for a dry masonry aqueduct. A point can refer to
 * a tunnel, a ruin or a water supply system. Require separate supporting
 * piers and openings below a long, nearly level coping. At close range,
 * a single two-sided pier must also have open space on both sides.
 * No work or memory on cells outside the optional landmark catalogue. */

#define DIRECTIONS 60
#define STRIPS 256
#define CROSS_STEP 4.f

typedef struct {
    float x, z, y, top, h, nx, nz, weight;
} Stone;

static inline float stone_alignment(const Stone *p, float nx, float nz) {
    return fabsf(p->nx*nx+p->nz*nz);
}

static inline int strip_at(float x, float step) {
    return (int)clamp(floor32(x/step)+STRIPS/2,0,STRIPS-1);
}

static inline int pier_at(float u) {
    return (int)clamp(floor32(u*.5f)+256,1,510);
}

static float arcade_fit(const Stone *stones, int size, float nx, float nz, float offset,
                        int detail, Arcade *out) {
    /* A fine cell is only about 38 or 76 m across. At a corner, a
     * complete pier with an opening either side can span just 16 m.
     * Measure it at 2 m and keep mass thresholds per metre of wall. */
    float step=detail?2.f:4.f;
    /* Refine the coarse vote by fitting the supporting walls. */
    for (int pass=0;pass<2;pass++) {
        double sw=0,su=0,sd=0,sud=0,suu=0;
        float limit=detail?(pass?3.4f:6.f):(pass?5.f:10.f);
        for (int i=0;i<size;i++) {
            const Stone *p=stones+i;
            float d=p->x*nx+p->z*nz-offset;
            if (fabsf(d)>limit || p->h<6 || stone_alignment(p,nx,nz)<.8f) continue;
            float u=p->x*nz-p->z*nx;
            double w=p->weight*(1-.82f*fabsf(d)/limit);
            sw+=w; su+=u*w; sd+=d*w; sud+=u*d*w; suu+=u*u*w;
        }
        if (sw<55) return 0;
        double mean=su/sw, var=suu/sw-mean*mean;
        if (var<(detail?8:38)) return 0;
        float tilt=(float)((sud/sw-mean*(sd/sw))/var);
        if (fabsf(tilt)>.24f) return 0;
        float inv=1.f/sqrtf(1+tilt*tilt),old=nx;
        nx=(nx-tilt*nz)*inv; nz=(nz+tilt*old)*inv;
        offset=(float)((offset+sd/sw-tilt*mean)*inv);
    }
    float levels[STRIPS], upper[STRIPS]={0}, lower_wall[STRIPS]={0};
    for (int i=0;i<STRIPS;i++) levels[i]=-100000;
    for (int i=0;i<size;i++) {
        const Stone *p=stones+i;
        if (fabsf(p->x*nx+p->z*nz-offset)>3.35f || p->h<6 ||
            stone_alignment(p,nx,nz)<.77f) continue;
        int j=strip_at(p->x*nz-p->z*nx,step);
        levels[j]=higher(levels[j],p->top);
    }
    /* Find a run with a consistent crest. Permit a sparse triangle at a
     * seam, but terminate on a street or a change in roof height. */
    int first=-1, last=-1, count=0;
    float crest=0;
    for (int i=0;i<STRIPS;i++) {
        if (levels[i]<-90000) continue;
        float sum=levels[i];
        int n=1, end=i;
        for (int j=i+1;j<STRIPS && j-end<=4;j++) {
            if (fabsf(levels[j]-sum/n)>2.8f) continue;
            sum+=levels[j]; end=j; n++;
        }
        if (n>count) { first=i; last=end; count=n; crest=sum/n; }
    }
    if (count<7 || count*10<5*(last-first+1)) return 0;
    float width=0,mass=0,reverse=0,elevation=0;
    for (int i=0;i<size;i++) {
        const Stone *p=stones+i;
        float d=p->x*nx+p->z*nz-offset;
        if (fabsf(d)>3.35f || stone_alignment(p,nx,nz)<.62f) continue;
        int j=strip_at(p->x*nz-p->z*nx,step);
        if (j<first || j>last) continue;
        float depth=crest-p->y, height=p->h+depth;
        if (depth< -2 || height<7) continue;
        if (depth<.27f*height) {
            if (p->nx*nx+p->nz*nz<0) reverse+=p->weight;
            elevation+=p->weight*height;
            upper[j]+=p->weight;
            mass+=p->weight; width+=d*d*p->weight;
        }
        if (depth>.54f*height && depth<.82f*height) lower_wall[j]+=p->weight;
    }
    /* Require tall paired faces on a tight axis. Use the surveyed height. */
    if (mass<count*step*4 || elevation<mass*11.8f || width>mass*2.25f ||
        lower(reverse,mass-reverse)<mass*.32f) return 0;
    int gaps=0, solid=0, runs=0, was_pier=0, before=0, after=0;
    for (int i=first;i<=last;i++) {
        int pier=lower_wall[i]>higher(.94f,upper[i]*.16f);
        if (pier && !was_pier) ++runs;
        if (pier) ++solid;
        if (!pier && upper[i]>1) {
            ++gaps;
            if (!solid) ++before;
            else ++after;
        }
        was_pier=pier;
    }
    /* The shorter exception needs one connected support with a real
     * opening on each side. Separate pieces of solid wall cannot count
     * a gap between them as the far side of the central pier. */
    int section=detail && runs==1 && before>=2 && after>=2 && elevation>mass*14 &&
                width<mass*1.2f && mass>count*step*5;
    if (step*count<26 && !section) return 0;
    if (runs<(section?1:2) || gaps<2 || solid*5>4*(last-first+1)) return 0;
    float half=clamp(1.05f+1.24f*sqrtf(width/mass),1.65f,3.45f);
    *out=(Arcade){nx,nz,offset,(first-STRIPS/2-1)*step,
                   (last-STRIPS/2+2)*step,crest,half,{0}};
    return count*sqrtf(mass);
}

static Arcade find_arcade(const Area *a, const float *xyz, const int *indices, int count,
                          const float *marks, int markers) {
    Arcade result={0};
    if (a->span>1) return result;
    int present=0;
    for (int j=0;j<markers;j++) present|=marks[5*j+2]==9;
    if (!present) return result;
    Stone *points=malloc((size_t)count*sizeof(Stone));
    float (*votes)[STRIPS]=calloc(DIRECTIONS,sizeof(*votes));
    if (!points || !votes) { free(points); free(votes); return result; }
    float sx[DIRECTIONS],sz[DIRECTIONS];
    const float rad=3.14159265f/DIRECTIONS;
    for (int i=0;i<DIRECTIONS;i++) { sx[i]=sinf(i*rad); sz[i]=cosf(i*rad); }
    int size=0;
    for (int i=0;i<count;i++,indices+=3) {
        const float *u=xyz+3*indices[0],*v=xyz+3*indices[1],*w=xyz+3*indices[2];
        Normal n=normal(u,v,w);
        if (n.length<.025f || fabsf(n.y)>.54f*n.length) continue;
        float x=(u[0]+v[0]+w[0])/3,z=(u[2]+v[2]+w[2])/3;
        float y=(u[1]+v[1]+w[1])/3;
        int wet;
        float h=above(a,x,y,z,&wet);
        if (wet || h<1.9f || h>68) continue;
        float top=higher(u[1],higher(v[1],w[1]));
        float weight=lower(n.length*.5f,43);
        points[size++]=(Stone){x,z,y,top,h,n.x/n.length,n.z/n.length,weight};
        if (h<6) continue;
        weight*=.17f+.83f*ramp(h,6,18);
        int axis=(int)floor32(atan2f(n.x,n.z)/rad+.5f);
        for (int k=-4;k<=4;k++) {
            int j=(axis+k+2*DIRECTIONS)%DIRECTIONS;
            int b=floor32((x*sx[j]+z*sz[j])/CROSS_STEP)+STRIPS/2;
            if (b>=0 && b<STRIPS) votes[j][b]+=weight;
        }
    }
    float best=0;
    for (int pass=0;pass<6 && size>0;pass++) {
        float peak=64;
        int direction=-1,strip=0;
        for (int i=0;i<DIRECTIONS;i++) for (int j=1;j<STRIPS-1;j++) {
            float score=votes[i][j]+.6f*(votes[i][j-1]+votes[i][j+1]);
            if (score<=peak) continue;
            float offset=(j+.5f-STRIPS/2)*CROSS_STEP;
            float match=0;
            for (int k=0;k<markers;k++) {
                const float *m=marks+5*k;
                if (m[2]!=9) continue;
                float distance=fabsf(m[0]*sx[i]+m[1]*sz[i]-offset);
                match=higher(match,ramp(83-distance,0,62));
            }
            score*=match;
            if (score>peak) { direction=i; strip=j; peak=score; }
        }
        if (direction<0) break;
        Arcade line={0};
        float score=arcade_fit(points,size,sx[direction],sz[direction],
                               (strip+.5f-STRIPS/2)*CROSS_STEP,a->span<=.125f,&line);
        /* Small fragments require a nearby record. At a distance,
         * reject short rows of unrelated shops on the same bearing. */
        if (score>best) {
            float middle=.5f*(line.start+line.end);
            float x=line.nx*line.offset+line.nz*middle;
            float z=line.nz*line.offset-line.nx*middle;
            for (int j=0;j<markers;j++) {
                const float *m=marks+j*5;
                if (m[2]!=9) continue;
                float along=m[0]*line.nz-m[1]*line.nx;
                float side=fabsf(m[0]*line.nx+m[1]*line.nz-line.offset);
                float limit=clamp(m[3],1,1000);
                float d=hypotf(m[0]-x,m[1]-z);
                if (side>64 || d>limit+.5f*(line.end-line.start) ||
                    (line.end-line.start<88 && d>260 && side>30)) continue;
                line.start=higher(line.start,along-limit);
                line.end=lower(line.end,along+limit);
                float length=line.end-line.start;
                if (length<(a->span<=.125f?18.f:26.f)) continue;
                /* A compact fragment has little horizontal evidence.
                 * Require both proximity and alignment with the point. */
                if (a->span<=.125f && length<32 && (d>110 || side>18)) continue;
                best=score; result=line;
                break;
            }
        }
        if (best>2400) break;
        for (int i=direction-2;i<=direction+2;i++)
            for (int j=strip-3;j<=strip+3;j++) {
                if (j<0 || j>=STRIPS) continue;
                int bin=(i<0 || i>=DIRECTIONS)?STRIPS-1-j:j;
                votes[(i+DIRECTIONS)%DIRECTIONS][bin]=0;
            }
    }
    /* Record which columns carry masonry well above the traffic. Only
     * these columns may continue down to the pavement. This keeps trees
     * and vehicles immediately below the arches in shadow. */
    if (result.width) for (int i=0;i<size;i++) {
        const Stone *p=points+i;
        float d=p->x*result.nx+p->z*result.nz-result.offset;
        float u=p->x*result.nz-p->z*result.nx;
        if (fabsf(d)>result.width || u<result.start || u>result.end ||
            stone_alignment(p,result.nx,result.nz)<.66f) continue;
        float height=p->h+result.crest-p->y;
        if (p->h<.4f*height || p->h>.64f*height || height<7) continue;
        int j=pier_at(u);
        result.piers[j]+=p->weight;
    }
    free(points);
    free(votes);
    return result;
}
