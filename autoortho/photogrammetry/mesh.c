/* The number work of one 3D model, in calls that run without Python's lock.
 *
 * rocktree.py, scenery.py and obj8.py hold the same rules in Python. They are
 * the reference in the tests, and the fallback without this library.
 */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#define API __declspec(dllexport)
#else
#define API
#endif

enum {
    BAD_STRIP = -1, BAD_LAYERS = -2, NO_MASK = -3, BAD_INDEX = -4, BAD_HEIGHT = -5, OUTSIDE = -6, BAD_UV = -7
};

static int varint(const uint8_t *data, int size, int *pos, uint32_t *value)
{
    uint64_t v = 0;
    for (int shift = 0; shift < 35 && *pos < size; shift += 7) {
        const uint8_t b = data[(*pos)++];
        v |= (uint64_t)(b & 127) << shift;
        if (b < 128) {
            *value = (uint32_t)v;
            return v <= 0xffffffffu;
        }
    }
    return 0;
}

/* Triangles of a strip. Each byte string is untrusted.
 *
 * work holds one index per strip byte, faces three and octants one.
 */
static int triangles(const uint8_t *strip, int strip_size, const uint8_t *counts, int counts_size,
                     int vertices, int mask, int limit, int32_t *work, int32_t *faces, uint8_t *octants)
{
    int pos = 0;
    uint32_t count;
    if (!varint(strip, strip_size, &pos, &count) || count < 3 || count > (uint32_t)limit)
        return BAD_STRIP;
    const int64_t left = strip_size-pos;
    if (left < count || left > 3*(int64_t)count)
        return BAD_STRIP;
    int32_t zeros = 0;
    for (uint32_t i = 0; i < count; i++) {
        uint32_t word = 0;
        int shift = 0;
        for (;; shift += 7) {
            if (pos >= strip_size || shift > 14)
                return BAD_STRIP;
            const uint8_t b = strip[pos++];
            word |= (uint32_t)(b & 127) << shift;
            if (b < 128)
                break;
        }
        const int32_t index = zeros-(int32_t)word;
        zeros += !word;
        if (index < 0 || index >= vertices)
            return BAD_INDEX;
        work[i] = index;
    }
    if (pos != strip_size)
        return BAD_STRIP;

    uint32_t layers[72], size = 0;
    int found = 0;
    pos = 0;
    if (counts_size) {
        if (!varint(counts, counts_size, &pos, &size))
            return BAD_LAYERS;
        while (pos < counts_size) {
            uint32_t value;
            if (!varint(counts, counts_size, &pos, &value) || found >= 72 || value > count)
                return BAD_LAYERS;
            layers[found++] = value;
        }
    }
    uint64_t sum = 0;
    for (int i = 0; i < found; i++)
        sum += layers[i];
    if ((uint32_t)found != size || (found && sum != count))
        return BAD_LAYERS;
    if (!found) {
        if (mask)
            return NO_MASK;
        layers[found++] = count;
    }
    int n = 0, start = 0, stop = 0;
    for (int i = 0; i < found && i < 24; i++)
        stop += (int)layers[i];
    for (int layer = 0; layer < found && layer < 24; layer++) {
        const uint8_t bit = (uint8_t)(1 << layer%8);
        const int end = start+(int)layers[layer];
        if (!(mask & bit)) {
            for (int i = start; i < end && i+2 < stop; i++) {
                const int32_t a = work[i], b = work[i+1], c = work[i+2];
                if (a == b || b == c || a == c)
                    continue;
                faces[3*n] = i & 1 ? b : a;
                faces[3*n+1] = i & 1 ? a : b;
                faces[3*n+2] = c;
                octants[n++] = bit;
            }
        }
        start = end;
    }
    return n;
}

/* matrix: as in the packet. place: sine and cosine of the origin's latitude
 * and longitude, then the radius of the source's sphere. uv4: four byte
 * planes behind the two moduli. transform: offset and scale, or NULL.
 * Returns the number of triangles or an error.
 */
