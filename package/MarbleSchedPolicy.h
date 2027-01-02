/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Freestanding SM7475 (marble) CPU/L3/DDR/thermal policy aligned with UniXNU-fuxi
 * (CpuFreqSnapshot.h + ThermalPolicy.h) and marble_live.dts sensor/trip limits. */
#ifndef MARBLE_SCHED_POLICY_H
#define MARBLE_SCHED_POLICY_H

#include <stdint.h>

enum {
    MARBLE_THERM_NONE = (-2147483647 - 1),
    MARBLE_THERM_VALID_MIN_MC = -40000,   /* physical sensor sanity bound */
    MARBLE_THERM_VALID_MAX_MC = 150000,   /* physical sensor sanity bound */
    MARBLE_THERM_DDR_TRIP_MC = 90000,     /* marble_live.dts ddr0-config */
    MARBLE_THERM_DDR_CLEAR_MC = 85000,    /* 5 C hysteresis (0x1388) */
    MARBLE_THERM_GPU_CRIT_MC = 95000,     /* marble_live.dts gpuss-0/1 tj_cfg */
    MARBLE_THERM_EMERG_MC = 110000,       /* marble_live.dts cpu*-emerg*-cfg (0x1adb0) */
    MARBLE_THERM_EMERG_CLEAR_MC = 100000, /* 10 C hysteresis (0x2710) */
    MARBLE_THERM_CRIT_SHUTDOWN_MC = 115000, /* marble_live.dts reset-mon-cfg (0x1c138) */
    MARBLE_THERM_CRIT_CLEAR_MC = 110000,  /* 5 C hysteresis (0x1388) */
    MARBLE_THERM_CRIT_SAMPLES = 3u,       /* sustained confirmation to reject glitches */
    MARBLE_THERM_STALE_MAX_TICKS = 4u,    /* consecutive invalid polls -> sensor fault */
    MARBLE_THERM_POLL_ON_NS = 100000000ull,
    MARBLE_THERM_POLL_OFF_NS = 1000000000ull,
    MARBLE_THERM_POLL_HOT_NS = 50000000ull,
    MARBLE_THERM_POLL_EMERG_NS = 50000000ull,
    MARBLE_THERM_BAT_FALLBACK_C100 = 5000, /* matches MarbleBattmgr.h pre-publish/invalid fallback */
    MARBLE_THERM_D0_EMERG_PCT = 25u,      /* A510 min safe OPP floor at >=110 C */
    MARBLE_THERM_D1_EMERG_PCT = 20u,      /* A710 min safe OPP floor at >=110 C */
    MARBLE_THERM_D2_EMERG_PCT = 15u,      /* Prime X2 min safe OPP floor at >=110 C */
    MARBLE_THERM_D0_FAULT_PCT = 66u,      /* fail-safe cap on TSENS fault/uninitialized */
    MARBLE_THERM_D1_FAULT_PCT = 50u,
    MARBLE_THERM_D2_FAULT_PCT = 40u,
    MARBLE_PANEL_OFF_D0_MAX_KHZ = 1132800u,
    MARBLE_PANEL_OFF_D1_MAX_KHZ = 1400000u,
    MARBLE_PANEL_OFF_D2_MAX_KHZ = 1500000u,
    MARBLE_L3_MIN = 0u,
    MARBLE_L3_ADAPTIVE = 1u,
    MARBLE_L3_MAX = 2u,
    MARBLE_QUIET_HOLD_NS = 200000000ull,
    MARBLE_P_QUIET_HOLD_NS = 192000000ull,
    MARBLE_MEM_HOLD_GAME_NS = 960000000ull,
    MARBLE_MEM_HOLD_DESK_NS = 240000000ull,
    MARBLE_DOWN_HOLD_NS = 64000000ull,
    MARBLE_DOWN_HOLD_D2_NS = 120000000ull,
    MARBLE_DEFAULT_E_FLOOR_KHZ = 0u,
    MARBLE_PRIME_SOFT_CAP_KHZ = 2707200u, /* allow X2 headroom for UI/video scroll bursts */
    MARBLE_BIG_EFF_FLOOR_KHZ = 1440000u,  /* lineage-marble-devs SM7475 A710 efficiency knee */
    MARBLE_LPM_D0_MAX_KHZ = 1500000u,
    MARBLE_LPM_D1_MAX_KHZ = 1651200u,
    MARBLE_LPM_D2_MAX_KHZ = 1497600u,
    MARBLE_CAP_BIG = 2253u,               /* marble_live.dts A710 capacity-dmips-mhz */
    MARBLE_CAP_PRIME = 2386u,             /* marble_live.dts Cortex-X2 capacity-dmips-mhz */
    MARBLE_DDR_MID_KBPS = 20000000u,      /* ~20 GB/s mid tier (post_boot-cape DDR cap 2092 MHz) */
    MARBLE_DDR_MAX_KBPS = 33472000u,      /* ~33.5 GB/s (2092 MHz cap, vs 3196 MHz peak) */
    MARBLE_SH0_MID_KBPS = 26000000u,      /* ~26 GB/s LLCC mid */
    MARBLE_SH0_MAX_KBPS = 52000000u,      /* ~52 GB/s LLCC (806 MHz cape ceiling) */
};

