/* Exact tests on the viewer's integer grid. No floating point tolerances. */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#define API __declspec(dllexport)
#else
#define API
#endif

/* Decode the same unsigned 16-bit values as coverage_map._numbers. */
static int number(const uint8_t **cursor, const uint8_t *end) {
    unsigned value = 0;
    for (unsigned shift = 0; shift < 70 && *cursor < end; shift += 7) {
        unsigned byte = *(*cursor)++;
        unsigned bits = byte & 127;
        if (shift < 16)
            value |= bits << shift;
        else if (bits)
            return -1;
        if (byte < 128)
            return value <= 65535 ? (int)value : -1;
    }
    return -1;
}

API int unpack16(const uint8_t *data, int size, int64_t *out, int capacity) {
    const uint8_t *end = data + size;
    int count = 0;
    while (data < end) {
        int value = number(&data, end);
        if (value < 0 || count >= capacity)
            return -1;
        out[count++] = value;
    }
    return count;
}

typedef struct { int x, y; } Point;
enum { EXTENT = 8192, PAD = 64, MAX_POINTS = 65536 };

static int64_t cross(Point a, Point b, Point c) {
    return (int64_t)(b.x-a.x)*(c.y-a.y) - (int64_t)(b.y-a.y)*(c.x-a.x);
}

/* Separating axes are x, y and the three triangle edge normals.
   A shared edge or point contributes no area. */
static int intersects(Point a, Point b, Point c) {
    if ((a.x <= 0 && b.x <= 0 && c.x <= 0) ||
        (a.y <= 0 && b.y <= 0 && c.y <= 0) ||
        (a.x >= EXTENT && b.x >= EXTENT && c.x >= EXTENT) ||
        (a.y >= EXTENT && b.y >= EXTENT && c.y >= EXTENT))
        return 0;
    for (int i = 0; i < 3; ++i) {
        Point far = {b.y < a.y ? EXTENT : 0, b.x > a.x ? EXTENT : 0};
        if (cross(a, b, far) <= 0)
            return 0;
        Point tmp = a;
        a = b;
        b = c;
        c = tmp;
    }
    return 1;
}

/* Two triangles certify full coverage only if they partition an enclosing
   rectangle along a diagonal. Overlapping triangles cannot pass this test. */
static int rectangle(const Point p[6]) {
    int left = p[0].x, right = left, bottom = p[0].y, top = bottom;
    for (int i = 1; i < 6; ++i) {
        if (p[i].x < left) left = p[i].x;
        if (p[i].x > right) right = p[i].x;
        if (p[i].y < bottom) bottom = p[i].y;
        if (p[i].y > top) top = p[i].y;
    }
    if (left > 0 || bottom > 0 || right < EXTENT || top < EXTENT)
        return 0;
    int masks[2] = {0, 0};
    for (int i = 0; i < 6; ++i) {
        if ((p[i].x != left && p[i].x != right) ||
            (p[i].y != bottom && p[i].y != top))
            return 0;
        int corner = (p[i].x == right) + 2*(p[i].y == top);
        masks[i/3] |= 1 << corner;
    }
    int common = masks[0] & masks[1];
    return (masks[0] | masks[1]) == 15 && (common == 9 || common == 6);
}

/* Output triangle count and an upper bound on twice the clipped area.
   Return -1 invalid, 0 degenerate, 1 outside, 2 intersects, 3 full. */
API int classify(const uint8_t *vertices, int nv, const uint8_t *indices, int ni,
                 int64_t result[2]) {
    const uint8_t *end = vertices + nv;
    int capacity = nv/2 < MAX_POINTS ? nv/2 : MAX_POINTS;
    Point *points = malloc(sizeof(Point)*(size_t)capacity);
    if (!points)
        return -1;
    int count = 0, status = -1;
    Point point = {0, 0};
    while (vertices < end) {
        int dx = number(&vertices, end), dy = number(&vertices, end);
        if (dx < 0 || dy < 0 || count >= capacity)
            goto done;
        point.x += (dx & 1) ? -dx-1 : dx;
        point.y += (dy & 1) ? -dy-1 : dy;
        if (point.x < -PAD || point.y < -PAD ||
            point.x > EXTENT+PAD || point.y > EXTENT+PAD)
            goto done;
        points[count++] = point;
    }
    if (count < 3 || ni == 0)
        goto done;
    end = indices + ni;
    int triangles = 0, kind = 0;
    int64_t upper = 0;
    Point pair[6];
    while (indices < end) {
        Point tri[3];
        if (++triangles > 400000/3)
            goto done;
        for (int i = 0; i < 3; ++i) {
            int index = number(&indices, end);
            if (index < 0 || index >= count)
                goto done;
            tri[i] = points[index];
            if (triangles <= 2)
                pair[3*(triangles-1)+i] = tri[i];
        }
        int64_t twice = cross(tri[0], tri[1], tri[2]);
        if (!twice)
            continue;
        if (!kind)
            kind = 1;
        if (intersects(tri[0], tri[twice > 0 ? 1 : 2], tri[twice > 0 ? 2 : 1])) {
            kind = 2;
            upper += llabs(twice);
        }
    }
    result[0] = triangles;
    result[1] = upper;
    status = triangles == 2 && rectangle(pair) ? 3 : kind;
done:
    free(points);
    return status;
}


