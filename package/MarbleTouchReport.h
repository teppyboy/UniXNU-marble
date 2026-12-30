#pragma once
#include <stdint.h>

static inline void marble_touch_coordinates(const uint8_t *p, uint8_t *out) {
    unsigned x = p[2] | (unsigned)p[3] << 8;
    unsigned y = p[4] | (unsigned)p[5] << 8;
    // Preserve the existing last-subpixel saturation on the 1080 x 2400 panel.
    x = (x < 10800 ? x : 10799) * 32767 / 10799;
    y = (y < 24000 ? y : 23999) * 32767 / 23999;
    out[0] = x; out[1] = x >> 8; out[2] = y; out[3] = y >> 8;
}