struct marble_quiet_state {
    uint64_t quiet_ns;
    uint8_t burst_count;
};

struct marble_mem_state {
    uint8_t hi_streak;
    uint8_t hot_latch;
    int mem_thermal_active;
};

struct marble_thermal_safety_state {
    uint8_t emerg_latch[3];
    uint8_t crit_streak;
    uint8_t shutdown_triggered;
    uint8_t stale_streak;
    uint8_t sensor_fault;
    uint8_t hottest_zone;
    int32_t peak_mc;              /* boot-latched maximum valid sample */
    uint8_t zone_missing[5];      /* consecutive invalid polls per zone */
    uint8_t zone_valid_mask;      /* bit i set when zone i is valid this poll */
    uint8_t zone_fault_mask;      /* bit i set after N consecutive missing polls */
};

static inline int marble_thermal_valid_mc(int32_t mc)
{
    return (mc != MARBLE_THERM_NONE &&
            mc >= MARBLE_THERM_VALID_MIN_MC &&
            mc <= MARBLE_THERM_VALID_MAX_MC) ? 1 : 0;
}

static inline int32_t marble_effective_bat_c100(int32_t bat_c100, int32_t bat_flags)
{
    if ((bat_flags & 32) && bat_c100 > 0) return bat_c100;
    if (bat_c100 > 0) return bat_c100;
    return MARBLE_THERM_BAT_FALLBACK_C100;
}

static inline int marble_thermal_any_hot(const int32_t temps_mc[5], int mem_thermal_active)
{
    if (mem_thermal_active) return 1;
    if (!temps_mc) return 0;
    for (unsigned i = 0; i < 3u; ++i) {
        if (marble_thermal_valid_mc(temps_mc[i]) && temps_mc[i] >= 85000) return 1;
    }
    if (marble_thermal_valid_mc(temps_mc[3]) && temps_mc[3] >= 90000) return 1;
    if (marble_thermal_valid_mc(temps_mc[4]) && temps_mc[4] >= 85000) return 1;
    return 0;
}

static inline int marble_thermal_any_emerg(const struct marble_thermal_safety_state *st)
{
    if (!st) return 0;
    return (st->emerg_latch[0] || st->emerg_latch[1] || st->emerg_latch[2] ||
            st->crit_streak > 0u || st->shutdown_triggered) ? 1 : 0;
}

static inline uint64_t marble_thermal_poll_period_ns(
    int display_on,
    int any_hot,
    int any_emerg)
{
    if (any_emerg) return MARBLE_THERM_POLL_EMERG_NS;
    if (any_hot) return MARBLE_THERM_POLL_HOT_NS;
    return display_on ? MARBLE_THERM_POLL_ON_NS : MARBLE_THERM_POLL_OFF_NS;
}

/* Update emergency latches (110 C trip / 100 C clear), sensor-fault fail-safe,
 * and sustained critical-temp shutdown confirmation (3 valid samples >= 115 C).
 * Returns 1 iff emergency shutdown must execute now. */
