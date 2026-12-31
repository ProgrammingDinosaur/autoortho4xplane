/* Optional streaming OBJ8 table validator in the worker helper.
   The caller supplies complete lines and checks the exact material header
   and TRIS trailer. No allocation, paths, locale, float parser or XPLM. */
#include <stdint.h>
#include <string.h>

#ifdef _WIN32
#define CACHE_API __declspec(dllexport)
#else
#define CACHE_API
#endif

static int digit(unsigned char c) {
    return c >= '0' && c <= '9';
}

static const unsigned char *number(const unsigned char *s, const unsigned char *end, int places) {
    if (s == end || *s++ != ' ') return NULL;
    if (s != end && *s == '-') ++s;
    if (s == end) return NULL;
    if (places == 3) {
        const unsigned char *start = s;
        while (s != end && digit(*s) && s-start < 7) ++s;
        if (s == start) return NULL;
    } else {
        if (*s != '0' && *s != '1') return NULL;
        ++s;
    }
    if (end-s < places+1 || *s++ != '.') return NULL;
    for (int j = 0; j < places; ++j)
        if (!digit(*s++)) return NULL;
    return s;
}

/* Count complete VT / IDX10 / IDX commands, stopping before the trailer.
   Leave counters unchanged on a bad chunk. Return bytes consumed or -1. */
CACHE_API int ao_cache_obj8_v1(const unsigned char *data, int length,
                               int vertices, int indices, int *left, int *seen) {
    if (!data || !left || !seen || length < 0 || length > 262144+160 ||
        vertices < 1 || vertices > 340000 || indices < 3 || indices > 720000 ||
        indices % 3 || *left < 0 || *left > vertices || *seen < 0 || *seen > indices) return -1;
    int v = *left, i = *seen;
    const unsigned char *s = data, *end = data+length;
    while (s < end && v) {
        if (end-s < 2 || *s++ != 'V' || *s++ != 'T') return -1;
        for (int k = 0; k < 8; ++k) {
            s = number(s, end, k < 3 ? 3 : k < 6 ? 4 : 6);
            if (!s) return -1;
        }
        if (s == end || *s++ != '\n') return -1;
        --v;
    }
    while (s < end && i < indices) {
        int n = indices-i >= 10 ? 10 : 1;
        int prefix = n == 10 ? 5 : 3;
        if (end-s < prefix || memcmp(s, "IDX10", (size_t)prefix)) return -1;
        s += prefix;
        for (int k = 0; k < n; ++k) {
            if (s == end || *s++ != ' ' || s == end || !digit(*s)) return -1;
            const unsigned char *first = s;
            int index = 0;
            do {
                if (s-first >= 6) return -1;
                index = index*10 + (*s++ - '0');
            } while (s != end && digit(*s));
            if (index >= vertices) return -1;
        }
        if (s == end || *s++ != '\n') return -1;
        i += n;
    }
    *left = v;
    *seen = i;
    return (int)(s-data);
}
