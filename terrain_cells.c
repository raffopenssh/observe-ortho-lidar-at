/* Closed hollows: fills z (cm, >= 0) from the window edge inwards (priority flood, one bucket per cm).  gcc -O2 -shared -fPIC */
#include <stdlib.h>
#include <string.h>
int flood(const int *z, int *w, int R, int C, int nb) {
    int n = R * C, *head = malloc(sizeof(int) * nb), *nx = malloc(sizeof(int) * n); char *d = calloc(n, 1);
    if (!head || !nx || !d) { free(head); free(nx); free(d); return 1; }
    memset(head, -1, sizeof(int) * nb);
#define PUT(i, h) { w[i] = h; d[i] = 1; nx[i] = head[h]; head[h] = i; }
    for (int r = 0; r < R; r++) for (int c = 0; c < C; c += (r == 0 || r == R - 1) ? 1 : (C > 1 ? C - 1 : 1)) { int i = r * C + c; if (!d[i]) PUT(i, z[i]) }
    int D[8] = {-C - 1, -C, -C + 1, -1, 1, C - 1, C, C + 1};
    for (int h = 0; h < nb; h++) while (head[h] >= 0) {
        int i = head[h], c = i % C; head[h] = nx[i];
        for (int k = 0; k < 8; k++) {
            int j = i + D[k]; if (j < 0 || j >= n) continue;
            int e = j % C - c; if (e > 1 || e < -1 || d[j]) continue;
            int v = z[j] > h ? z[j] : h; PUT(j, v)
        }
    }
    free(head); free(nx); free(d); return 0;
}
