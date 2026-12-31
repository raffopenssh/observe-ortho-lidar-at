/* The filters of terrain_tiles / terrain_cells that scipy does slowly.  Same results: tests/test_terrain_fast.py.  gcc -O3 -march=native -shared -fPIC */
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#define MIN(a, b) ((a) < (b) ? (a) : (b))
#define MAX(a, b) ((a) > (b) ? (a) : (b))

/* a, b at (N0 - N, E - E0) + off, bilinear */
void bilin(const float *a, int R, int C, const double *E, const double *N, double e0, double n0, double off, long n, float *out) {
    for (long i = 0; i < n; i++) {
        double y = n0 - N[i] + off, x = E[i] - e0 + off; y = MIN(MAX(y, 0), R - 1); x = MIN(MAX(x, 0), C - 1);
        int r = (int)y, c = (int)x; r = MIN(r, R - 2); c = MIN(c, C - 2); double v = y - r, u = x - c; const float *p = a + (long)r * C + c;
        out[i] = (1 - v) * ((1 - u) * p[0] + u * p[1]) + v * ((1 - u) * p[C] + u * p[C + 1]);
    }
}
/* k x k corner values every 32 px -> m x m pixel centres */
void lerp32(const double *q, int k, int m, double *out) {
    double *t = malloc(sizeof(double) * k);
    for (int y = 0; y < m; y++) {
        double v = (y + 0.5) / 32; int j = (int)v; v -= j; for (int x = 0; x < k; x++) t[x] = (1 - v) * q[j * k + x] + v * q[(j + 1) * k + x];
        double *o = out + (long)y * m; for (int i = 0; i < m / 32; i++) for (int x = 0; x < 32; x++) { double u = (x + 0.5) / 32; o[i * 32 + x] = (1 - u) * t[i] + u * t[i + 1]; }
    }
    free(t);
}
void classify(const float *v, const uint8_t *ok, long n, const float *lim, uint8_t *out) {
    for (long i = 0; i < n; i++) { uint8_t c = 0; for (int k = 0; k < 5; k++) c += v[i] >= lim[k]; out[i] = ok[i] ? c : 6; }
}
/* 5 x 5 minimum (sign -1) or maximum (+1), edges repeated */
static void ext5(const float *a, int R, int C, int sg, float *out) {
    float *t = malloc(sizeof(float) * (long)R * C), *b = malloc(sizeof(float) * (C + 4));
#define EXT(OP) for (int y = 0; y < R; y++) { const float *p = a + (long)y * C; memcpy(b + 2, p, sizeof(float) * C); b[0] = b[1] = p[0]; b[C + 2] = b[C + 3] = p[C - 1]; float *o = t + (long)y * C; \
        for (int x = 0; x < C; x++) { float m = OP(b[x], b[x + 1]), n = OP(b[x + 3], b[x + 4]); m = OP(m, n); o[x] = OP(m, b[x + 2]); } } \
    for (int y = 0; y < R; y++) { const float *p[5]; for (int k = 0; k < 5; k++) p[k] = t + (long)MIN(MAX(y + k - 2, 0), R - 1) * C; float *o = out + (long)y * C; \
        for (int x = 0; x < C; x++) { float m = OP(p[0][x], p[1][x]), n = OP(p[3][x], p[4][x]); m = OP(m, n); o[x] = OP(m, p[2][x]); } }
    if (sg > 0) { EXT(MAX) } else { EXT(MIN) }
    free(t); free(b);
}
void smooth(const float *g, int R, int C, float r, uint8_t *out) {
    long n = (long)R * C; float *a = malloc(4 * n), *b = malloc(4 * n); ext5(g, R, C, 1, a); ext5(g, R, C, -1, b); for (long i = 0; i < n; i++) out[i] = a[i] - b[i] <= r; free(a); free(b);
}
/* octagon 9 px across: 5 x 5, then twice the 4 neighbours */
static void octa(const float *a, int R, int C, int sg, float *out) {
    float *t = malloc(sizeof(float) * (long)R * C); ext5(a, R, C, sg, out);
    for (int i = 0; i < 2; i++) {
        memcpy(t, out, sizeof(float) * (long)R * C);
#define PLUS(OP) for (int y = 0; y < R; y++) { const float *p = t + (long)y * C, *u = y ? p - C : p, *d = y < R - 1 ? p + C : p; float *o = out + (long)y * C; \
        for (int x = 1; x < C - 1; x++) { float m = OP(p[x - 1], p[x + 1]), n = OP(u[x], d[x]); m = OP(m, n); o[x] = OP(m, p[x]); } \
        float m = OP(u[0], d[0]); m = OP(m, p[0]); o[0] = OP(m, p[1]); m = OP(u[C - 1], d[C - 1]); m = OP(m, p[C - 1]); o[C - 1] = OP(m, p[C - 2]); }
        if (sg > 0) { PLUS(MAX) } else { PLUS(MIN) }
    }
    free(t);
}
void closing(const float *z, int R, int C, float *out) { float *t = malloc(sizeof(float) * (long)R * C); octa(z, R, C, 1, t); octa(t, R, C, -1, out); free(t); }