API int ao_mesh_decode_v1(const uint8_t *planes, int n, const uint8_t *strip, int strip_size,
                          const uint8_t *counts, int counts_size, const uint8_t *uv4, const float *transform,
                          const double *matrix, const double *place, int mask, int limit,
                          int32_t *work, float *xyz, float *uv, int32_t *faces, uint8_t *octants)
{
    const int found = triangles(strip, strip_size, counts, counts_size, n, mask, limit, work, faces, octants);
    if (found <= 0)
        return found;
    const double ecc = 6.6943799901413165e-3, axis = 6378137.;
    const double sin0 = place[0], cos0 = place[1], sin1 = place[2], cos1 = place[3], radius = place[4];
    const double n0 = axis/sqrt(1-ecc*sin0*sin0), radial0 = n0*cos0, vertical0 = n0*(1-ecc)*sin0;
    uint8_t px = 0, py = 0, pz = 0;
    double worst = 0., far = 0.;
    for (int i = 0; i < n; i++) {
        px += planes[i];
        py += planes[n+i];
        pz += planes[2*n+i];
        const double x = px*matrix[0]+py*matrix[4]+pz*matrix[8]+matrix[12];
        const double y = px*matrix[1]+py*matrix[5]+pz*matrix[9]+matrix[13];
        const double z = px*matrix[2]+py*matrix[6]+pz*matrix[10]+matrix[14];
        const double r = sqrt(x*x+y*y+z*z), height = r-radius, sine = z/r;
        /* The sines and cosines of the two angles are ratios of the sides. */
        const double normal = axis/sqrt(1-ecc*sine*sine), scale = (normal+height)/r;
        const double east = scale*(y*cos1-x*sin1), radial = scale*(x*cos1+y*sin1)-radial0;
        const double vertical = (normal*(1-ecc)+height)*sine-vertical0;
        const double south = sin0*radial-cos0*vertical;
        if (!(fabs(height) <= worst))
            worst = fabs(height);  /* Also when it is no number. */
        if (!(fabs(east) <= far))
            far = fabs(east);
        if (!(fabs(south) <= far))
            far = fabs(south);
        if (!(worst < 12000))
            return BAD_HEIGHT;
        xyz[3*i] = (float)east;
        xyz[3*i+1] = (float)(cos0*radial+sin0*vertical);
        xyz[3*i+2] = (float)south;
    }
    if (!(far <= 3000))
        return OUTSIDE;

    const uint32_t mod_u = 1u+uv4[0]+256u*uv4[1], mod_v = 1u+uv4[2]+256u*uv4[3];
    uint32_t u = 0, v = 0;
    uv4 += 4;
    for (int i = 0; i < n; i++) {
        u = (u+uv4[i]+256u*uv4[2*n+i]) % mod_u;
        v = (v+uv4[n+i]+256u*uv4[3*n+i]) % mod_v;
        double s, t;
        if (transform) {
            s = ((double)u+transform[0])*transform[2];
            t = ((double)v+transform[1])*transform[3];
        } else {
            s = (u+.5)/mod_u;
            t = (v+.5)/mod_v;
        }
        if (!(fabs(s) <= 4 && fabs(t) <= 4))
            return BAD_UV;
        uv[2*i] = (float)s;
        uv[2*i+1] = (float)t;
    }
    return found;
}

/* Rounded-up mean of each byte independently. Mask the low bits before
 * shifting so no colour channel borrows from another. */
static uint32_t average(uint32_t a, uint32_t b)
{
    return (a | b) - (((a ^ b) & 0xfefefefeu) >> 1);
}

/* Pillow BOX rounds first horizontally, then vertically. Read two
 * packed RGBA rows at once instead of building the intermediate image. */
API void ao_mesh_half_v1(const uint8_t *src, int side, uint8_t *dst)
{
    for (int y = 0; y < side; y += 2) {
        const uint8_t *row = src + 4*y*side;
        for (int x = 0; x < side; x += 2) {
            uint32_t a[2], b[2];
            memcpy(a, row + 4*x, sizeof(a));
            memcpy(b, row + 4*(x+side), sizeof(b));
            const uint32_t pixel = average(average(a[0], a[1]), average(b[0], b[1]));
            memcpy(dst, &pixel, sizeof(pixel));
            dst += 4;
        }
    }
}

/* Match NumPy's unique(..., return_inverse=True) on 12-byte positions.
 * Stable byte passes from right to left preserve the exact order of the
 * records, including negative coordinates. Both buffers have n entries.
 */
API void ao_mesh_positions_v1(const uint8_t *keys, int n, int32_t *ids, int32_t *work)
{
    if (n <= 0)
        return;
    int bins[12][256] = {{0}};
    for (int i = 0; i < n; i++) {
        ids[i] = i;
        for (int b = 0; b < 12; b++)
            bins[b][keys[12*(size_t)i+b]]++;
    }
    int32_t *order = ids, *next = work;
    for (int b = 11; b >= 0; b--) {
        int *bin = bins[b];
        if (bin[keys[b]] == n)
            continue;
        int sum = 0;
        for (int i = 0; i < 256; i++) {
            int count = bin[i];
            bin[i] = sum;
            sum += count;
        }
        for (int i = 0; i < n; i++) {
            int32_t k = order[i];
            next[bin[keys[12*(size_t)k+b]]++] = k;
        }
        int32_t *tmp = order;
        order = next;
        next = tmp;
    }
    int group = 0;
    next[order[0]] = 0;
    for (int i = 1; i < n; i++) {
        if (memcmp(keys+12*(size_t)order[i-1], keys+12*(size_t)order[i], 12))
            group++;
        next[order[i]] = group;
    }
    if (next != ids)
        memcpy(ids, next, sizeof(*ids)*(size_t)n);
}

