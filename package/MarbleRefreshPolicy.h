// SPDX-License-Identifier: BSD-2-Clause-Patent
// Pure, host-testable 60/90/120 Hz adaptive LTPS refresh policy for marble (m16t_36_0d_0b).
#ifndef MARBLE_REFRESH_POLICY_H
#define MARBLE_REFRESH_POLICY_H

#include <stdint.h>
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

enum {
    MARBLE_VRR_OFF = 0,       /* Locked at max panel rate (120 Hz) */
    MARBLE_VRR_60_90_120 = 1, /* Adaptive 60 / 90 / 120 Hz */
    MARBLE_VRR_60_120 = 2,    /* Adaptive 60 / 120 Hz (skip 90 Hz) */
};

typedef struct {
    uint32_t mode;
    uint32_t current_hz;
    uint64_t last_switch_ms;
    uint64_t low_since_ms;
    uint64_t backoff_until_ms;
    uint8_t fails_60;
    uint8_t fails_90;
    uint8_t fails_120;
} MarbleRefreshPolicy;

static inline void marble_refresh_policy_init(MarbleRefreshPolicy *p, uint32_t mode, uint32_t initial_hz, uint64_t now_ms) {
    if (!p) return;
    p->mode = mode;
    p->current_hz = (initial_hz == 60u || initial_hz == 90u || initial_hz == 120u) ? initial_hz : 120u;
    p->last_switch_ms = now_ms;
    p->low_since_ms = 0;
    p->backoff_until_ms = 0;
    p->fails_60 = 0;
    p->fails_90 = 0;
    p->fails_120 = 0;
}

static inline uint8_t *marble_refresh_policy_fail_slot(MarbleRefreshPolicy *p, uint32_t hz) {
    if (hz == 60u) return &p->fails_60;
    if (hz == 90u) return &p->fails_90;
    if (hz == 120u) return &p->fails_120;
    return 0;
}

static inline bool marble_refresh_rate_allowed(const MarbleRefreshPolicy *p, uint32_t hz) {
    if (!p) return false;
    if (hz == 60u) return p->fails_60 < 3u;
    if (hz == 90u) return p->mode == MARBLE_VRR_60_90_120 && p->fails_90 < 3u;
    if (hz == 120u) return p->fails_120 < 3u;
    return false;
}

static inline void marble_refresh_policy_wake(MarbleRefreshPolicy *p, uint64_t now_ms) {
    if (!p) return;
    p->low_since_ms = 0;
    p->backoff_until_ms = 0;
    p->fails_60 = 0;
    p->fails_90 = 0;
    p->fails_120 = 0;
    p->last_switch_ms = now_ms;
}

static inline void marble_refresh_policy_note_result(MarbleRefreshPolicy *p, uint32_t target_hz, bool ok, uint64_t now_ms) {
    if (!p) return;
    if (ok) {
        p->current_hz = target_hz;
        p->last_switch_ms = now_ms;
        p->low_since_ms = 0;
        p->backoff_until_ms = 0;
        uint8_t *slot = marble_refresh_policy_fail_slot(p, target_hz);
        if (slot) *slot = 0;
    } else {
        uint8_t *slot = marble_refresh_policy_fail_slot(p, target_hz);
        if (slot && *slot < 255u) ++(*slot);
        p->backoff_until_ms = now_ms + 3000u;
        p->low_since_ms = 0;
    }
}

/* Returns desired panel Hz (60, 90, 120), equal to p->current_hz when no switch is needed.
 * max_hz caps the ceiling (e.g. 60 for Low Power Mode or Accessibility Limit Frame Rate).
 * Note: backboardd paces swaps 1:1 with hardware VBlank when animating or refreshing posters,
 * so ramp-up is gated by touch activity or GPU demand (avoiding VBlank-driven ping-pong). */
static inline uint32_t marble_refresh_policy_decide(
    MarbleRefreshPolicy *p,
    uint64_t now_ms,
    bool panel_on,
    uint64_t touch_age_ms,
    uint32_t swap_rate_hz,
    bool heavy_gpu,
    uint32_t max_hz)
{
    if (!p || !panel_on) return p ? p->current_hz : 120u;
    if (max_hz == 60u) {
        p->low_since_ms = 0;
        return marble_refresh_rate_allowed(p, 60u) ? 60u : p->current_hz;
    }
    const uint32_t cap_hz = (max_hz == 90u) ? 90u : 120u;
    if (p->mode == MARBLE_VRR_OFF) return cap_hz;
    if (p->backoff_until_ms && now_ms < p->backoff_until_ms) return p->current_hz;

    /* Immediate ramp-up on touch or active GPU demand. Keep 120 Hz for 4 s after
     * touch release so inertia scrolling and transitions finish without a mid-scroll switch. */
    if (touch_age_ms < 4000u || heavy_gpu) {
        p->low_since_ms = 0;
        return marble_refresh_rate_allowed(p, cap_hz) ? cap_hz : p->current_hz;
    }

    const bool dwell_ok = (now_ms >= p->last_switch_ms) && ((now_ms - p->last_switch_ms) >= 2500u);

    /* Truly static compositor (<= 20 fps): drop directly to 60 Hz after 2 s hold. */
    if (swap_rate_hz <= 20u) {
        if (!p->low_since_ms) p->low_since_ms = now_ms;
        if (dwell_ok && p->current_hz > 60u && (now_ms - p->low_since_ms) >= 2000u) {
            return marble_refresh_rate_allowed(p, 60u) ? 60u : p->current_hz;
        }
        return p->current_hz;
    }
    p->low_since_ms = 0;

    /* Untouched screen with ongoing VBlank-paced swaps:
     *   mode 1: 120 -> 90 after 4.5 s untouched, 90 -> 60 after 9 s untouched (4 s dwell).
     *   mode 2: 120 -> 60 after 4.5 s untouched. */
    if (p->mode == MARBLE_VRR_60_90_120) {
        if (p->current_hz == 120u && dwell_ok && touch_age_ms >= 4500u) {
            if (marble_refresh_rate_allowed(p, 90u)) return 90u;
            if (marble_refresh_rate_allowed(p, 60u)) return 60u;
        }
        if (p->current_hz == 90u && (now_ms >= p->last_switch_ms) &&
            (now_ms - p->last_switch_ms) >= 4000u && touch_age_ms >= 9000u) {
            if (marble_refresh_rate_allowed(p, 60u)) return 60u;
        }
    } else if (p->mode == MARBLE_VRR_60_120) {
        if (p->current_hz > 60u && dwell_ok && touch_age_ms >= 4500u) {
            if (marble_refresh_rate_allowed(p, 60u)) return 60u;
        }
    }
    return p->current_hz;
}

#ifdef __cplusplus
}
#endif

#endif /* MARBLE_REFRESH_POLICY_H */
