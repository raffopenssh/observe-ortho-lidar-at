/* Lossless coder for class maps (values 0..6, neighbours alike): adaptive binary contexts, logistic mixing, 32-bit arithmetic coder.
   Integer arithmetic only: the same bytes on every machine.  About half the size of lossless WebP on slope-1m.  gcc -O3 -shared -fPIC */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#define NI 8                    /* 7 contexts + bias */
#define NH 65536
static const uint16_t SQ[129] = {22,25,28,32,36,41,47,53,60,68,77,87,98,111,126,143,162,184,208,236,267,302,342,387,439,497,562,636,720,815,922,1042,1179,1333,1506,1701,1921,2168,2446,2758,3108,3500,3938,4427,4971,5577,6249,6992,7812,8714,9702,10782,11955,13226,14595,16062,17625,19282,21025,22849,24743,26695,28693,30723,32768,34813,36843,38841,40793,42687,44511,46254,47911,49474,50941,52310,53581,54754,55834,56822,57724,58544,59287,59959,60565,61109,61598,62036,62428,62778,63090,63368,63615,63835,64030,64203,64357,64494,64614,64721,64816,64900,64974,65039,65097,65149,65194,65234,65269,65300,65328,65352,65374,65393,65410,65425,65438,65449,65459,65468,65476,65483,65489,65495,65500,65504,65508,65511,65514};      /* 65536 / (1 + exp(-x)), x = -8 .. 8 */
static const uint16_t RT[32] = {32768,21845,16384,13107,10923,9362,8192,7282,6554,5958,5461,5041,4681,4369,4096,3855,3641,3449,3277,3121,2979,2849,2731,2621,2521,2427,2341,2260,2185,2114,2048,1986};
static int16_t ST[4096]; static volatile int ready;
static inline int squash(int d) { if (d > 2047) d = 2047; if (d < -2047) d = -2047; d += 2048; int i = d >> 5, f = d & 31; return (SQ[i] * (32 - f) + SQ[i + 1] * f) >> 5; }
static void init(void) { if (ready) return; int k = -2047; for (int i = 0; i < 4096; i++) { while (k < 2047 && squash(k) < i * 16 + 8) k++; ST[i] = k; } ready = 1; }
typedef struct { uint16_t p; uint16_t n; } slot;
typedef struct { uint32_t a, b, x; const uint8_t *in, *end; uint8_t *out; int dec; slot *t; int32_t (*w)[NI]; } coder;

static inline int code(coder *s, const uint32_t *h, int ws, int bit) {
    slot *q[NI]; int32_t st[NI] __attribute__((aligned(32))), *w = s->w[ws]; int32_t dot = 0;
    for (int k = 0; k < NI - 1; k++) { q[k] = s->t + k * NH + h[k]; st[k] = ST[q[k]->p >> 4]; }
    st[NI - 1] = 256;
    for (int k = 0; k < NI; k++) dot += (w[k] * st[k]) >> 8;
    uint32_t P = squash(dot >> 8); if (P < 32) P = 32; if (P > 65504) P = 65504;
    uint32_t m = s->a + (uint32_t)(((uint64_t)(s->b - s->a) * P) >> 16);
    if (s->dec) bit = s->x <= m;
    if (bit) s->b = m; else s->a = m + 1;
    while (!((s->a ^ s->b) >> 24)) {
        if (s->dec) s->x = s->x << 8 | (s->in < s->end ? *s->in++ : 0); else *s->out++ = s->b >> 24;
        s->a <<= 8; s->b = s->b << 8 | 255;
    }
    int e = ((bit << 16) - (int)P) >> 4;
    for (int k = 0; k < NI; k++) { int v = w[k] + ((st[k] * e + 1024) >> 11); w[k] = v > 524287 ? 524287 : v < -524287 ? -524287 : v; }
    int g = bit ? 65535 : 0;
    for (int k = 0; k < NI - 1; k++) { slot *c = q[k]; c->p += ((g - c->p) * (int)RT[c->n]) >> 16; if (c->n < 31) c->n++; }
    return bit;
}

static int run(uint8_t *im, int R, int C, uint8_t *buf, int n, int dec) {
    init(); coder s = {0, 0xffffffff, 0, buf, buf + n, buf, dec, 0, 0}; int W = C + 8; uint8_t *pad = calloc((size_t)(R + 3) * W, 1);
    s.t = malloc(sizeof(slot) * NH * (NI - 1)); s.w = aligned_alloc(32, sizeof(int32_t) * NI * 2048);
    if (!pad || !s.t || !s.w) { free(pad); free(s.t); free(s.w); return -1; }
    for (int i = 0; i < NH * (NI - 1); i++) s.t[i] = (slot){32768, 0};
    for (int i = 0; i < 2048; i++) for (int k = 0; k < NI; k++) s.w[i][k] = k == NI - 1 ? 0 : 18000;
    if (dec) for (int i = 0; i < 4; i++) s.x = s.x << 8 | (s.in < s.end ? *s.in++ : 0);
#define A(dy, dx) q[(dy) * W + (dx)]
    for (int y = 0; y < R; y++) for (int x = 0; x < C; x++) {
        uint8_t *q = pad + (y + 3) * W + x + 4; int w = A(0, -1), n = A(-1, 0), nw = A(-1, -1), ne = A(-1, 1), ww = A(0, -2), n2 = A(-2, 0), e2 = A(-1, 2), n2e = A(-2, 1), n2w = A(-2, -1), w2 = A(-1, -2), w3 = A(0, -3), n3 = A(-3, 0);
        int mx = w > n ? w : n, mn = w < n ? w : n, P = nw >= mx ? mn : nw <= mn ? mx : w + n - nw; if (P > 6) P = 6;
        uint32_t c[NI - 1] = {w | n << 3 | nw << 6 | ne << 9, w | n << 3 | ww << 6 | n2 << 9, w | n << 3 | ne << 6 | e2 << 9, nw | ne << 3 | n2 << 6 | n2e << 9,
                              (2 * (w + n) + nw + ne + ww + n2) | P << 6, (w + ww + w3) | (n + ne + e2) << 5 | ((n2 + n3 + n2e + n2w) >> 3) << 10, w | nw << 3 | w2 << 6 | n2w << 9};
        int v = dec ? 0 : im[y * C + x], sel = (P << 4 | (w == n) << 3 | (n == ne) << 2 | (w == nw) << 1 | (w == ww)) & 127, step = 0, sym = P;
#define B(b) ({ uint32_t h[NI - 1]; for (int k = 0; k < NI - 1; k++) h[k] = c[k] << 4 | step; code(&s, h, step << 7 | sel, (b)); })
        if (!B(v == P)) {
            int up; step = 1; up = P == 0 ? 1 : P == 6 ? 0 : B(v > P); sym = P + (up ? 1 : -1); step = up ? 2 : 9;
            while (!(up ? sym == 6 : sym == 0)) { if (B(v == sym)) break; sym += up ? 1 : -1; step++; }
        }
        *q = sym; if (dec) im[y * C + x] = sym;
    }
    if (!dec) *s.out++ = (s.a >> 24) + 1;
    free(pad); free(s.t); free(s.w); return dec ? 0 : (int)(s.out - buf);
}
int enc(uint8_t *im, int R, int C, uint8_t *buf) { return run(im, R, C, buf, 0, 0); }
int dec(uint8_t *im, int R, int C, uint8_t *buf, int n) { return run(im, R, C, buf, n, 1); }