static inline int marble_thermal_safety_step(
    struct marble_thermal_safety_state *st,
    int tsens_ready,
    const int32_t temps_mc[5])
{
    if (!st) return 0;
    int any_cpu_valid = 0;
    int any_oob = 0;
    int any_crit = 0;
    int32_t peak = MARBLE_THERM_NONE;
    uint8_t peak_zone = 0xffu;

    if (tsens_ready && temps_mc) {
        for (unsigned i = 0; i < 5u; ++i) {
            const int32_t mc = temps_mc[i];
            if (mc == MARBLE_THERM_NONE) continue;
            if (!marble_thermal_valid_mc(mc)) {
                any_oob = 1;
                continue;
            }
            if (i < 3u) any_cpu_valid = 1;
            if (peak == MARBLE_THERM_NONE || mc > peak) {
                peak = mc;
                peak_zone = (uint8_t)i;
            }
            if (mc >= MARBLE_THERM_CRIT_SHUTDOWN_MC) {
                any_crit = 1;
            }
        }
        for (unsigned d = 0; d < 3u; ++d) {
            const int32_t mc = temps_mc[d];
            if (!marble_thermal_valid_mc(mc)) continue;
            if (mc >= MARBLE_THERM_EMERG_MC) {
                st->emerg_latch[d] = 1u;
            } else if (mc < MARBLE_THERM_EMERG_CLEAR_MC) {
                st->emerg_latch[d] = 0u;
            }
        }
    }

    // Latch the boot maximum instead of overwriting it with the last sample.
    if (peak != MARBLE_THERM_NONE &&
        (st->peak_mc == MARBLE_THERM_NONE || st->peak_mc == 0 || peak > st->peak_mc)) {
        st->peak_mc = peak;
    }
    st->hottest_zone = peak_zone;

    // Per-zone validity: one cluster or GPU zone returning NONE must not
    // silently lose its thermal ceiling while the rest reports healthy.
    uint8_t valid_mask = 0u, fault_mask = 0u;
    for (unsigned i = 0; i < 5u; ++i) {
        const int32_t mc = (tsens_ready && temps_mc) ? temps_mc[i] : MARBLE_THERM_NONE;
        if (marble_thermal_valid_mc(mc)) {
            valid_mask |= (uint8_t)(1u << i);
            st->zone_missing[i] = 0u;
        } else if (st->zone_missing[i] < 255u) {
            st->zone_missing[i]++;
        }
        if (st->zone_missing[i] >= MARBLE_THERM_STALE_MAX_TICKS)
            fault_mask |= (uint8_t)(1u << i);
    }
    st->zone_valid_mask = valid_mask;
    st->zone_fault_mask = fault_mask;

    if (!tsens_ready || !any_cpu_valid || any_oob) {
        if (st->stale_streak < 255u) ++st->stale_streak;
        if (!tsens_ready || any_oob || st->stale_streak >= MARBLE_THERM_STALE_MAX_TICKS) {
            st->sensor_fault = 1u;
        }
    } else if (fault_mask) {
        if (st->stale_streak < 255u) ++st->stale_streak;
        st->sensor_fault = 1u;
    } else {
        st->stale_streak = 0u;
        st->sensor_fault = 0u;
    }

    if (any_crit) {
        if (st->crit_streak < MARBLE_THERM_CRIT_SAMPLES) ++st->crit_streak;
        if (st->crit_streak >= MARBLE_THERM_CRIT_SAMPLES) {
            st->shutdown_triggered = 1u;
        }
    } else if (peak == MARBLE_THERM_NONE || peak < MARBLE_THERM_CRIT_CLEAR_MC) {
        st->crit_streak = 0u;
    }

    return st->shutdown_triggered ? 1 : 0;
}

static inline void marble_thermal_mem_update(int *active, int32_t mem_mc)
{
    if (!active) return;
    if (mem_mc == MARBLE_THERM_NONE) *active = 0;
    else if (mem_mc >= MARBLE_THERM_DDR_TRIP_MC) *active = 1;
    else if (mem_mc < MARBLE_THERM_DDR_CLEAR_MC) *active = 0;
}

/* Bright-screen desktop quiet detector (fuxi CpuFreqSnapshot.h parity):
 * enters quiet after 200 ms of light load; tolerates a single SPI burst. */
static inline int marble_bright_quiet_step(
    struct marble_quiet_state *st,
    uint64_t dt_ns,
    int display_on,
    int active_burst,
    uint32_t gpu_busy_pm,
    uint32_t max_busy_pm,
    uint32_t sum_busy_pm)
{
    if (!st) return 0;
    if (!display_on || active_burst || gpu_busy_pm >= 50u ||
        max_busy_pm >= 500u || sum_busy_pm >= 550u) {
        st->quiet_ns = 0ull;
        st->burst_count = 0u;
        return 0;
    }
    if (max_busy_pm >= 250u || sum_busy_pm >= 400u) {
        if (st->burst_count == 0u) {
            st->burst_count = 1u;
            return st->quiet_ns >= MARBLE_QUIET_HOLD_NS ? 1 : 0;
        }
        st->quiet_ns = 0ull;
        st->burst_count = 0u;
        return 0;
    }
    st->burst_count = 0u;
    if (st->quiet_ns < MARBLE_QUIET_HOLD_NS) st->quiet_ns += dt_ns;
    return st->quiet_ns >= MARBLE_QUIET_HOLD_NS ? 1 : 0;
}

