// SPDX-License-Identifier: BSD-2-Clause-Patent
// Freestanding SM7475 EPSS cpufreq-hw register helpers (qcom,cpufreq-hw-epss).
// Offsets match firmware/inputs/marble_live.dts (reg 0x17d91000/2000/3000,
// pdmem 0x17d09804/808/80c, L3 0x17d90000 shared-offset 0x90).
#ifndef MARBLE_EPSS_H
#define MARBLE_EPSS_H

#include <stdint.h>

static constexpr uint32_t kEpssDomainStrideWords = 0x400u; // 0x1000 bytes
static constexpr uint32_t kEpssEnableOff         = 0x0u;   // REG_ENABLE (bit 0)
static constexpr uint32_t kEpssHwStateOff        = 0x20u;  // REG_FREQ_STATE (ratio * 19.2 MHz)
static constexpr uint32_t kEpssL3StateOff        = 0x90u;  // qcom,shared-offset
static constexpr uint32_t kEpssDcvsCtrlOff       = 0xb0u;  // REG_DCVS_CTRL (bit 0 = per-core)
static constexpr uint32_t kEpssLutOff            = 0x100u; // LUT entries (4 bytes each)
static constexpr uint32_t kEpssPerfStateOff      = 0x320u; // REG_PERF_STATE (SW vote)
static constexpr uint32_t kEpssPdmemVoteOff      = 0x804u; // 0x17d09804 + 4*domain
static constexpr uint32_t kEpssHwStateMask       = 0xffu;
static constexpr uint32_t kEpssFreqStepKHz       = 19200u;
static constexpr unsigned kEpssBootPollLimit     = 64u;    // 64 * 10 us = 640 us max
static constexpr unsigned kEpssBootPollDelayUs   = 10u;

static inline volatile uint32_t *marble_epss_domain_regs(volatile uint32_t *base, unsigned domain)
{
    return base + (domain + 1u) * kEpssDomainStrideWords;
}

static inline uint32_t marble_epss_read_enable(volatile uint32_t *base, unsigned domain)
{
    if (!base || domain >= 3u) return 0u;
    return marble_epss_domain_regs(base, domain)[kEpssEnableOff / 4u] & 1u;
}

static inline uint32_t marble_epss_read_hw_raw(volatile uint32_t *base, unsigned domain)
{
    if (!base || domain >= 3u) return 0u;
    return marble_epss_domain_regs(base, domain)[kEpssHwStateOff / 4u];
}

static inline uint32_t marble_epss_hw_ratio(uint32_t hw_raw)
{
    return hw_raw & kEpssHwStateMask;
}

static inline uint32_t marble_epss_hw_khz(uint32_t hw_raw)
{
    return marble_epss_hw_ratio(hw_raw) * kEpssFreqStepKHz;
}

static inline uint32_t marble_epss_read_hw_khz(volatile uint32_t *base, unsigned domain)
{
    return marble_epss_hw_khz(marble_epss_read_hw_raw(base, domain));
}

static inline uint32_t marble_epss_read_vote(volatile uint32_t *base, unsigned domain)
{
    if (!base || domain >= 3u) return 0u;
    return marble_epss_domain_regs(base, domain)[kEpssPerfStateOff / 4u];
}

static inline void marble_epss_write_vote_masked(volatile uint32_t *base, unsigned domain,
                                                 uint32_t dcvs_ctrl, unsigned cpu_count,
                                                 uint32_t core_mask, uint32_t state)
{
    if (!base || domain >= 3u) return;
    volatile uint32_t *perf = &marble_epss_domain_regs(base, domain)[kEpssPerfStateOff / 4u];
    if (dcvs_ctrl & 1u) {
        for (unsigned c = 0u; c < cpu_count; ++c) {
            if (core_mask & (1u << c))
                perf[c] = state;
        }
    } else if (core_mask) {
        *perf = state;
    }
}

static inline void marble_epss_write_vote(volatile uint32_t *base, unsigned domain,
                                          uint32_t dcvs_ctrl, unsigned cpu_count,
                                          uint32_t state)
{
    const uint32_t mask = cpu_count >= 32u ? 0xffffffffu : ((1u << cpu_count) - 1u);
    marble_epss_write_vote_masked(base, domain, dcvs_ctrl, cpu_count, mask, state);
}

struct MarbleEpssSample {
    uint32_t en;
    uint32_t vote_rb;
    uint32_t hw_raw;
    uint32_t hw_ratio;
    uint32_t hw_khz;
    unsigned polls;
    bool converged;
};

static inline MarbleEpssSample marble_epss_read_sample(volatile uint32_t *base, unsigned domain)
{
    MarbleEpssSample s = {};
    if (!base || domain >= 3u) return s;
    s.en = marble_epss_read_enable(base, domain);
    s.vote_rb = marble_epss_read_vote(base, domain);
    s.hw_raw = marble_epss_read_hw_raw(base, domain);
    s.hw_ratio = marble_epss_hw_ratio(s.hw_raw);
    s.hw_khz = marble_epss_hw_khz(s.hw_raw);
    return s;
}

typedef void (*marble_epss_delay_fn)(void *ctx, unsigned usec);

static inline MarbleEpssSample marble_epss_wait_hw_state(
    volatile uint32_t *base,
    unsigned domain,
    uint32_t target_khz,
    unsigned max_polls,
    unsigned delay_us,
    marble_epss_delay_fn delay_fn,
    void *delay_ctx)
{
    MarbleEpssSample s = {};
    if (!base || domain >= 3u) return s;
    for (unsigned i = 0; ; ++i) {
        s = marble_epss_read_sample(base, domain);
        s.polls = i + 1u;
        const bool ok = target_khz ? (s.hw_khz == target_khz) : (s.hw_ratio != 0u);
        if (ok) {
            s.converged = true;
            return s;
        }
        if (i >= max_polls) return s;
        if (delay_fn) delay_fn(delay_ctx, delay_us);
    }
}

struct MarbleEpssTransition {
    bool changed;
    bool en_changed;
    bool hw_active_changed;
    bool became_active;
};

static inline MarbleEpssTransition marble_epss_transition(
    uint32_t prev_en,
    uint32_t prev_hw_ratio,
    const MarbleEpssSample &cur)
{
    MarbleEpssTransition t = {};
    const bool was_active = (prev_hw_ratio != 0u);
    const bool now_active = (cur.hw_ratio != 0u);
    t.en_changed = ((prev_en & 1u) != (cur.en & 1u));
    t.hw_active_changed = (was_active != now_active);
    t.became_active = (!was_active && now_active);
    t.changed = t.en_changed || t.hw_active_changed;
    return t;
}

#endif // MARBLE_EPSS_H