/* any[y][x] = 1 when a pixel of *a* lies within the rows' half widths w[0..k-1] */
static void near_any(const uint8_t *a, int R, int C, const int *w, int k, uint8_t *out) {
    long n = (long)R * C; int P = C + 16; uint8_t *b = calloc(P, 1), *h[8]; memset(out, 0, n); int mx = 0; for (int i = 0; i < k; i++) mx = MAX(mx, w[i]);
    for (int i = 0; i <= mx; i++) h[i] = NULL;
    for (int i = 0; i < k; i++) if (!h[w[i]]) {
        uint8_t *q = h[w[i]] = malloc(n);
        for (int y = 0; y < R; y++) { memcpy(b + 8, a + (long)y * C, C); uint8_t *o = q + (long)y * C; memcpy(o, b + 8, C); for (int s = 1; s <= w[i]; s++) for (int x = 0; x < C; x++) o[x] |= b[8 + x - s] | b[8 + x + s]; }
    }
    for (int y = 0; y < R; y++) for (int d = 1 - k; d < k; d++) { int r = y + d; if (r < 0 || r >= R) continue; const uint8_t *q = h[w[abs(d)]] + (long)r * C; uint8_t *o = out + (long)y * C; for (int x = 0; x < C; x++) o[x] |= q[x]; }
    for (int i = 0; i <= mx; i++) free(h[i]);
    free(b);
}
/* mean over 31 x 31, edges repeated */
static void mean31(const float *a, int R, int C, float *out) {
    float *t = malloc(sizeof(float) * (long)R * C); double *s = calloc(C, sizeof(double));
    for (int y = 0; y < R; y++) { const float *p = a + (long)y * C; double v = 0; for (int k = -15; k <= 15; k++) v += p[MIN(MAX(k, 0), C - 1)];
        for (int x = 0; x < C; x++) { t[(long)y * C + x] = v / 31; v += (double)p[MIN(x + 16, C - 1)] - p[MAX(x - 15, 0)]; } }
    for (int k = -15; k <= 15; k++) { const float *p = t + (long)MIN(MAX(k, 0), R - 1) * C; for (int x = 0; x < C; x++) s[x] += p[x]; }
    for (int y = 0; y < R; y++) { const float *p = t + (long)MIN(y + 16, R - 1) * C, *q = t + (long)MAX(y - 15, 0) * C; float *o = out + (long)y * C; for (int x = 0; x < C; x++) { o[x] = s[x] / 31; s[x] += (double)p[x] - q[x]; } }
    free(t); free(s);
}
/* level strips: slope < 10 deg, 3 px or wider, not part of a level area over 12 m wide, surroundings over 15 deg */
void benches(const float *slope, int R, int C, uint8_t *out) {
    static const int w1[] = {1, 1}, w6[] = {6, 6, 6, 5, 5, 4, 2}; long n = (long)R * C; uint8_t *no = malloc(n), *t = malloc(n), *u = malloc(n); float *a = malloc(4 * n), *b = malloc(4 * n), *c = malloc(4 * n);
    for (long i = 0; i < n; i++) no[i] = !(slope[i] < 10);
    near_any(no, R, C, w1, 2, t); for (long i = 0; i < n; i++) t[i] = !t[i];            /* 3 x 3 opening */
    near_any(t, R, C, w1, 2, u); for (long i = 0; i < n; i++) out[i] = u[i] & !no[i];
    near_any(no, R, C, w6, 7, t); for (long i = 0; i < n; i++) t[i] = !t[i];            /* discs of 6.5 m that are all level */
    near_any(t, R, C, w6, 7, u); for (long i = 0; i < n; i++) out[i] &= !u[i];
    for (long i = 0; i < n; i++) { b[i] = !out[i]; a[i] = slope[i] * b[i]; }
    mean31(a, R, C, c); mean31(b, R, C, a); for (long i = 0; i < n; i++) out[i] &= c[i] > 15 * MAX(a[i], 1e-3f);
    free(no); free(t); free(u); free(a); free(b); free(c);
}
/* half size: sum and number of the opaque ones of four */
void fold(const float *g, const uint8_t *a, int R, int C, float *o, uint8_t *oa) {
    for (int y = 0; y < R / 2; y++) { const float *p = g + 2L * y * C, *q = p + C; const uint8_t *r = a + 2L * y * C, *s = r + C;
        for (int x = 0; x < C / 2; x++) { int i = 2 * x, n = r[i] + r[i + 1] + s[i] + s[i + 1]; float v = ((r[i] ? p[i] : 0) + (s[i] ? q[i] : 0)) + (r[i + 1] ? p[i + 1] : 0) + (s[i + 1] ? q[i + 1] : 0); o[(long)y * (C / 2) + x] = n ? v / n : 180; oa[(long)y * (C / 2) + x] = n >= 2; } }
}
/* cubic B-spline from its coefficients (scipy.ndimage.spline_filter, order 3); points stay 2 px inside */
void cubic(const float *a, int R, int C, const double *E, const double *N, double e0, double n0, long n, float *out) {
    for (long i = 0; i < n; i++) {
        double y = n0 - N[i], x = E[i] - e0; int r = (int)y, c = (int)x; r = MIN(MAX(r, 1), R - 3); c = MIN(MAX(c, 1), C - 3); double t[2] = {y - r, x - c}, w[2][4];
        for (int k = 0; k < 2; k++) { double u = t[k], v = 1 - u; w[k][0] = v * v * v / 6; w[k][1] = (4 - 6 * u * u + 3 * u * u * u) / 6; w[k][2] = (4 - 6 * v * v + 3 * v * v * v) / 6; w[k][3] = u * u * u / 6; }
        double s = 0; const float *p = a + (long)(r - 1) * C + c - 1; for (int k = 0; k < 4; k++, p += C) s += w[0][k] * (w[1][0] * p[0] + w[1][1] * p[1] + w[1][2] * p[2] + w[1][3] * p[3]);
        out[i] = s;
    }
}