static inline uint32_t marble_effective_e_floor_khz(
    uint32_t base_e_floor_khz,
    int display_on,
    int bright_quiet)
{
    if (!display_on || bright_quiet) return 0u;
    return base_e_floor_khz;
}

/* Suppress P-domain 50% quiet floor on light idle (busy < 15% or quiet >= 192 ms). */
static inline int marble_use_p_quiet_floor(
    int display_on,
    int heavy_burst,
    int active_gpu_load,
    uint32_t domain_busy_pm,
    uint64_t quiet_ns)
{
    if (!display_on || quiet_ns >= MARBLE_P_QUIET_HOLD_NS) return 0;
    return (heavy_burst || active_gpu_load || domain_busy_pm >= 150u) ? 1 : 0;
}

/* L3 2-window SPI-burst quiet tracker (fuxi parity). */
static inline int marble_l3_idle_step(
    struct marble_quiet_state *st,
    uint64_t dt_ns,
    int display_on,
    int heavy_burst,
    int active_gpu_load,
    uint32_t gpu_busy_pm,
    uint32_t max_busy_pm,
    uint32_t sum_busy_pm)
{
    if (!st) return 0;
    if (!display_on || heavy_burst || active_gpu_load ||
        gpu_busy_pm >= 50u || max_busy_pm >= 500u || sum_busy_pm >= 600u) {
        st->quiet_ns = 0ull;
        st->burst_count = 0u;
        return 0;
    }
    if (max_busy_pm >= 300u) {
        if (st->burst_count == 0u) {
            st->burst_count = 1u;
            return st->quiet_ns >= MARBLE_QUIET_HOLD_NS ? 1 : 0;
        }
        st->quiet_ns = 0ull;
        st->burst_count = 0u;
        return 0;
    }
    st->burst_count = 0u;
    if (st->quiet_ns < MARBLE_QUIET_HOLD_NS) st->quiet_ns += dt_ns;
    return st->quiet_ns >= MARBLE_QUIET_HOLD_NS ? 1 : 0;
}

static inline unsigned marble_l3_target_index(
    unsigned l3_count,
    uint8_t l3_mode,
    uint32_t max_busy_pm,
    int heavy_burst,
    uint32_t gpu_busy_pm,
    int l3_quiet)
{
    if (!l3_count) return 0u;
    const unsigned top = l3_count - 1u;
    if (l3_mode == MARBLE_L3_MIN) return 0u;
    if (l3_mode == MARBLE_L3_ADAPTIVE) {
        if (max_busy_pm >= 650u || gpu_busy_pm >= 350u) return (top * 2u) / 3u;
        if (max_busy_pm >= 350u || heavy_burst || gpu_busy_pm >= 150u) return top / 2u;
        return 0u;
    }
    if (heavy_burst || gpu_busy_pm >= 80u || max_busy_pm >= 500u) {
        return top;
    }
    if (!l3_quiet) {
        if (max_busy_pm >= 300u) return (top * 2u) / 3u;
        if (max_busy_pm >= 150u || gpu_busy_pm >= 30u) return top / 2u;
        return top / 3u;
    }
    if (max_busy_pm < 150u && gpu_busy_pm < 30u) return 0u;
    return top / 3u;
}

/* Compute RPMh BCM peak vote from cmd-db unit (matches fuxi computeBcmVote()). */
static inline uint32_t marble_mem_bcm_compute_vote(uint64_t kbps, uint32_t unit)
{
    if (!kbps) return 0u;
    const uint64_t u = unit ? (uint64_t)unit : 1000ull;
    const uint64_t num = u >= 100000ull ? kbps * 1000ull : kbps;
    uint64_t v = (num + u - 1ull) / u;
    if (v < 1u) v = 1u;
    if (v > 0x3fffu) v = 0x3fffu;
    return (uint32_t)v;
}

/* DDR/LLCC memBcm tier with 2-window desktop debounce and fast desktop release
 * (fuxi CpuFreqSnapshot.h sheng_mem_bcm_want_tier_ex parity). */