/* Bounded protobuf readers. Slices borrow the decoded tile for this call only. */
typedef struct {
    const uint8_t *p, *end;
    unsigned fields;
} Reader;

typedef struct {
    uint64_t tag, integer;
    unsigned wire;
    Reader bytes;
} Field;

static int uvarint(Reader *r, uint64_t *out) {
    uint64_t n = 0;
    for (int shift = 0; shift <= 63 && r->p < r->end; shift += 7) {
        uint8_t v = *r->p++;
        if (shift == 63 && v > 1) return 0;
        n |= (uint64_t)(v & 127) << shift;
        if (v < 128) {
            *out = n;
            return 1;
        }
    }
    return 0;
}

static int read_field(Reader *r, Field *f) {
    uint64_t key, size;
    if (++r->fields > 32768 || !uvarint(r, &key) || key < 8) return 0;
    f->tag = key >> 3;
    f->wire = key & 7;
    switch (f->wire) {
        case 0: return uvarint(r, &f->integer);
        case 1: size = 8; break;
        case 2: if (!uvarint(r, &size)) return 0; break;
        case 5: size = 4; break;
        default: return 0;
    }
    if (size > (uint64_t)(r->end-r->p)) return 0;
    f->bytes = (Reader){r->p, r->p+size, 0};
    r->p += size;
    return 1;
}

static int single(Reader r, unsigned tag, Reader *out) {
    int found = 0;
    while (r.p < r.end) {
        Field f;
        if (!read_field(&r, &f)) return 0;
        if (f.tag == tag) {
            if (found || f.wire == 0) return 0;
            *out = f.bytes;
            found = 1;
        }
    }
    return found;
}

static int address(Reader r, unsigned z, unsigned x, unsigned y) {
    const unsigned expected[] = {z, x, y};
    for (unsigned i = 0; i < 3; ++i) {
        Field f;
        if (!read_field(&r, &f) || f.tag != i+1 || f.wire != 0 ||
            f.integer != expected[i]) return 0;
    }
    return r.p == r.end;
}

static int mesh_offsets(Reader r, const uint8_t *base, uint32_t *out) {
    int seen = 0;
    out[2] = out[3] = 0;
    while (r.p < r.end) {
        Field f;
        if (!read_field(&r, &f)) return 0;
        if (f.tag != 1 && f.tag != 2) continue;
        if (!f.wire || (seen & f.tag)) return 0;
        seen |= (int)f.tag;
        unsigned i = f.tag == 1 ? 0 : 2;
        out[i] = (uint32_t)(f.bytes.p-base);
        out[i+1] = (uint32_t)(f.bytes.end-base);
    }
    return seen & 1;
}

/* First output word is the envelope mask. Each mesh contributes four
   offsets. Missing indices have offset zero, unlike present empty fields. */
API int parse_tile(const uint8_t *blob, unsigned length, unsigned z, unsigned x, unsigned y,
                   const char *dataset, unsigned dataset_size, uint32_t *out, unsigned capacity) {
    Reader tile = {blob, blob+length, 0};
    const uint32_t required = (1u<<1)|(1u<<2)|(1u<<13)|(1u<<14)|(1u<<16)|
                              (1u<<18)|(1u<<28)|(1u<<29);
    const uint32_t allowed = required|(1u<<3)|(1u<<7)|(1u<<8);
    uint32_t mask = 0;
    unsigned count = 0;
    while (tile.p < tile.end) {
        Field f;
        if (!read_field(&tile, &f) || f.tag > 29 || !(allowed & (1u<<f.tag))) return -1;
        if (f.tag == 1 && ((mask & 2) || !f.wire || !address(f.bytes, z, x, y))) return -1;
        mask |= 1u<<f.tag;
        if (f.tag != 7 && f.tag != 8) continue;
        if (!f.wire) return -1;
        Reader layer = f.bytes;
        while (layer.p < layer.end) {
            Field feature;
            Reader attr, meta, id, mesh;
            if (!read_field(&layer, &feature) || feature.tag != 1 || !feature.wire ||
                !single(feature.bytes, f.tag == 8 ? 343593479 : 376862676, &attr) ||
                !single(attr, 1, &meta) || !single(meta, 2, &id) ||
                (size_t)(id.end-id.p) != dataset_size || memcmp(id.p, dataset, dataset_size)) return -1;
            if (f.tag == 8) {
                if (count >= capacity || !single(feature.bytes, 1, &mesh) ||
                    !mesh_offsets(mesh, blob, out+1+4*count)) return -1;
                ++count;
            }
        }
    }
    if ((mask & required) != required) return -1;
    out[0] = mask;
    return (int)count;
}
