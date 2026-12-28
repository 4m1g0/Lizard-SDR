/* LR-FHSS: Viterbi decoder and search of the sync word (websdr/apps/lora/lrfhss.py and lrfhss_rx.py). */
#include "common.h"

/* Rate 1/n code of constraint length k; table[state][bit][n]: output bits, next state = 2 state + bit.  soft > 0: a 0 is likely.
   The path ends in state 0, or in the state where it began (tail biting: every one is tried).  0 if it went well. */
API int lrfhss_viterbi(const float *soft, int64_t bits, int n, int k, const uint8_t *table, int tail_biting, uint8_t *out) {
    const int S = 1 << (k - 1), H = S / 2;
    if (S > 64 || n > 4 || bits < 1) return 1;
    uint64_t *back = malloc((size_t)bits * sizeof *back);
    if (!back) return 1;
    float best = -1e30f;
    for (int start = 0; start < (tail_biting ? S : 1); ++start) {
        float a[64], b[64], *m = a, *t = b;
        for (int s = 0; s < S; ++s) m[s] = -1e30f;
        m[start] = 0;
        for (int64_t i = 0; i < bits; ++i) {
            float word[16];                                   /* metric of each output word */
            for (int w = 0; w < 1 << n; ++w) {
                word[w] = 0;
                for (int j = 0; j < n; ++j) word[w] += w >> (n - 1 - j) & 1 ? -soft[i * n + j] : soft[i * n + j];
            }
            uint64_t bk = 0;
            for (int s = 0; s < S; ++s) {
                const int p = s >> 1, q = p + H, bit = s & 1;
                int wp = 0, wq = 0;
                for (int j = 0; j < n; ++j) {
                    wp = wp * 2 + table[(p * 2 + bit) * n + j];
                    wq = wq * 2 + table[(q * 2 + bit) * n + j];
                }
                const float x = m[p] + word[wp], y = m[q] + word[wq];
                t[s] = y > x ? y : x;
                bk |= (uint64_t)(y > x) << s;
            }
            back[i] = bk;
            float *u = m; m = t; t = u;
        }
        const int end = tail_biting ? start : 0;
        if (m[end] <= best && start) continue;
        best = m[end];
        int s = end;
        for (int64_t i = bits - 1; i >= 0; --i) {
            out[i] = (uint8_t)(s & 1);
            s = (s >> 1) + (back[i] >> s & 1 ? H : 0);
        }
    }
    free(back);
    return 0;
}

/* x: complex [rows][ch], 4 rows per bit; rows = out_rows + 32 * 4.  For every row r and channel of c0..c1: the products of samples one bit apart,
   added with the signs of the 32 bits.  ratio = |sum|^2 / energy^2, in 0..1 whatever the level and the frequency error.  0 if it went well.
   In groups of channels that fit in the cache. */
#define GROUP 128
API int lrfhss_sync(const float *restrict x, int64_t out_rows, int64_t ch, int64_t c0, int64_t c1, const float *restrict sign, float *restrict ratio) {
    const int64_t dn = out_rows + 124;
    float *restrict d = calloc((size_t)dn * 3 * GROUP, sizeof(float));     /* the last group may not be full */
    if (!d) return 1;
    for (int64_t g = c0; g < c1; g += GROUP) {
        const int64_t w = c1 - g < GROUP ? c1 - g : GROUP;
        for (int64_t r = 0; r < dn; ++r) {
            const float *restrict a = x + 2 * (ch * r + g), *restrict b = x + 2 * (ch * (r + 4) + g);
            float *restrict p = d + 3 * GROUP * r, *restrict q = p + GROUP, *restrict e = q + GROUP;
            for (int64_t c = 0; c < w; ++c) {
                const float ar = a[2 * c], ai = a[2 * c + 1], br = b[2 * c], bi = b[2 * c + 1];
                p[c] = br * ar + bi * ai;
                q[c] = bi * ar - br * ai;
                e[c] = 0.5f * (ar * ar + ai * ai + br * br + bi * bi);
            }
        }
        for (int64_t r = 0; r < out_rows; ++r) {
            float re[GROUP] = {0}, im[GROUP] = {0}, en[GROUP] = {0}, *restrict o = ratio + ch * r + g;
            for (int k = 0; k < 32; ++k) {
                const float *restrict p = d + 3 * GROUP * (r + 4 * k), *restrict q = p + GROUP, *restrict e = q + GROUP;
                const float s = sign[k];
                for (int64_t c = 0; c < GROUP; ++c) re[c] += s * p[c];
                for (int64_t c = 0; c < GROUP; ++c) im[c] += s * q[c];
                for (int64_t c = 0; c < GROUP; ++c) en[c] += e[c];
            }
            for (int64_t c = 0; c < w; ++c) o[c] = (re[c] * re[c] + im[c] * im[c]) / (en[c] * en[c] + 1e-30f);
        }
    }
    free(d);
    return 0;
}