static inline uint32_t marble_mem_bcm_want_tier(
    struct marble_mem_state *st,
    int display_on,
    int heavy_load,
    uint32_t busy1_pm,
    uint32_t busy2_pm,
    uint32_t sum_busy_pm,
    uint64_t *down_hold_ns_out)
{
    if (down_hold_ns_out) {
        *down_hold_ns_out = heavy_load ? MARBLE_MEM_HOLD_GAME_NS : MARBLE_MEM_HOLD_DESK_NS;
    }
    if (!display_on) {
        if (st) st->hi_streak = 0u;
        return 0u;
    }
    const int high = (busy2_pm >= 650u) || (busy1_pm >= 650u) || (sum_busy_pm >= 1100u);
    const int mid  = (busy2_pm >= 450u) || (busy1_pm >= 400u) || (sum_busy_pm >= 700u);
    if (heavy_load) {
        if (st) st->hi_streak = high ? 2u : 0u;
        return high ? 2u : (mid ? 1u : 0u);
    }
    if (high) {
        uint8_t s = st ? st->hi_streak : 0u;
        if (s < 4u) ++s;
        if (st) st->hi_streak = s;
        return s >= 2u ? 2u : 1u;
    }
    if (st) st->hi_streak = 0u;
    return mid ? 1u : 0u;
}

static inline uint32_t marble_mem_bcm_max_tier(
    struct marble_mem_state *st,
    int display_on,
    int active_gpu_load,
    uint32_t gpu_busy_pm,
    int32_t p_hot_mc,
    int mem_thermal_active)
{
    uint8_t hot = st ? st->hot_latch : 0u;
    if (p_hot_mc == MARBLE_THERM_NONE) hot = 0u;
    else if (p_hot_mc >= 84000) hot = 1u;
    else if (p_hot_mc < 80000) hot = 0u;
    if (st) st->hot_latch = hot;
    if (!display_on) return 0u;
    if (mem_thermal_active) return 1u;
    if (active_gpu_load && gpu_busy_pm >= 500u && hot) return 1u;
    return 2u;
}

/* Domain-aware SM7475 thermal ceiling (% of non-turbo max), grounded in
 * marble_live.dts limits:
 *   - d0 (A510):  90->89%, 94->83%, 98->73%, 104->50%, >=110 C (emerg)->25%
 *   - d1 (A710):  98..106 C linear 100->65%, 106..110 C linear 65->35%, >=110 C->20%
 *   - d2 (X2):    100..107 C linear 100->65%, 107..110 C linear 65->30%, >=110 C->15%
 *   - DDR >=90 C: clamps d0<=66%, d1/d2<=85%
 *   - emerg_latch (110 C trip / 100 C clear): enforces min safe OPP floor
 *   - sensor_fault (TSENS uninitialized/stale/OOB): fail-safe cap (66%/50%/40%) */
