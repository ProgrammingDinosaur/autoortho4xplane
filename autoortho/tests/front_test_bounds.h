/* Accumulate the bounds of one AutoOrtho OBJ8 on the I/O thread.
   Missing, damaged or unfamiliar geometry stays on display. */
#ifndef AO_FRONT_BOUNDS_H
#define AO_FRONT_BOUNDS_H
#include <stddef.h>
#include <string.h>
#include "front.h"

typedef struct {
    int expected, count;
    int lo[3], hi[3];
    size_t used;
    char partial[256];
} FrontScan;

/* Only the fixed precision emitted by our OBJ writer. Never use the
   simulator's numeric locale. Accumulate in integer millimetres. */
static inline int front_digits(const char **p, const char *end, int limit) {
    const char *start=*p;
    int v=0;
    while (*p<end && **p>='0' && **p<='9') {
        v=10*v+**p-'0';
        if (v>limit) return -1;
        ++*p;
    }
    return *p==start ? -1 : v;
}

static inline int front_line(FrontScan *s, const char *p, size_t size) {
    const char *end=p+size;
    if (size && end[-1]=='\r') --end;
    if (size>=3 && !memcmp(p,"VT ",3)) {
        if (s->count>=s->expected) return -1;
        p+=3;
        for (int i=0; i<3; ++i) {
            int neg=p<end && *p=='-';
            p+=neg;
            int v=front_digits(&p,end,100000);
            if (v<0) return -1;
            v*=1000;
            if (p<end && *p=='.') {
                const char *frac=++p;
                int part=front_digits(&p,end,999);
                if (part<0 || p-frac!=3) return -1;
                v+=part;
            }
            if (p>=end || *p++!=' ') return -1;
            if (neg) v=-v;
            if (!s->count || v<s->lo[i]) s->lo[i]=v;
            if (!s->count || v>s->hi[i]) s->hi[i]=v;
        }
        ++s->count;
        return 0;
    }
    if (s->expected) {
        return s->count==s->expected && size>=4 && !memcmp(p,"IDX",3) ? 1 : -1;
    }
    if (size>=13 && !memcmp(p,"POINT_COUNTS ",13)) {
        p+=13;
        s->expected=front_digits(&p,end,1000000);
        return s->expected>0 && end-p>5 && !memcmp(p," 0 0 ",5) ? 0 : -1;
    }
    return (!size || *p=='\r' || (size==1 && *p=='I') ||
            (size>=3 && (!memcmp(p,"800",3) || !memcmp(p,"OBJ",3))) ||
            (size>=8 && !memcmp(p,"TEXTURE",7))) ? 0 : -1;
}

/* 0 for an incomplete record, 1 for all vertices read, -1 on error. */
static inline int front_scan(FrontScan *s, const char *p, size_t n) {
    while (n) {
        const char *nl=memchr(p,'\n',n);
        size_t len=nl ? (size_t)(nl-p) : n;
        const char *line=p;
        if (len>sizeof s->partial-s->used) return -1;
        if (!nl || s->used) {
            memcpy(s->partial+s->used,p,len);
            s->used+=len;
            if (!nl) return 0;
            line=s->partial;
        }
        int done=front_line(s,line,s->used ? s->used : len);
        if (done) return done;
        s->used=0;
        n-=len+1;
        p=nl+1;
    }
    return 0;
}

static inline FrontBox front_result(const FrontScan *s) {
    FrontBox box;
    for (int i=0; i<3; ++i) {
        box.center[i]=(s->hi[i]+s->lo[i])*.0005;
        box.extent[i]=(s->hi[i]-s->lo[i])*.0005;
    }
    return box;
}
#endif