/* Text of a number the way " %.3f" gives it. scaled is already times 10^places. */
static char *number(char *out, uint64_t scaled, int negative, int places)
{
    char digits[24];
    int n = 0;
    do {
        digits[n++] = (char)('0'+scaled%10);
        scaled /= 10;
    } while (scaled || n <= places);
    *out++ = ' ';
    if (negative)
        *out++ = '-';
    while (n) {
        if (n == places)
            *out++ = '.';
        *out++ = digits[--n];
    }
    return out;
}

static char *single(char *out, float value, float scale, int places)
{
    return number(out, (uint64_t)rintf(fabsf(value)*scale), signbit(value) != 0, places);
}

static char *indices(char *out, const int32_t *index, int size)
{
    const int whole = size/10*10;
    for (int i = 0; i < size; i++) {
        if (i < whole) {
            if (i%10 == 0) {
                memcpy(out, "IDX10", 5);
                out += 5;
            }
        } else {
            memcpy(out, "IDX", 3);
            out += 3;
        }
        out = number(out, (uint64_t)index[i], 0, 0);
        if (i >= whole || i%10 == 9)
            *out++ = '\n';
    }
    return out;
}

static void normal(const float *p, const int32_t *face, float *out)
{
    const float *a = p+3*face[0], *b = p+3*face[1], *c = p+3*face[2];
    const float ux = b[0]-a[0], uy = b[1]-a[1], uz = b[2]-a[2];
    const float vx = c[0]-a[0], vy = c[1]-a[1], vz = c[2]-a[2];
    out[0] = uy*vz-uz*vy;
    out[1] = uz*vx-ux*vz;
    out[2] = ux*vy-uy*vx;
}

/* Vertex and index lines of an OBJ8 model, after its head.
 *
 * points are rounded in place and order gets the clockwise indices that were
 * written. starts holds the first triangle of each replacement and then the
 * number of triangles. One that has lost all of them is an error. The caller
 * has checked every index and that all numbers are finite and small.
 * Returns the number of bytes. *kept is the number of triangles.
 */
API int64_t ao_mesh_obj_v1(float *points, int n, const double *uv, const int32_t *faces, int m,
                           const int32_t *starts, int replacements, int32_t *order,
                           char *text, int64_t room, int *kept)
{
    if (room < 100*(int64_t)n+32*(int64_t)m+64)
        return -3;
    float *normals = malloc(12*(size_t)m), *smooth = calloc(3*(size_t)n, 4);
    int64_t result = -4;
    if (!normals || !smooth)
        goto done;
    for (int i = 0; i < m; i++)
        normal(points, faces+3*i, normals+3*i);
    for (int i = 0; i < 3*n; i++)
        points[i] = rintf(points[i]*1000.f)/1000.f;
    /* Triangles collapsed or flipped by the rounding are left out. */
    int count = 0;
    for (int part = 0, i = 0; i < m; i++) {
        float flat[3];
        const float *source = normals+3*i;
        normal(points, faces+3*i, flat);
        const float before = source[0]*source[0]+source[1]*source[1]+source[2]*source[2];
        const float after = flat[0]*flat[0]+flat[1]*flat[1]+flat[2]*flat[2];
        const float same = source[0]*flat[0]+source[1]*flat[1]+source[2]*flat[2];
        if (before > 1.e-10f && after > 1.e-10f && same > 0) {
            memcpy(normals+3*count, flat, 12);
            memcpy(order+3*count, faces+3*i, 12);
            count++;
            while (part < replacements && starts[part+1] <= i)
                part++;
            if (part < replacements && i >= starts[part])
                kept[1+part] = 1;
        }
    }
    kept[0] = count;
    for (int part = 0; part < replacements; part++)
        if (!kept[1+part]) {
            result = -1;
            goto done;
        }
    if (!count) {
        result = -2;
        goto done;
    }
    for (int corner = 0; corner < 3; corner++)
        for (int i = 0; i < count; i++) {
            float *to = smooth+3*order[3*i+corner];
            for (int k = 0; k < 3; k++)
                to[k] += normals[3*i+k];
        }
    char *out = text;
    for (int i = 0; i < n; i++) {
        float *s = smooth+3*i;
        float length = sqrtf(s[0]*s[0]+s[1]*s[1]+s[2]*s[2]);
        if (length < 1e-6f) {
            s[0] = s[2] = 0;
            s[1] = length = 1;
        }
        *out++ = 'V';
        *out++ = 'T';
        for (int k = 0; k < 3; k++)
            out = single(out, points[3*i+k], 1000.f, 3);
        for (int k = 0; k < 3; k++)
            out = single(out, s[k]/length, 10000.f, 4);
        for (int k = 0; k < 2; k++)
            out = number(out, (uint64_t)rint(fabs(uv[2*i+k])*1e6), signbit(uv[2*i+k]) != 0, 6);
        *out++ = '\n';
    }
    for (int i = 0; i < count; i++) {
        const int32_t swap = order[3*i+1];
        order[3*i+1] = order[3*i+2];
        order[3*i+2] = swap;
    }
    result = indices(out, order, 3*count)-text;
done:
    free(normals);
    free(smooth);
    return result;
}