static inline uint32_t marble_thermal_domain_cap_pct_ex(
    unsigned domain,
    int32_t domain_mc,
    int32_t p_hot_mc,
    int mem_thermal_active,
    int emerg_latch,
    int sensor_fault)
{
    uint32_t pct = 100u;
    const int dom_valid = marble_thermal_valid_mc(domain_mc);
    const int phot_valid = marble_thermal_valid_mc(p_hot_mc);
    /* d1 (A710) and d2 (X2) share the tsens0 die bank: heat from either
     * cluster raises the other's sensors, so both cap on the hotter of the
     * two. Capping only the hot cluster let the cool one keep heating it. */
    int32_t shared_mc = MARBLE_THERM_NONE;
    if (dom_valid) shared_mc = domain_mc;
    if (phot_valid && (shared_mc == MARBLE_THERM_NONE || p_hot_mc > shared_mc)) shared_mc = p_hot_mc;
    const int shared_valid = marble_thermal_valid_mc(shared_mc);

    if (domain == 0u) {
        if (emerg_latch || (dom_valid && domain_mc >= MARBLE_THERM_EMERG_MC)) {
            pct = MARBLE_THERM_D0_EMERG_PCT;
        } else if ((dom_valid && domain_mc >= 102000) ||
                   (phot_valid && p_hot_mc >= 104000)) {
            pct = 50u;
        } else if ((dom_valid && domain_mc >= 96000) ||
                   (phot_valid && p_hot_mc >= 99000)) {
            pct = 73u;
        } else if ((dom_valid && domain_mc >= 90000) ||
                   (phot_valid && p_hot_mc >= 94000)) {
            pct = 83u;
        } else if ((dom_valid && domain_mc >= 85000) ||
                   (phot_valid && p_hot_mc >= 88000)) {
            pct = 89u;
        }
        if (mem_thermal_active && pct > 66u) pct = 66u;
        if (sensor_fault && pct > MARBLE_THERM_D0_FAULT_PCT) pct = MARBLE_THERM_D0_FAULT_PCT;
        return pct;
    }
    if (domain == 1u) {
        if (emerg_latch || (dom_valid && domain_mc >= MARBLE_THERM_EMERG_MC)) {
            pct = MARBLE_THERM_D1_EMERG_PCT;
        } else if (shared_valid && shared_mc >= 102000) {
            pct = 42u - (uint32_t)(((uint64_t)(shared_mc - 102000) * 17ull) / 8000ull);
        } else if (shared_valid && shared_mc >= 88000) {
            pct = 48u - (uint32_t)(((uint64_t)(shared_mc - 88000) * 6ull) / 14000ull);
        } else if (shared_valid && shared_mc >= 84000) {
            pct = 60u - (uint32_t)(((uint64_t)(shared_mc - 84000) * 12ull) / 4000ull);
        } else if (shared_valid && shared_mc >= 74000) {
            pct = 100u - (uint32_t)(((uint64_t)(shared_mc - 74000) * 40ull) / 10000ull);
        }
        if (mem_thermal_active && pct > 85u) pct = 85u;
        if (sensor_fault && pct > MARBLE_THERM_D1_FAULT_PCT) pct = MARBLE_THERM_D1_FAULT_PCT;
        return pct;
    }
    if (emerg_latch || (dom_valid && domain_mc >= MARBLE_THERM_EMERG_MC)) {
        pct = MARBLE_THERM_D2_EMERG_PCT;
    } else if (shared_valid && shared_mc >= 102000) {
        pct = 30u - (uint32_t)(((uint64_t)(shared_mc - 102000) * 10ull) / 8000ull);
    } else if (shared_valid && shared_mc >= 86000) {
        pct = 38u - (uint32_t)(((uint64_t)(shared_mc - 86000) * 8ull) / 16000ull);
    } else if (shared_valid && shared_mc >= 82000) {
        pct = 52u - (uint32_t)(((uint64_t)(shared_mc - 82000) * 14ull) / 4000ull);
    } else if (shared_valid && shared_mc >= 72000) {
        pct = 100u - (uint32_t)(((uint64_t)(shared_mc - 72000) * 48ull) / 10000ull);
    }
    if (mem_thermal_active && pct > 85u) pct = 85u;
    if (sensor_fault && pct > MARBLE_THERM_D2_FAULT_PCT) pct = MARBLE_THERM_D2_FAULT_PCT;
    return pct;
}

static inline uint32_t marble_thermal_domain_cap_pct(
    unsigned domain,
    int32_t domain_mc,
    int32_t p_hot_mc,
    int mem_thermal_active)
{
    return marble_thermal_domain_cap_pct_ex(domain, domain_mc, p_hot_mc, mem_thermal_active, 0, 0);
}

static inline uint32_t marble_thermal_domain_cap_khz_ex(
    unsigned domain,
    uint32_t non_turbo_max_khz,
    uint32_t e_floor_khz,
    int32_t domain_mc,
    int32_t p_hot_mc,
    int mem_thermal_active,
    int display_on,
    int emerg_latch,
    int sensor_fault)
{
    const uint32_t pct = marble_thermal_domain_cap_pct_ex(
        domain, domain_mc, p_hot_mc, mem_thermal_active, emerg_latch, sensor_fault);
    uint64_t cap = ((uint64_t)non_turbo_max_khz * (uint64_t)pct) / 100ull;
    if (!display_on) {
        if (domain == 0u && cap > MARBLE_PANEL_OFF_D0_MAX_KHZ) cap = MARBLE_PANEL_OFF_D0_MAX_KHZ;
        if (domain == 1u && cap > MARBLE_PANEL_OFF_D1_MAX_KHZ) cap = MARBLE_PANEL_OFF_D1_MAX_KHZ;
        if (domain == 2u && cap > MARBLE_PANEL_OFF_D2_MAX_KHZ) cap = MARBLE_PANEL_OFF_D2_MAX_KHZ;
    }
    /* Thermal safety always overrides a user-configured marble-e-min floor:
     * during emergency throttling, TSENS faults, and once the little cluster
     * passes its first thermal knee, the cap is the binding limit. */
    const int therm_override = emerg_latch || sensor_fault ||
        (marble_thermal_valid_mc(domain_mc) && domain_mc >= 90000) ||
        (marble_thermal_valid_mc(p_hot_mc) && p_hot_mc >= 95000);
    if (!therm_override && domain == 0u && e_floor_khz && non_turbo_max_khz >= 1500000u && cap < e_floor_khz) {
        cap = e_floor_khz;
    }
    if (cap > non_turbo_max_khz) cap = non_turbo_max_khz;
    return (uint32_t)cap;
}

