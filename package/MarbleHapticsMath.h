// SPDX-License-Identifier: BSD-2-Clause-Patent
// Pure arithmetic shared by the actuator driver and host tests.
#ifndef MARBLE_HAPTICS_MATH_H
#define MARBLE_HAPTICS_MATH_H
#include <stdint.h>

#define MARBLE_HAPTICS_MIN_PERIOD_US 1000u
#define MARBLE_HAPTICS_MAX_PERIOD_US 10000u

static inline unsigned marble_haptics_resonance_period_us(unsigned last, unsigned count) {
    return count ? unsigned(uint64_t(last) * last * 813850u / count / 1000000u) : 0u;
}
static inline int marble_haptics_resonance_in_window(unsigned period) {
    if (!period) return 0;
    const unsigned hz = 1000000u / period;
    return hz >= 160 && hz <= 180;
}
// HAP520 TLRA field: 5 us steps with the 32 kHz sleep-clock correction.
static inline unsigned marble_haptics_programmed_period(unsigned resonanceUs) {
    return resonanceUs * 1024u / 1000u / 5u;
}
static inline unsigned marble_haptics_period_register(unsigned periodUs) {
    const unsigned value = periodUs * 1024u / 1000u / 5u;
    return value > 0xfffu ? 0xfffu : value;
}
// Estimate the dominant period from thresholded zero crossings in one packet.
// Returns 0 when the packet has no periodic carrier (clicks/transients).
static inline unsigned marble_haptics_estimate_period_us(const int16_t *samples, unsigned frames, unsigned rate) {
    if (!samples || frames < 2 || !rate) return 0;
    int state = 0;
    unsigned crossings = 0, first = 0, last = 0;
    for (unsigned i = 0; i < frames; ++i) {
        const int sample = samples[i];
        const unsigned magnitude = unsigned(sample < 0 ? -sample : sample);
        if (magnitude < 128) continue;
        const int sign = sample > 0 ? 1 : -1;
        if (state && sign != state) {
            if (!crossings) first = i;
            last = i;
            ++crossings;
        }
        state = sign;
    }
    if (crossings < 2 || last <= first) return 0;
    // (crossings - 1) half periods span (last - first) samples.
    uint64_t periodUs = uint64_t(last - first) * 2u * 1000000u / (uint64_t(rate) * (crossings - 1));
    if (!periodUs) return 0;
    if (periodUs < MARBLE_HAPTICS_MIN_PERIOD_US) periodUs = MARBLE_HAPTICS_MIN_PERIOD_US;
    if (periodUs > MARBLE_HAPTICS_MAX_PERIOD_US) periodUs = MARBLE_HAPTICS_MAX_PERIOD_US;
    return unsigned(periodUs);
}
static inline unsigned marble_haptics_segment_amplitude(unsigned peak) {
    return peak < 128 ? 0u : (peak * 255u + 16384u) / 32768u;
}
static inline unsigned marble_haptics_onset_amplitude(unsigned input, uint64_t age, uint64_t cycle) {
    if (!cycle || age >= 5 * cycle) return input;
    const unsigned extra = input <= 64 ? 2 * input : (255 - input) * 128 / 191;
    const uint64_t remaining = age <= 3 * cycle ? 2 * cycle : 5 * cycle - age;
    const unsigned value = input + unsigned(extra * remaining / (2 * cycle));
    return value > 255 ? 255u : value;
}
#endif