static const uint8_t *read(const uint8_t *at, const uint8_t *end, double *value)
{
    static const double part[] = {1., .1, .01, .001, 1e-4, 1e-5, 1e-6};
    int64_t digits = 0;
    int places = -1, negative = 0, found = 0;
    while (at < end && *at == ' ')
        at++;
    if (at < end && *at == '-') {
        negative = 1;
        at++;
    }
    for (; at < end; at++) {
        if (*at == '.' && places < 0) {
            places = 0;
        } else if (*at >= '0' && *at <= '9' && found < 15) {
            digits = 10*digits+*at-'0';
            found++;
            places += places >= 0;
        } else {
            break;
        }
    }
    if (!found || places > 6)
        return NULL;
    *value = (negative ? -digits : digits)*part[places > 0 ? places : 0];
    return at;
}

/* Points and indices of a model that becomes a part of a larger one.
 *
 * text begins behind the head of a file that ao_mesh_obj_v1() wrote. move is
 * a 3 x 4 matrix. place holds two factors and two offsets for the picture. Normals stay
 * as they are, because neighbours only differ by a hundredth of a degree.
 * Returns the bytes of the points, or an error. The indices go to index.
 */
API int64_t ao_mesh_part_v1(const uint8_t *text, int64_t size, int n, int m, const double *move, const double *place,
                            int base, char *points, int64_t room, int32_t *index)
{
    if (base < 0 || n <= 0 || n > 1000000-base || m <= 0 || m > 1200000 || m%3 || size < 19*n+2*m)
        return -1;
    const uint8_t *at = text, *end = text+size;
    char *out = points;
    if (room < 100*(int64_t)n)
        return -3;
    for (int i = 0; i < n; i++) {
        double p[3], uv[2], skip;
        if (end-at < 3 || at[0] != 'V' || at[1] != 'T')
            return -1;
        at += 2;
        for (int k = 0; k < 3; k++)
            if (!(at = read(at, end, p+k)))
                return -1;
        const uint8_t *normal = at;
        for (int k = 0; k < 3; k++)
            if (!(at = read(at, end, &skip)))
                return -1;
        const size_t length = (size_t)(at-normal);
        for (int k = 0; k < 2; k++)
            if (!(at = read(at, end, uv+k)))
                return -1;
        if (at >= end || *at++ != '\n' || length > 40 || uv[0] < -.001 || uv[0] > 1.001 || uv[1] < -.001 || uv[1] > 1.001)
            return -2;
        *out++ = 'V';
        *out++ = 'T';
        for (int k = 0; k < 3; k++) {
            const double *row = move+4*k, v = row[0]*p[0]+row[1]*p[1]+row[2]*p[2]+row[3];
            if (!(fabs(v) < 100000.))
                return -2;
            out = number(out, (uint64_t)llrint(fabs(v)*1000.), v < 0, 3);
        }
        memcpy(out, normal, length);
        out += length;
        for (int k = 0; k < 2; k++) {
            const double v = place[k]*uv[k]+place[2+k];
            out = number(out, (uint64_t)llrint(fabs(v)*1e6), v < 0, 6);
        }
        *out++ = '\n';
    }
    for (int i = 0; i < m; i++) {
        if (i%10 == 0 || i >= m/10*10) {
            const int width = i < m/10*10 ? 5 : 3;
            if (end-at < width || memcmp(at, "IDX10", width))
                return -1;
            at += width;
        }
        int32_t value = 0;
        if (at >= end || *at++ != ' ' || at >= end || *at < '0' || *at > '9')
            return -1;
        while (at < end && *at >= '0' && *at <= '9' && value < 100000000)
            value = 10*value+*at++-'0';
        if (value >= n)
            return -2;
        index[i] = base+value;
        if ((i%10 == 9 || i >= m/10*10) && (at >= end || *at++ != '\n'))
            return -1;
    }
    char footer[24] = "TRIS 0";
    char *tail = number(footer+6, (uint64_t)m, 0, 0);
    *tail++ = '\n';
    if (end-at != tail-footer || memcmp(at, footer, (size_t)(tail-footer)))
        return -1;
    return out-points;
}

API int64_t ao_mesh_index_v1(const int32_t *index, int size, char *text, int64_t room)
{
    if (room < 16*(int64_t)size+16)
        return -3;
    return indices(text, index, size)-text;
}