static inline uint32_t marble_thermal_domain_cap_khz(
    unsigned domain,
    uint32_t non_turbo_max_khz,
    uint32_t e_floor_khz,
    int32_t domain_mc,
    int32_t p_hot_mc,
    int mem_thermal_active,
    int display_on)
{
    return marble_thermal_domain_cap_khz_ex(
        domain, non_turbo_max_khz, e_floor_khz, domain_mc, p_hot_mc,
        mem_thermal_active, display_on, 0, 0);
}

/* Highest non-turbo index <= cap_khz, preserving d0 E-floor when set. */
static inline unsigned marble_effective_max_index(
    const uint32_t *khz,
    unsigned count,
    unsigned domain,
    uint32_t cap_khz,
    uint32_t e_floor_khz)
{
    if (!count || !khz) return 0u;
    const unsigned top = count - 1u;
    unsigned min_idx = 0u;
    if (domain == 0u && e_floor_khz > 0u && khz[top] >= 1500000u) {
        while (min_idx < top && khz[min_idx] < e_floor_khz) ++min_idx;
    }
    uint32_t eff_cap = khz[top];
    if (cap_khz > 0u && cap_khz < eff_cap) eff_cap = cap_khz;
    /* A floor above the cap yields to the cap instead of voting an OPP the
     * thermal ceiling forbids. */
    if (khz[min_idx] > eff_cap) min_idx = 0u;
    unsigned best = min_idx;
    for (unsigned i = min_idx; i <= top; ++i) {
        if (khz[i] <= eff_cap) best = i;
    }
    return best;
}

/* Per-cluster SM7475 target-load curve weighted by marble_live.dts
 * dynamic-power-coefficient (A510=100, A710=257, X2=509):
 *   d0 (A510):  80% target load (125% headroom), peak jump >= 88%
 *   d1 (A710):  76% target load (132% headroom), peak jump >= 88%
 *   d2 (X2):    80% target load (125% headroom), peak jump >= 90% */
static inline unsigned marble_cluster_target_index_ex(
    const uint32_t *khz,
    unsigned count,
    unsigned domain,
    unsigned cur_idx,
    uint32_t busy_pm,
    unsigned eff_max,
    int fast_ramp)
{
    if (!count || !khz) return 0u;
    if (eff_max >= count) eff_max = count - 1u;
    if (cur_idx >= count) cur_idx = eff_max;
    const uint32_t peak_pm = (domain == 0u) ? 880u : (domain == 1u ? (fast_ramp ? 820u : 880u) : (fast_ramp ? 850u : 900u));
    const uint32_t headroom = (domain == 0u) ? 125u : (domain == 1u ? (fast_ramp ? 140u : 132u) : (fast_ramp ? 135u : 125u));
    const uint32_t hispeed = (domain == 0u) ? 1209600u
        : (domain == 1u ? MARBLE_BIG_EFF_FLOOR_KHZ : 1497600u);
    if (busy_pm >= peak_pm) {
        if (fast_ramp || khz[cur_idx] >= hispeed) return eff_max;
        unsigned hi = 0u;
        while (hi < eff_max && khz[hi] < hispeed) ++hi;
        return hi;
    }
    if (busy_pm < 80u) return 0u;
    const uint64_t need = (uint64_t)khz[cur_idx] * (uint64_t)busy_pm * (uint64_t)headroom / 100000ull;
    unsigned want = 0u;
    while (want < eff_max && khz[want] < need) ++want;
    /* A710 efficiency knee from SM7475 power model: avoid lingering below 1440 MHz
     * under sustained active load (>= 75%); lighter desktop/60fps load drops freely to low OPPs. */
    if (domain == 1u && busy_pm >= 750u) {
        while (want < eff_max && khz[want] < MARBLE_BIG_EFF_FLOOR_KHZ) ++want;
    }
    return want > eff_max ? eff_max : want;
}

static inline unsigned marble_cluster_target_index(
    const uint32_t *khz,
    unsigned count,
    unsigned domain,
    unsigned cur_idx,
    uint32_t busy_pm,
    unsigned eff_max)
{
    return marble_cluster_target_index_ex(khz, count, domain, cur_idx, busy_pm, eff_max, 0);
}

/* Equal-capacity Cortex-X2 frequency matching an A710 clock (FEAS cpufreq.c parity). */
static inline uint32_t marble_prime_parity_khz(uint32_t big_khz)
{
    return (uint32_t)(((uint64_t)big_khz * MARBLE_CAP_BIG) / MARBLE_CAP_PRIME);
}

/* Skin-proxy thermal cap driven by battery temperature (0.01 C units), ported
 * from lineage-marble-devs SM7475 thermal policy with equal-capacity Prime pairing:
 *   d0 (A510): uncapped to preserve responsiveness
 *   bat >= 40.5 C: trim X2 top OPPs first (2476 -> 1051 MHz), A710 -> 1440 MHz
 *   bat >= 44.0 C (~48 C skin): Big <= 1113.6 MHz, Prime <= parity (~1051 MHz)
 *   bat >= 47.0 C (~51 C skin): Big <= 883.2 MHz,  Prime <= parity (~834 MHz) */
static inline uint32_t marble_skin_domain_cap_khz(
    unsigned domain,
    int32_t bat_c100,
    uint32_t non_turbo_max_khz)
{
    if (domain == 0u || bat_c100 <= 0) return non_turbo_max_khz;
    uint32_t cap = non_turbo_max_khz;
    if (bat_c100 >= 5000) {
        cap = (domain == 1u) ? 1113600u : marble_prime_parity_khz(1113600u);
    } else if (bat_c100 >= 4750) {
        cap = (domain == 1u) ? 1440000u : marble_prime_parity_khz(1440000u);
    } else if (bat_c100 >= 4450) {
        const uint32_t span = 4750u - 4450u;
        const uint32_t prog = (uint32_t)(bat_c100 - 4450);
        if (domain == 1u) {
            const uint32_t floor_khz = 1766400u;
            const uint32_t hi = non_turbo_max_khz > floor_khz ? non_turbo_max_khz : floor_khz;
            cap = hi - (uint32_t)(((uint64_t)(hi - floor_khz) * prog) / span);
        } else {
            const uint32_t hi = non_turbo_max_khz > MARBLE_PRIME_SOFT_CAP_KHZ
                ? MARBLE_PRIME_SOFT_CAP_KHZ : non_turbo_max_khz;
            const uint32_t lo = 1497600u;
            cap = hi > lo ? (hi - (uint32_t)(((uint64_t)(hi - lo) * prog) / span)) : hi;
        }
    }
    return cap < non_turbo_max_khz ? cap : non_turbo_max_khz;
}

/* Shared SM7475 GPU ceiling (L1..L7) aligned with marble_live.dts cx-rail cliffs:
 *   L1-L3 (220-324 MHz): cx=0x40, bus 1-2
 *   L4-L6 (364-515 MHz): cx=0x80, bus 3-6
 *   L7    (580 MHz):     cx=0xc0, bus 11 */
static inline unsigned marble_skin_gpu_cap_level(int32_t bat_c100, int lpm_on, int panel_on)
{
    if (!panel_on) return 1u;
    unsigned cap = 7u;
    if (lpm_on && cap > 5u) cap = 5u;
    if (bat_c100 >= 4900 && cap > 3u) cap = 3u;
    else if (bat_c100 >= 4600 && cap > 5u) cap = 5u;
    return cap;
}

static inline uint32_t marble_lpm_domain_cap_khz(unsigned domain, uint32_t non_turbo_max_khz)
{
    const uint32_t lim = (domain == 0u) ? MARBLE_LPM_D0_MAX_KHZ
        : (domain == 1u ? MARBLE_LPM_D1_MAX_KHZ : MARBLE_LPM_D2_MAX_KHZ);
    return lim < non_turbo_max_khz ? lim : non_turbo_max_khz;
}

#endif /* MARBLE_SCHED_POLICY_H */
