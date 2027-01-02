// SPDX-License-Identifier: BSD-2-Clause-Patent
// SM7475 EPSS CPU/L3 DVFS, TSENS v2 thermal ceilings, and RPMh BCM DDR/LLCC
// voting aligned with UniXNU-fuxi (CpuFreqProbe + ThermalPolicy) and marble_live.dts.
#include <IOKit/IOLib.h>
#include <IOKit/IODeviceMemory.h>
#include <IOKit/IOPlatformExpert.h>
#include <arm/machine_routines.h>
#include <kern/thread.h>
#include <kern/sched_prim.h>
#include <pexpert/pexpert.h>
#include <string.h>
#include "MarbleCpuIdlePolicy.h"
#include "MarbleEpss.h"
#include "MarbleGpuThermal.h"
#include "MarbleSchedPolicy.h"
#include "MarbleIpaBandwidth.h"
#include "QcomRpmh.h"

extern "C" {
extern volatile uint32_t armcpu_smp_running, armcpu_smp_requested;
extern volatile uint32_t armcpu_smp_step[8], armcpu_smp_fail[8];
extern volatile int32_t armcpu_smp_psci_rc[8];
extern volatile uint32_t armcpu_core_timer[8], armcpu_core_sgi[8];
extern volatile uint64_t armcpu_ipi_sent, armcpu_ipi_interrupts;
extern volatile uint32_t armcpu_gic_boot[8];
extern unsigned int vm_page_free_count;
uint64_t sheng_cpu_idle_mach(int cpu);
extern volatile uint32_t sheng_sched_low_power __attribute__((weak_import));
extern volatile uint32_t marble_low_power_mode __attribute__((weak_import));
extern volatile int32_t native_battery_stats[16];
extern int marble_edge_prime_cpu __attribute__((weak_import));
extern volatile uint32_t marble_prime_stats[4] __attribute__((weak_import));
}

static int gPrimeCpuId = -1;
static volatile uint32_t gGovWake = 0;
static volatile uint64_t gTouchBoostUntilAbs = 0;
static uint64_t gTouchBoostHoldAbs = 0;
static bool governorRunning = false;

static bool touchBoostActive()
{
    const uint64_t until = __atomic_load_n(&gTouchBoostUntilAbs, __ATOMIC_ACQUIRE);
    return until && mach_absolute_time() < until;
}

static uint32_t touchFloorKHz(unsigned domain)
{
    // SM7475 active scroll floors: keep A710/X2 off the 1440 MHz cliff between flicks
    // while idle still drops cleanly to min clocks.
    return (domain == 0u) ? 1209600u : (domain == 1u ? 1766400u : 1766400u);
}

static void govSleepMs(uint32_t ms)
{
    uint64_t delta = 0;
    nanoseconds_to_absolutetime(uint64_t(ms) * 1000000ull, &delta);
    const uint64_t deadline = mach_absolute_time() + delta;
    if (__atomic_exchange_n(&gGovWake, 0u, __ATOMIC_ACQ_REL)) return;
    assert_wait_deadline(event_t(&gGovWake), THREAD_UNINT, deadline);
    if (__atomic_load_n(&gGovWake, __ATOMIC_ACQUIRE)) {
        clear_wait(current_thread(), THREAD_AWAKENED);
        __atomic_store_n(&gGovWake, 0u, __ATOMIC_RELEASE);
        return;
    }
    thread_block(THREAD_CONTINUE_NULL);
    __atomic_store_n(&gGovWake, 0u, __ATOMIC_RELEASE);
}

static void govKick()
{
    if (!__atomic_load_n(&governorRunning, __ATOMIC_ACQUIRE)) return;
    __atomic_store_n(&gGovWake, 1u, __ATOMIC_RELEASE);
    thread_wakeup(event_t(&gGovWake));
}

static unsigned domainFrequency[3], domainState[3];
static unsigned domainHwState[3], domainEnabled[3], domainHwMismatch[3];
static uint32_t domainHwSettled;
extern "C" {
volatile uint32_t marble_cpu_l3[4];
volatile uint32_t marble_cpu_screen_budget[8];
volatile uint64_t marble_cpu_idle_power[24], marble_cpu_l3_power[8];
extern volatile uint64_t marble_gpu_boost_active;
extern volatile uint32_t marble_gpu_busy_pm;
// Live telemetry for RootStage2 inspection:
// [0..2] domain real kRegDomainState kHz, [3..5] domain voted kHz,
// [6..8] domain busy %, [9..11] min observed kRegDomainState kHz at busy >= 85%,
// [12] L3 vote state, [13] memBcm tier, [14] memBcm sends, [15] memBcm fails.
volatile uint32_t marble_cpu_dvfs_diag[16];
// [0] ready, [1] cur tier, [2] want tier, [3] sends, [4] fails, [5] lock skips,
// [6..8] SH0/MC0/ACV last vote, [9] governor ticks, [10..12] SH0/MC0/ACV addr,
// [13] maxTier, [14] clamps, [15] hiStreak.
volatile uint32_t marble_cpu_mem_diag[16];
// Live SM7475 TSENS temperatures in millidegrees C: [d0, d1, d2, gpu, ddr].
volatile int32_t marble_thermal_now[5] = {
    MARBLE_THERM_NONE, MARBLE_THERM_NONE, MARBLE_THERM_NONE,
    MARBLE_THERM_NONE, MARBLE_THERM_NONE
};
// All 32 raw SM7475 TSENS v2 channels (tsens0 ch 0..15, tsens1 ch 0..15) in mC.
volatile int32_t marble_tsens_zones[32];
// [0..2] cpu d0/d1/d2 mC, [3] gpu mC, [4] ddr mC, [5] mem_thermal_active,
// [6..8] cap_khz[0..2], [9..11] lmh_clip_cnt[0..2],
// [12] e_floor_khz, [13] bright_quiet, [14] l3_quiet, [15] tsens_ticks,
// [16] zone_valid_mask, [17] zone_fault_mask, [18..22] zone_missing[0..4].
volatile uint32_t marble_cpu_thermal_diag[24];
// [0] emerg_mask (d0|d1|d2), [1] crit_streak, [2] shutdown_triggered,
// [3] stale_streak, [4] sensor_fault, [5] hottest_zone, [6] peak_mc, [7] tsens_ready.
volatile uint32_t marble_cpu_thermal_safety_diag[8];
}

// Per-domain active CPU masks/counts derived once from the boot topology.
static uint32_t domainCpuMask[3];
static unsigned domainCpuCount[3];
static unsigned domainCpuLanes[3];
struct DomainLevels {
    unsigned count;
    uint8_t index[40];
    uint32_t khz[40];
};
static DomainLevels domLevels[3];
static DomainLevels l3Levels;
static uint32_t domainDcvsCtrl[3];
static unsigned domainLutKHz[3][40];
static unsigned domainLutCount[3];
static unsigned curLevelIdx[3];
static unsigned curBusyPct[3];
static unsigned l3CurIdx;
static bool memBcmEnabled = true;
static bool brightSaveEnabled = true;
static uint32_t baseEFloorKHz = MARBLE_DEFAULT_E_FLOOR_KHZ;

static MarbleCpuIdlePolicy idlePolicy;
static IOMemoryMap *frequencyMap, *voteMemoryMap;
static volatile uint32_t *frequencyRegisters, *voteRegisters;
static unsigned minimumState[3], lowState[3], midState[3], peakState[3], screenOffState[3], configuredDomains;
static unsigned l3Minimum, l3MidState, l3Maximum, l3CurrentState;
static unsigned voteLock, votesReady;
static bool displayOn = true, l3Low = false, dvfsEnabled = true;
static bool l3Available = false;
static uint64_t idleSince[8], idleElapsed[8];
static uint64_t l3SampleTicks, l3LastSample, l3PreviousIdle[8];
static uint64_t dvfsSampleTicks, dvfsLastSample, dvfsPreviousIdle[8];
static MarbleL3IdlePolicy l3Policy;
static MarbleCpuDvfsPolicy dvfsPolicy;

// SM7475 TSENS v2 windows (marble_live.dts: tsens0@c263000/c222000, tsens1@c265000/c223000).
struct MarbleTsens {
    IOMemoryMap *tmMap[2];
    IOMemoryMap *srotMap[2];
    volatile uint32_t *tm[2];
    volatile uint32_t *srot[2];
    uint32_t ctrl[2];
    bool ready;
};
static MarbleTsens gTsens;

struct MarbleBcmInfo {
    uint32_t address;
    uint32_t unit;
    uint16_t width;
    uint16_t buswidth;
    uint8_t vcd;
    bool fixed;
    bool found;
};

struct MarbleMemBcm {
    IOMemoryMap *rscMap;
    volatile uint32_t *rsc;
    QcomRscLayout layout;
    MarbleBcmInfo bcm[8]; // SH0, MC0, ACV, SN3, SN0, SH1, CN0, IP0
    unsigned ipaTier;
    bool ready;
    unsigned tier;
};

static MarbleMemBcm gMemBcm;
static unsigned ipaRequested;
extern "C" void marble_ipa_request_bw(unsigned tier) {
    if (tier > 4) return;
    const unsigned prev=__atomic_exchange_n(&ipaRequested,tier,__ATOMIC_ACQ_REL);
    // The governor can sleep for 500 ms with the panel off. Only a promotion
    // needs an immediate RPMh transaction. Coalesce demotions on its next tick.
    if (tier>prev) govKick();
}
static constexpr uint64_t kAppsRscBase = 0x17a20000ULL, kAppsRscSize = 0x10000ULL;
static constexpr uint32_t kAppsRscTcsOff = 0xd00u;
static constexpr unsigned kAppsRscTcs2 = 2u;
static constexpr uint64_t kCmdDbBase = 0x80860000ULL, kCmdDbSize = 0x20000ULL;

extern "C" void native_marble_system_sleep_configure(void);

static void epssDelayUs(void *, unsigned usec)
{
    IODelay(usec);
}

static void writeDomainPerf(volatile uint32_t *base, unsigned domain, unsigned state)
{
    if (domain >= 3u || !domainCpuMask[domain]) return;
    // Topology-derived domain-local lane mask selects only lanes owned by XNU.
    marble_epss_write_vote_masked(base, domain, domainDcvsCtrl[domain], domainCpuLanes[domain], domainCpuMask[domain], state);
}

static unsigned readDomainStateKHz(unsigned domain)
{
    if (!frequencyRegisters || !(configuredDomains & (1u << domain))) return 0;
    return marble_epss_read_hw_khz(frequencyRegisters, domain);
}

static unsigned votedKHzForState(unsigned domain, unsigned state)
{
    if (domain < 3 && state < domainLutCount[domain]) return domainLutKHz[domain][state];
    return 0;
}

static unsigned activeStateForDomain(unsigned domain)
{
    if (!displayOn) return screenOffState[domain];
    if (!dvfsEnabled) return peakState[domain];
    const DomainLevels &l = domLevels[domain];
    if (l.count > 0 && curLevelIdx[domain] < l.count)
        return l.index[curLevelIdx[domain]];
    const uint8_t tier = dvfsPolicy.tier(domain);
    return tier == 0 ? lowState[domain] : tier == 1 ? midState[domain] : peakState[domain];
}

static void voteDomainState(unsigned domain, unsigned state)
{
    if (!(configuredDomains & (1u << domain))) return;
    uint64_t before, after;
    __asm__ volatile("mrs %0,cntpct_el0" : "=r"(before));
    voteRegisters[kEpssPdmemVoteOff / 4 + domain] = state;
    writeDomainPerf(frequencyRegisters, domain, state);
    __asm__ volatile("dsb sy" ::: "memory");
    const MarbleEpssSample s = marble_epss_read_sample(frequencyRegisters, domain);
    const uint32_t votedKHz = votedKHzForState(domain, s.vote_rb);
    __atomic_store_n(&domainState[domain], s.vote_rb, __ATOMIC_RELAXED);
    __atomic_store_n(&domainHwState[domain], s.hw_ratio, __ATOMIC_RELAXED);
    __atomic_store_n(&domainEnabled[domain], s.en, __ATOMIC_RELAXED);
    if (s.hw_ratio != 0u)
        __atomic_fetch_or(&domainHwSettled, 1u << domain, __ATOMIC_RELAXED);
    else if (s.vote_rb != 0u)
        __atomic_fetch_add(&domainHwMismatch[domain], 1u, __ATOMIC_RELAXED);
    marble_cpu_idle_power[17 + domain] = s.vote_rb;
    marble_cpu_dvfs_diag[domain] = s.hw_khz;
    marble_cpu_dvfs_diag[3 + domain] = votedKHz;
    __asm__ volatile("mrs %0,cntpct_el0" : "=r"(after));
    if (after - before > marble_cpu_idle_power[20 + domain])
        marble_cpu_idle_power[20 + domain] = after - before;
}

static void voteForDomain(unsigned domain)
{
    if (!(configuredDomains & (1u << domain))) return;
    unsigned state = minimumState[domain];
    const bool lpmOn = (&marble_low_power_mode &&
                        __atomic_load_n(&marble_low_power_mode, __ATOMIC_RELAXED) != 0u);
    const bool touchOn = displayOn && dvfsEnabled && !lpmOn && touchBoostActive();
    const unsigned holdBusyPct = touchOn ? 25u : 55u;
    if (idlePolicy.active(domain)) {
        state = activeStateForDomain(domain);
    } else if (displayOn && dvfsEnabled && (touchOn || curBusyPct[domain] >= holdBusyPct)) {
        // Hold current voted state across brief WFI pauses while interacting or busy,
        // so 120 Hz frames never stall at minimum OPPs while idle drops cleanly.
        state = activeStateForDomain(domain);
    }
    voteDomainState(domain, state);
}

extern "C" void native_marble_cpu_touch_kick(void)
{
    if (!__atomic_load_n(&votesReady, __ATOMIC_ACQUIRE)) return;
    const bool lpmOn = (&marble_low_power_mode &&
                        __atomic_load_n(&marble_low_power_mode, __ATOMIC_RELAXED) != 0u);
    if (lpmOn || !displayOn) return;
    if (!gTouchBoostHoldAbs) {
        nanoseconds_to_absolutetime(500000000ull, &gTouchBoostHoldAbs);
    }
    const uint64_t now = mach_absolute_time();
    const uint64_t prev = __atomic_load_n(&gTouchBoostUntilAbs, __ATOMIC_RELAXED);
    __atomic_store_n(&gTouchBoostUntilAbs, now + gTouchBoostHoldAbs, __ATOMIC_RELEASE);
    // Wake governor immediately on fresh touch edge (avoid 16 ms polling lag on finger-down).
    if (!prev || now >= prev) govKick();
}

static uint64_t counterTicks()
{
    uint64_t ticks;
    __asm__ volatile("mrs %0,cntpct_el0" : "=r"(ticks));
    return ticks;
}

static void setL3State(unsigned state, bool isLow)
{
    if (!l3Available || l3CurrentState == state) return;
    frequencyRegisters[0x90 / 4] = state;
    __asm__ volatile("dsb sy" ::: "memory");
    l3CurrentState = state;
    l3Low = isLow;
    ++marble_cpu_l3_power[isLow ? 2 : 3];
    marble_cpu_l3_power[4] = frequencyRegisters[0x90 / 4];
    marble_cpu_l3_power[5] = isLow;
}

static void setL3(bool low)
{
    setL3State(low ? l3Minimum : l3Maximum, low);
}

// Fallback idle-hook DVFS path used only if governor thread failed to start.
static void updateActiveDvfs(uint64_t now)
{
    if (!displayOn || !dvfsEnabled) return;
    if (idlePolicy.allIdle()) {
        if (l3Available && !dvfsPolicy.anyElevated() && !__atomic_load_n(&marble_cpu_mem_diag[1], __ATOMIC_RELAXED))
            setL3State(l3Minimum, true);
        return;
    }
    if (__atomic_load_n(&marble_gpu_boost_active, __ATOMIC_ACQUIRE) != 0) {
        const bool wasDown = dvfsPolicy.tier(0) < 2 || dvfsPolicy.tier(1) < 2 || dvfsPolicy.tier(2) < 2 || dvfsPolicy.l3Mid();
        if (wasDown) {
            dvfsPolicy.reset(2);
            for (unsigned d = 0; d < 3; ++d) {
                if (domLevels[d].count) curLevelIdx[d] = domLevels[d].count - 1;
                if (idlePolicy.active(d)) voteForDomain(d);
            }
        }
        if (l3Available && l3CurrentState != l3Maximum) setL3State(l3Maximum, false);
        return;
    }
    if (dvfsLastSample && now > dvfsLastSample && now - dvfsLastSample < dvfsSampleTicks) {
        if (l3Available && l3CurrentState == l3Minimum) {
            setL3State(dvfsPolicy.l3Mid() ? l3MidState : l3Maximum, dvfsPolicy.l3Mid());
        }
        return;
    }
    unsigned domainBusiest[3] = {};
    unsigned overallBusiest = 0;
    const uint64_t span = (dvfsLastSample && now > dvfsLastSample) ? (now - dvfsLastSample) : 0;
    for (unsigned cpu = 0; cpu < 8; ++cpu) {
        if (!idlePolicy.owns(cpu)) continue;
        const uint64_t elapsed = idleElapsed[cpu] + (idleSince[cpu] ? now - idleSince[cpu] : 0);
        if (span) {
            const uint64_t delta = elapsed >= dvfsPreviousIdle[cpu] ? (elapsed - dvfsPreviousIdle[cpu]) : 0;
            const unsigned busy = delta >= span ? 0 : unsigned((span - delta) * 100 / span);
            const unsigned dom = idlePolicy.domain(cpu);
            if (busy > domainBusiest[dom]) domainBusiest[dom] = busy;
            if (busy > overallBusiest) overallBusiest = busy;
        }
        dvfsPreviousIdle[cpu] = elapsed;
    }
    if (span) {
        for (unsigned d = 0; d < 3; ++d) {
            if (dvfsPolicy.updateDomain(d, domainBusiest[d]) && idlePolicy.active(d)) {
                voteForDomain(d);
            }
        }
        if (l3Available) {
            (void)dvfsPolicy.updateActiveL3(overallBusiest);
            setL3State(dvfsPolicy.l3Mid() ? l3MidState : l3Maximum, dvfsPolicy.l3Mid());
        }
    } else if (l3Available && l3CurrentState == l3Minimum) {
        setL3State(l3Maximum, false);
    }
    dvfsLastSample = now;
}

static void updateIdleL3(uint64_t now)
{
    if (displayOn || !l3Available) return;
    const bool allIdle = idlePolicy.allIdle();
    if (!allIdle && l3LastSample && now - l3LastSample < l3SampleTicks) return;
    unsigned busiest = 0;
    for (unsigned cpu = 0; cpu < 8; ++cpu) {
        if (!idlePolicy.owns(cpu)) continue;
        const uint64_t elapsed = idleElapsed[cpu] + (idleSince[cpu] ? now - idleSince[cpu] : 0);
        if (l3LastSample && now > l3LastSample) {
            const uint64_t span = now - l3LastSample;
            const uint64_t delta = elapsed - l3PreviousIdle[cpu];
            const unsigned busy = delta >= span ? 0 : unsigned((span - delta) * 100 / span);
            if (busy > busiest) busiest = busy;
        }
        l3PreviousIdle[cpu] = elapsed;
    }
    if (allIdle) setL3(true);
    else if (l3LastSample) setL3(l3Policy.update(false, busiest));
    l3LastSample = now;
    marble_cpu_l3_power[6] = allIdle ? 0 : busiest;
    marble_cpu_l3_power[7] = l3Policy.quietSamples();
}

extern "C" void native_marble_cpu_idle(unsigned physical, bool entering)
{
    if (!__atomic_load_n(&votesReady, __ATOMIC_ACQUIRE) || !idlePolicy.owns(physical)) return;
    const bool interrupts = ml_set_interrupts_enabled(false);
    while (__atomic_exchange_n(&voteLock, 1u, __ATOMIC_ACQUIRE))
        __asm__ volatile("yield");
    const unsigned domain = idlePolicy.domain(physical);
    const bool wasActive = (idlePolicy.active(domain) & (1u << physical)) != 0;
    const uint64_t now = counterTicks();
    if (entering && wasActive) idleSince[physical] = now;
    if (!entering && !wasActive && idleSince[physical]) {
        idleElapsed[physical] += now - idleSince[physical];
        idleSince[physical] = 0;
    }
    if (idlePolicy.change(physical, entering) && (configuredDomains & (1u << domain))) {
        voteForDomain(domain);
        ++marble_cpu_idle_power[(entering ? 11 : 14) + domain];
    }
    marble_cpu_idle_power[2 + domain] = idlePolicy.active(domain);
    if (entering == wasActive) {
        if (displayOn) {
            if (!__atomic_load_n(&governorRunning, __ATOMIC_RELAXED))
                updateActiveDvfs(now);
        } else {
            if (!__atomic_load_n(&governorRunning, __ATOMIC_RELAXED))
                updateIdleL3(now);
        }
    }
    __atomic_store_n(&voteLock, 0u, __ATOMIC_RELEASE);
    ml_set_interrupts_enabled(interrupts);
}

extern "C" void native_marble_cpu_display_power(bool on)
{
    if (!__atomic_load_n(&votesReady, __ATOMIC_ACQUIRE)) return;
    const bool interrupts = ml_set_interrupts_enabled(false);
    while (__atomic_exchange_n(&voteLock, 1u, __ATOMIC_ACQUIRE))
        __asm__ volatile("yield");
    const bool changed = displayOn != on;
    if (changed) {
        displayOn = on;
        if (&sheng_sched_low_power) {
            const uint32_t lpm = &marble_low_power_mode ? __atomic_load_n(&marble_low_power_mode, __ATOMIC_RELAXED) : 0u;
            __atomic_store_n(&sheng_sched_low_power, (on && !lpm) ? 0u : 1u, __ATOMIC_RELEASE);
        }
        marble_cpu_screen_budget[0] = on;
        l3LastSample = 0;
        dvfsLastSample = 0;
        if (on) {
            dvfsPolicy.reset(2);
            for (unsigned d = 0; d < 3; ++d) {
                if (domLevels[d].count) curLevelIdx[d] = domLevels[d].count - 1;
            }
            if (l3Levels.count) l3CurIdx = l3Levels.count - 1;
            setL3(l3Policy.update(true, 0));
        } else {
            // DISPLAY_INACTIVE parity (lineage-marble-devs 3d252821): immediately release
            // Prime X2 and active floors on screen-off instead of waiting for governor poll.
            if (&marble_edge_prime_cpu)
                __atomic_store_n(&marble_edge_prime_cpu, -1, __ATOMIC_RELEASE);
            for (unsigned d = 0; d < 3; ++d) curLevelIdx[d] = 0;
            l3CurIdx = 0;
            if (__atomic_load_n(&governorRunning, __ATOMIC_RELAXED))
                setL3State(l3Minimum, true);
            else
                updateIdleL3(counterTicks());
        }
        for (unsigned domain = 0; domain < 3; ++domain) {
            voteForDomain(domain);
            marble_cpu_screen_budget[4 + domain] = uint32_t(marble_cpu_idle_power[17 + domain]);
        }
        ++marble_cpu_screen_budget[7];
    }
    __atomic_store_n(&voteLock, 0u, __ATOMIC_RELEASE);
    ml_set_interrupts_enabled(interrupts);
    if (changed && on) govKick();
}

extern "C" void native_marble_cpu_l3_sleep(bool asleep)
{
    if (!__atomic_load_n(&votesReady, __ATOMIC_ACQUIRE)) return;
    const bool interrupts = ml_set_interrupts_enabled(false);
    while (__atomic_exchange_n(&voteLock, 1u, __ATOMIC_ACQUIRE))
        __asm__ volatile("yield");
    if (asleep) {
        setL3(true);
        l3LastSample = 0;
    } else if (displayOn) setL3(l3Policy.update(true, 0));
    __atomic_store_n(&voteLock, 0u, __ATOMIC_RELEASE);
    ml_set_interrupts_enabled(interrupts);
}

static bool initTsens()
{
    static const uint64_t kTmBase[2] = {0x0c263000ULL, 0x0c265000ULL};
    static const uint64_t kSrotBase[2] = {0x0c222000ULL, 0x0c223000ULL};
    for (unsigned c = 0; c < 2; ++c) {
        auto *tmMem = IODeviceMemory::withRange(kTmBase[c], 0x1000);
        auto *srMem = IODeviceMemory::withRange(kSrotBase[c], 0x1000);
        gTsens.tmMap[c] = tmMem ? tmMem->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;
        gTsens.srotMap[c] = srMem ? srMem->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;
        OSSafeReleaseNULL(tmMem);
        OSSafeReleaseNULL(srMem);
        if (!gTsens.tmMap[c] || !gTsens.srotMap[c]) return false;
        gTsens.tm[c] = reinterpret_cast<volatile uint32_t *>(gTsens.tmMap[c]->getVirtualAddress());
        gTsens.srot[c] = reinterpret_cast<volatile uint32_t *>(gTsens.srotMap[c]->getVirtualAddress());
        gTsens.ctrl[c] = gTsens.srot[c][0x4 / 4];
    }
    gTsens.ready = true;
    IOLog("MarbleCPU: TSENS ready ctrl0=%x ctrl1=%x\n", gTsens.ctrl[0], gTsens.ctrl[1]);
    return true;
}

static int32_t readTsensSensor(unsigned ctrlIdx, unsigned sensor)
{
    if (!gTsens.ready || ctrlIdx >= 2 || sensor >= 16) return MARBLE_THERM_NONE;
    if (!MarbleGpuThermal::thermal_sensor_enabled(gTsens.ctrl[ctrlIdx], sensor)) return MARBLE_THERM_NONE;
    uint32_t status[3];
    unsigned n = 0;
    do {
        status[n++] = gTsens.tm[ctrlIdx][(0xa0 + 4 * sensor) / 4];
    } while (n < 3 && !(status[n - 1] & MarbleGpuThermal::THERMAL_STATUS_VALID));
    int32_t mc = MARBLE_THERM_NONE;
    return MarbleGpuThermal::thermal_pick(status, n, &mc) ? mc : MARBLE_THERM_NONE;
}

static void sampleTsens()
{
    if (!gTsens.ready) return;
    for (unsigned c = 0; c < 2; ++c) {
        for (unsigned s = 0; s < 16; ++s) {
            __atomic_store_n(&marble_tsens_zones[c * 16 + s], readTsensSensor(c, s), __ATOMIC_RELAXED);
        }
    }
    // Exact SM7475 channel mapping from marble_live.dts:
    //   d0 (Silver A510): tsens1 ch 1..4
    //   d1 (Gold A710):   tsens0 ch 5..10
    //   d2 (Prime X2):    tsens0 ch 11..13
    //   gpu:              tsens0 ch 14..15
    //   ddr:              tsens1 ch 9
    auto maxRange = [](unsigned ctrlIdx, unsigned first, unsigned last) -> int32_t {
        int32_t best = MARBLE_THERM_NONE;
        for (unsigned s = first; s <= last; ++s) {
            const int32_t v = __atomic_load_n(&marble_tsens_zones[ctrlIdx * 16 + s], __ATOMIC_RELAXED);
            if (v != MARBLE_THERM_NONE && (best == MARBLE_THERM_NONE || v > best)) best = v;
        }
        return best;
    };
    const int32_t d0 = maxRange(1, 1, 4);
    const int32_t d1 = maxRange(0, 5, 10);
    const int32_t d2 = maxRange(0, 11, 13);
    const int32_t gpu = maxRange(0, 14, 15);
    const int32_t ddr = __atomic_load_n(&marble_tsens_zones[1 * 16 + 9], __ATOMIC_RELAXED);
    __atomic_store_n(&marble_thermal_now[0], d0, __ATOMIC_RELAXED);
    __atomic_store_n(&marble_thermal_now[1], d1, __ATOMIC_RELAXED);
    __atomic_store_n(&marble_thermal_now[2], d2, __ATOMIC_RELAXED);
    __atomic_store_n(&marble_thermal_now[3], gpu, __ATOMIC_RELAXED);
    __atomic_store_n(&marble_thermal_now[4], ddr, __ATOMIC_RELAXED);
    marble_cpu_thermal_diag[0] = uint32_t(d0);
    marble_cpu_thermal_diag[1] = uint32_t(d1);
    marble_cpu_thermal_diag[2] = uint32_t(d2);
    marble_cpu_thermal_diag[3] = uint32_t(gpu);
    marble_cpu_thermal_diag[4] = uint32_t(ddr);
    ++marble_cpu_thermal_diag[15];
}

static volatile uint32_t gThermalShutdownInProgress = 0;

static void emergencyThermalShutdown(const marble_thermal_safety_state &st, const int32_t temps[5])
{
    if (__atomic_exchange_n(&gThermalShutdownInProgress, 1u, __ATOMIC_ACQ_REL)) return;
    static const char *const kZones[5] = {"d0", "d1", "d2", "gpu", "ddr"};
    const char *zone = (st.hottest_zone < 5u) ? kZones[st.hottest_zone] : "unknown";

    // Immediately shed CPU/L3 load to minimum safe operating points before halting.
    if (&marble_edge_prime_cpu)
        __atomic_store_n(&marble_edge_prime_cpu, -1, __ATOMIC_RELEASE);
    for (unsigned d = 0; d < 3u; ++d) {
        if (configuredDomains & (1u << d)) {
            curLevelIdx[d] = 0u;
            voteDomainState(d, minimumState[d]);
        }
    }
    if (l3Available) {
        l3CurIdx = 0u;
        setL3State(l3Minimum, true);
    }

    const unsigned emergMask = (unsigned(st.emerg_latch[0]) << 0) |
                               (unsigned(st.emerg_latch[1]) << 1) |
                               (unsigned(st.emerg_latch[2]) << 2);
    IOLog("MarbleCPU: EMERGENCY THERMAL SHUTDOWN zone=%s peak_mC=%d streak=%u emerg=%x temps=%d/%d/%d/%d/%d\n",
          zone, st.peak_mc, st.crit_streak, emergMask,
          temps[0], temps[1], temps[2], temps[3], temps[4]);

    if (PE_halt_restart) {
        PE_halt_restart(kPEHaltCPU);
    }
    // Fallback to PSCI 1.0 SYSTEM_OFF (arm,psci-1.0, smc) if PE_halt_restart returns or is unset.
    register uint64_t x0 __asm__("x0") = 0x84000008ULL;
    register uint64_t x1 __asm__("x1") = 0;
    register uint64_t x2 __asm__("x2") = 0;
    register uint64_t x3 __asm__("x3") = 0;
    __asm__ volatile("smc #0" : "+r"(x0) : "r"(x1), "r"(x2), "r"(x3) : "memory");
    for (;;) {
        __asm__ volatile("wfe");
    }
}

static uint16_t bufLe16(const uint8_t *p) { return uint16_t(uint32_t(p[0]) | (uint32_t(p[1]) << 8)); }
static uint32_t bufLe32(const uint8_t *p) { return uint32_t(bufLe16(p)) | (uint32_t(bufLe16(p + 2)) << 16); }

static bool findCmdDbBcm(const uint8_t *db, size_t bytes, const char *name,
                         uint16_t buswidth, bool fixed, MarbleBcmInfo &out)
{
    out = {};
    if (!db || bytes < 144 || bufLe32(db + 4) != QCOM_CMD_DB_MAGIC) return false;
    uint8_t id[8] = {};
    for (unsigned i = 0; i < 8 && name[i]; ++i) id[i] = uint8_t(name[i]);
    for (unsigned s = 0; s < 8; ++s) {
        const size_t slave = 8u + 16u * s;
        if (!bufLe16(db + slave)) break;
        const size_t heads = 144u + bufLe16(db + slave + 2);
        const size_t data = 144u + bufLe16(db + slave + 4);
        const size_t count = bufLe16(db + slave + 6);
        if (heads > bytes || count * 24u > bytes - heads) return false;
        for (size_t e = 0; e < count; ++e) {
            const size_t entry = heads + 24u * e;
            if (memcmp(db + entry, id, 8) != 0) continue;
            const uint32_t addr = bufLe32(db + entry + 16);
            const size_t auxLen = bufLe16(db + entry + 20);
            const size_t auxAt = data + bufLe16(db + entry + 22);
            if (!addr || auxLen < 8 || auxAt > bytes || auxLen > bytes - auxAt) return false;
            out.address = addr;
            out.unit = bufLe32(db + auxAt);
            out.width = bufLe16(db + auxAt + 4);
            out.vcd = db[auxAt + 6];
            out.buswidth = buswidth;
            out.fixed = fixed;
            out.found = fixed || (out.unit != 0 && out.width != 0 && out.buswidth != 0);
            return out.found;
        }
    }
    return false;
}

static bool initMemBcm()
{
    if (!memBcmEnabled || gMemBcm.ready) return gMemBcm.ready;
    auto *dbMem = IODeviceMemory::withRange(kCmdDbBase, kCmdDbSize);
    auto *dbMap = dbMem ? dbMem->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;
    OSSafeReleaseNULL(dbMem);
    if (!dbMap) {
        IOLog("MarbleCPU: cmd-db mapping failed\n");
        return false;
    }
    uint8_t *copy = static_cast<uint8_t *>(IOMallocData(kCmdDbSize));
    if (!copy) {
        dbMap->release();
        return false;
    }
    auto *dbWords = reinterpret_cast<volatile uint32_t *>(dbMap->getVirtualAddress());
    for (size_t i = 0; i < kCmdDbSize; i += 4) {
        const uint32_t w = dbWords[i / 4];
        memcpy(copy + i, &w, 4);
    }
    dbMap->release();
    const bool okSh0 = findCmdDbBcm(copy, kCmdDbSize, "SH0", 16, false, gMemBcm.bcm[0]);
    const bool okMc0 = findCmdDbBcm(copy, kCmdDbSize, "MC0", 4, false, gMemBcm.bcm[1]);
    const bool okAcv = findCmdDbBcm(copy, kCmdDbSize, "ACV", 0, true, gMemBcm.bcm[2]);
    auto &ip=gMemBcm.bcm[7];
    if (!findCmdDbBcm(copy,kCmdDbSize,"IP0",0,true,ip) || !ip.unit) ip.found=false;
    const char *extra[] = {"SN3","SN0","SH1","CN0"};
    for (unsigned i=0;i<4;++i)
        if (!findCmdDbBcm(copy,kCmdDbSize,extra[i],16,i>=2,gMemBcm.bcm[3+i]))
            IOLog("MarbleWAN missing BCM %s\n",extra[i]);
    IOFreeData(copy, kCmdDbSize);
    IOLog("MarbleCPU: memBcm SH0=%u(%x u=%u w=%u v=%u) MC0=%u(%x u=%u w=%u v=%u) ACV=%u(%x v=%u)\n",
        okSh0, gMemBcm.bcm[0].address, gMemBcm.bcm[0].unit, gMemBcm.bcm[0].width, gMemBcm.bcm[0].vcd,
        okMc0, gMemBcm.bcm[1].address, gMemBcm.bcm[1].unit, gMemBcm.bcm[1].width, gMemBcm.bcm[1].vcd,
        okAcv, gMemBcm.bcm[2].address, gMemBcm.bcm[2].vcd);
    if (!okSh0 && !okMc0) return false;
    auto *rscMem = IODeviceMemory::withRange(kAppsRscBase, kAppsRscSize);
    gMemBcm.rscMap = rscMem ? rscMem->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;
    OSSafeReleaseNULL(rscMem);
    if (!gMemBcm.rscMap) {
        IOLog("MarbleCPU: apps_rsc mapping failed\n");
        return false;
    }
    gMemBcm.rsc = reinterpret_cast<volatile uint32_t *>(gMemBcm.rscMap->getVirtualAddress());
    gMemBcm.layout = qcom_rsc_layout(gMemBcm.rsc[0]);
    for (unsigned i = 0; i < 3; ++i) marble_cpu_mem_diag[10 + i] = gMemBcm.bcm[i].address;
    marble_cpu_mem_diag[0] = 1;
    gMemBcm.ready = true;
    return true;
}

static bool sendMemBcmGroup(unsigned tier, unsigned ipa, unsigned first, unsigned end)
{
    static const uint64_t sh[] = {0, MARBLE_SH0_MID_KBPS, MARBLE_SH0_MAX_KBPS};
    static const uint64_t mc[] = {0, MARBLE_DDR_MID_KBPS, MARBLE_DDR_MAX_KBPS};
    uint32_t addrs[4] = {}, vals[4] = {};
    uint8_t vcds[4] = {};
    unsigned count = 0;
    for (unsigned i=first;i<end;++i) {
        const auto &bus=gMemBcm.bcm[i];
        if (!bus.found) continue;
        const uint32_t cpu=i==2 ? (tier>=2 ? 8u : 0u) :
            i<2 ? marble_mem_bcm_compute_vote(i ? mc[tier] : sh[tier],bus.unit) : 0;
        unsigned j=count++;
        while (j && vcds[j-1]>bus.vcd) {
            addrs[j]=addrs[j-1]; vals[j]=vals[j-1]; vcds[j]=vcds[j-1]; --j;
        }
        addrs[j]=bus.address;
        vcds[j]=bus.vcd;
        vals[j]=marbleIpaVote(i,ipa,bus.width,bus.unit,cpu);
        if (i<3) marble_cpu_mem_diag[6+i]=vals[j]&0x3fff;
    }
    if (!count) return first!=0; // Missing peripheral resources must not block CPU votes.
    for (unsigned j=0;j<count;++j)
        if (j+1==count || vcds[j]!=vcds[j+1]) vals[j]|=1u<<30;
    QcomRpmhWrite writes[24];
    const unsigned n = qcom_rpmh_active_request(&gMemBcm.layout, kAppsRscTcs2, addrs, vals, count, writes, 24);
    if (!n) return false;
    if (!qcom_rpmh_tcs2_trylock()) {
        ++marble_cpu_mem_diag[5];
        return false;
    }
    const uint32_t tcsBase = kAppsRscTcsOff + gMemBcm.layout.tcs_stride * kAppsRscTcs2;
    if (!(gMemBcm.rsc[(tcsBase + gMemBcm.layout.status) / 4] & 1u)) {
        qcom_rpmh_tcs2_unlock();
        ++marble_cpu_mem_diag[5];
        return false;
    }
    for (unsigned i = 0; i < n; ++i) {
        gMemBcm.rsc[(kAppsRscTcsOff + writes[i].offset) / 4] = writes[i].value;
        __asm__ volatile("dsb sy" ::: "memory");
    }
    const uint32_t complete = (1u << 8) | (1u << 16);
    const uint32_t cmdStatusOff = gMemBcm.layout.cmd_data + 4u;
    auto isDone = [&]() -> bool {
        if (!(gMemBcm.rsc[(tcsBase + gMemBcm.layout.status) / 4] & 1u)) return false;
        for (unsigned c = 0; c < count; ++c) {
            const uint32_t off = tcsBase + gMemBcm.layout.cmd_stride * c + cmdStatusOff;
            if ((gMemBcm.rsc[off / 4] & complete) != complete) return false;
        }
        return true;
    };
    bool done = isDone();
    for (unsigned spin = 0; !done && spin < 50; ++spin) {
        IODelay(10);
        done = isDone();
    }
    for (unsigned tries = 0; !done && tries < 20; ++tries) {
        IOSleep(1);
        done = isDone();
    }
    QcomRpmhWrite finish[8];
    const unsigned m = qcom_rpmh_finish(&gMemBcm.layout, kAppsRscTcs2, finish, 8);
    for (unsigned i = 0; i < m; ++i) {
        gMemBcm.rsc[(kAppsRscTcsOff + finish[i].offset) / 4] = finish[i].value;
        __asm__ volatile("dsb sy" ::: "memory");
    }
    qcom_rpmh_tcs2_unlock();
    return done;
}

static bool sendMemBcmTier(unsigned tier)
{
    if (!gMemBcm.ready || !gMemBcm.rsc || tier>2) return false;
    const unsigned ipa=__atomic_load_n(&ipaRequested,__ATOMIC_ACQUIRE);
    const bool change=ipa!=gMemBcm.ipaTier;
    // TCS2 accepts four commands per request. Only the governor writes these votes.
    const bool fabricOk=!change || sendMemBcmGroup(tier,ipa,3,7);
    const bool done=sendMemBcmGroup(tier,ipa,0,3);
    const bool clockOk=!change || !gMemBcm.bcm[7].found ||
        (done && fabricOk && sendMemBcmGroup(tier,ipa,7,8));
    if (done && change && fabricOk && clockOk) {
        gMemBcm.ipaTier=ipa;
        static unsigned reports;
        if (reports++<24) IOLog("MarbleWAN ICC tier=%u cpu=%u IP0 unit=%u vote=%u\n",ipa,tier,
            gMemBcm.bcm[7].unit,marbleIpaClock(ipa,gMemBcm.bcm[7].unit));
    }
    if (done) {
        gMemBcm.tier = tier;
        __atomic_store_n(&marble_cpu_mem_diag[1], tier, __ATOMIC_RELAXED);
        marble_cpu_dvfs_diag[13] = tier;
        ++marble_cpu_mem_diag[3];
        marble_cpu_dvfs_diag[14] = marble_cpu_mem_diag[3];
        return true;
    }
    ++marble_cpu_mem_diag[4];
    marble_cpu_dvfs_diag[15] = marble_cpu_mem_diag[4];
    return false;
}

// Compare XNU idle accounting with the independent physical idle hooks.
// The 8 slots below are indexed by physical affinity, even in resident mode.
static uint32_t coreBusyPm[8];
static void governorThread(void *, wait_result_t)
{
    const ml_topology_info_t *topology = ml_get_topology_info();
    const unsigned numCpus = topology->num_cpus <= 8 ? topology->num_cpus : 8;
    unsigned cpuDomain[8] = {};
    uint64_t lastIdle[8] = {};
    for (unsigned cpu = 0; cpu < numCpus; ++cpu) {
        const unsigned physical = (topology->cpus[cpu].phys_id >> 8) & 0xffu;
        cpuDomain[cpu] = MarbleCpuIdlePolicy::domain(physical);
        lastIdle[cpu] = sheng_cpu_idle_mach(int(cpu));
    }
    uint64_t lastTick = mach_absolute_time();
    uint64_t bootNs = 0;
    absolutetime_to_nanoseconds(lastTick, &bootNs);
    uint64_t downNs[3] = {}, l3DownNs = 0, memDownNs = 0, tsensAccumNs = 250000000ull;
    unsigned primeUpStreak = 0, primeDownStreak = 0, l3UpStreak = 0;
    bool primeActive = false;
    bool primeThermPark = false;
    uint64_t hotLogAccumNs = 0;
    unsigned hotLogCount = 0;
    marble_quiet_state brightSt = {}, l3QuietSt = {};
    marble_mem_state memSt = {};
    marble_thermal_safety_state thermSt = {};
    bool memInitAttempted = false;
    bool epssPostBootSnapshotLogged = false;
    bool tsensInitAttempted = false;
    bool active = true;
    bool lastDisplayOn = true;

    for (;;) {
        const bool anyEmergSleep = marble_thermal_any_emerg(&thermSt) != 0;
        const int32_t sleepTemps[5] = {
            __atomic_load_n(&marble_thermal_now[0], __ATOMIC_RELAXED),
            __atomic_load_n(&marble_thermal_now[1], __ATOMIC_RELAXED),
            __atomic_load_n(&marble_thermal_now[2], __ATOMIC_RELAXED),
            __atomic_load_n(&marble_thermal_now[3], __ATOMIC_RELAXED),
            __atomic_load_n(&marble_thermal_now[4], __ATOMIC_RELAXED),
        };
        const bool anyHotSleep = marble_thermal_any_hot(sleepTemps, memSt.mem_thermal_active) != 0;
        unsigned sleepMs = !lastDisplayOn ? (gMemBcm.tier ? 128u : 500u) : (active ? 12u : 40u);
        if (anyEmergSleep && sleepMs > 50u) sleepMs = 50u;
        else if (anyHotSleep && sleepMs > 100u) sleepMs = 100u;
        govSleepMs(sleepMs);
        const uint64_t now = mach_absolute_time();
        const uint64_t dt = now - lastTick;
        lastTick = now;
        if (!dt) continue;
        uint64_t ns = 0;
        absolutetime_to_nanoseconds(dt, &ns);

        unsigned domainBusiestPm[3] = {};
        for (unsigned cpu = 0; cpu < numCpus; ++cpu) {
            const uint64_t idle = sheng_cpu_idle_mach(int(cpu));
            const uint64_t prev = lastIdle[cpu];
            lastIdle[cpu] = idle;
            if (!prev && idle) continue;
            const uint64_t di = idle >= prev ? (idle - prev) : 0;
            const unsigned bpm = di >= dt ? 0u : unsigned((dt - di) * 1000ull / dt);
            const unsigned physical = (topology->cpus[cpu].phys_id >> 8) & 0xffu;
            if (physical < 8) __atomic_store_n(&coreBusyPm[physical], bpm, __ATOMIC_RELAXED);
            const unsigned dom = cpuDomain[cpu];
            if (bpm > domainBusiestPm[dom]) domainBusiestPm[dom] = bpm;
        }
        ++marble_cpu_mem_diag[9];

        // Sample TSENS v2 dynamically: 250 ms (display on), 1000 ms (display off),
        // tightening to 100 ms when hot and 50 ms during emergency.
        tsensAccumNs += ns;
        const int32_t preTemps[5] = {
            __atomic_load_n(&marble_thermal_now[0], __ATOMIC_RELAXED),
            __atomic_load_n(&marble_thermal_now[1], __ATOMIC_RELAXED),
            __atomic_load_n(&marble_thermal_now[2], __ATOMIC_RELAXED),
            __atomic_load_n(&marble_thermal_now[3], __ATOMIC_RELAXED),
            __atomic_load_n(&marble_thermal_now[4], __ATOMIC_RELAXED),
        };
        const uint64_t tsensPeriodNs = marble_thermal_poll_period_ns(
            lastDisplayOn ? 1 : 0,
            marble_thermal_any_hot(preTemps, memSt.mem_thermal_active),
            marble_thermal_any_emerg(&thermSt));
        if (!tsensInitAttempted) {
            tsensInitAttempted = true;
            (void)initTsens();
        }
        if (tsensAccumNs >= tsensPeriodNs) {
            tsensAccumNs = 0;
            if (gTsens.ready) {
                sampleTsens();
                marble_thermal_mem_update(&memSt.mem_thermal_active,
                    __atomic_load_n(&marble_thermal_now[4], __ATOMIC_RELAXED));
                marble_cpu_thermal_diag[5] = uint32_t(memSt.mem_thermal_active);
            }
            const int32_t curTemps[5] = {
                __atomic_load_n(&marble_thermal_now[0], __ATOMIC_RELAXED),
                __atomic_load_n(&marble_thermal_now[1], __ATOMIC_RELAXED),
                __atomic_load_n(&marble_thermal_now[2], __ATOMIC_RELAXED),
                __atomic_load_n(&marble_thermal_now[3], __ATOMIC_RELAXED),
                __atomic_load_n(&marble_thermal_now[4], __ATOMIC_RELAXED),
            };
            const int mustShutdown = marble_thermal_safety_step(
                &thermSt, gTsens.ready ? 1 : 0, curTemps);
            marble_cpu_thermal_safety_diag[0] = (uint32_t(thermSt.emerg_latch[0]) << 0) |
                                                (uint32_t(thermSt.emerg_latch[1]) << 1) |
                                                (uint32_t(thermSt.emerg_latch[2]) << 2);
            marble_cpu_thermal_safety_diag[1] = thermSt.crit_streak;
            marble_cpu_thermal_safety_diag[2] = thermSt.shutdown_triggered;
            marble_cpu_thermal_safety_diag[3] = thermSt.stale_streak;
            marble_cpu_thermal_safety_diag[4] = thermSt.sensor_fault;
            marble_cpu_thermal_safety_diag[5] = thermSt.hottest_zone;
            marble_cpu_thermal_safety_diag[6] = uint32_t(thermSt.peak_mc);
            marble_cpu_thermal_safety_diag[7] = gTsens.ready ? 1u : 0u;
            marble_cpu_thermal_diag[16] = thermSt.zone_valid_mask;
            marble_cpu_thermal_diag[17] = thermSt.zone_fault_mask;
            for (unsigned z = 0; z < 5u; ++z)
                marble_cpu_thermal_diag[18 + z] = thermSt.zone_missing[z];
            if (mustShutdown) {
                emergencyThermalShutdown(thermSt, curTemps);
            }
        }

        const int32_t d0Mc = __atomic_load_n(&marble_thermal_now[0], __ATOMIC_RELAXED);
        const int32_t d1Mc = __atomic_load_n(&marble_thermal_now[1], __ATOMIC_RELAXED);
        const int32_t d2Mc = __atomic_load_n(&marble_thermal_now[2], __ATOMIC_RELAXED);
        const int32_t gpuMc = __atomic_load_n(&marble_thermal_now[3], __ATOMIC_RELAXED);
        const int32_t domMc[3] = {d0Mc, d1Mc, d2Mc};
        int32_t pHotMc = MARBLE_THERM_NONE;
        if (d1Mc != MARBLE_THERM_NONE) pHotMc = d1Mc;
        if (d2Mc != MARBLE_THERM_NONE && (pHotMc == MARBLE_THERM_NONE || d2Mc > pHotMc)) pHotMc = d2Mc;

        // Frequency-invariant WALT-style utilization (busy_pm * cur_khz / max_khz)
        // so light work running at minimum OPP never tricks prime, L3, or DDR to ramp up.
        unsigned utilPm[3] = {};
        for (unsigned d = 0; d < 3; ++d) {
            const DomainLevels &l = domLevels[d];
            if (!l.count || !l.khz[l.count - 1u]) continue;
            const uint32_t curK = l.khz[curLevelIdx[d] < l.count ? curLevelIdx[d] : 0u];
            utilPm[d] = unsigned(uint64_t(domainBusiestPm[d]) * curK / l.khz[l.count - 1u]);
        }
        const unsigned pBusiestUtilPm = utilPm[1] > utilPm[2] ? utilPm[1] : utilPm[2];
        const unsigned pSumUtilPm = utilPm[1] + utilPm[2];
        const bool heavyBurst = (utilPm[1] >= 450u) ||
                                (primeActive && utilPm[2] >= 500u) ||
                                (pSumUtilPm >= 800u);
        const unsigned gpuBusyPm = __atomic_load_n(&marble_gpu_busy_pm, __ATOMIC_RELAXED);
        const bool activeGpuLoad = (gpuBusyPm >= 150u) || (heavyBurst && gpuBusyPm >= 80u);
        // FEAS GPU-bound safeguard: when GPU is heavily busy and A710 has headroom,
        // keep Prime X2 parked so CPU stops stealing thermal/power budget from the GPU.
        const bool gpuBound = (gpuBusyPm >= 550u) && (utilPm[1] < 500u);
        const int32_t batC100 = marble_effective_bat_c100(
            native_battery_stats[4], native_battery_stats[5]);
        const bool lpmOn = (&marble_low_power_mode &&
                            __atomic_load_n(&marble_low_power_mode, __ATOMIC_RELAXED) != 0u);
        const bool touchOn = touchBoostActive() && !lpmOn;

        bool onNow = true;
        bool needActive = false;
        const bool interrupts = ml_set_interrupts_enabled(false);
        while (__atomic_exchange_n(&voteLock, 1u, __ATOMIC_ACQUIRE))
            __asm__ volatile("yield");
        onNow = displayOn;

        if (!onNow) {
            primeActive = false;
            primeUpStreak = 0;
            primeDownStreak = 0;
            l3UpStreak = 0;
            memSt.hi_streak = 0;
            __atomic_store_n(&gTouchBoostUntilAbs, 0ull, __ATOMIC_RELEASE);
        }
        const unsigned quietMaxPm = (utilPm[0] >= 800u && pBusiestUtilPm >= 150u)
            ? utilPm[0] : pBusiestUtilPm;
        const int brightQuiet = (brightSaveEnabled && onNow && !touchOn)
            ? marble_bright_quiet_step(&brightSt, ns, 1, heavyBurst ? 1 : 0,
                                       gpuBusyPm, quietMaxPm, pSumUtilPm)
            : 0;
        if (&sheng_sched_low_power) {
            __atomic_store_n(&sheng_sched_low_power,
                (!onNow || lpmOn || (brightQuiet && !touchOn)) ? 1u : 0u, __ATOMIC_RELEASE);
        }
        // Keep Prime X2 parked off desktop/background scheduling using frequency-invariant
        // A710 utilization so X2 only wakes on sustained real A710 saturation or GPU load.
        if (&marble_edge_prime_cpu && gPrimeCpuId < 0) {
            const int curPrime = __atomic_load_n(&marble_edge_prime_cpu, __ATOMIC_RELAXED);
            if (curPrime >= 0) gPrimeCpuId = curPrime;
        }
        if (&marble_edge_prime_cpu && gPrimeCpuId >= 0) {
            const bool primeEmerg = (thermSt.emerg_latch[2] != 0u) || (thermSt.sensor_fault != 0u);
            // d1 (A710) and d2 (X2) share the tsens0 die bank; park Prime when either
            // big/prime cluster hits 85 C so X2 stops pouring heat into an already-hot d1.
            if (marble_thermal_valid_mc(pHotMc)) {
                if (pHotMc >= 85000) primeThermPark = true;
                else if (pHotMc < 80000) primeThermPark = false;
            }
            const bool primeHot = (marble_thermal_valid_mc(pHotMc) && pHotMc >= 75000) ||
                                  (batC100 >= 4300);
            const bool allowPrime = onNow && !lpmOn && !gpuBound && !primeEmerg && !primeThermPark &&
                                    (!primeHot || utilPm[1] >= 750u);
            if (!allowPrime) {
                primeActive = false;
                primeUpStreak = 0;
                primeDownStreak = 0;
            } else if (!primeActive) {
                primeDownStreak = 0;
                const bool primeNeed = touchOn
                    ? (domainBusiestPm[1] >= 400u || utilPm[1] >= 300u)
                    : (utilPm[1] >= 350u || (activeGpuLoad && utilPm[1] >= 280u));
                const unsigned upTicks = touchOn ? 1u : 2u;
                if (primeNeed) {
                    if (++primeUpStreak >= upTicks) {
                        primeActive = true;
                        primeUpStreak = 0;
                    }
                } else {
                    primeUpStreak = 0;
                }
            } else {
                primeUpStreak = 0;
                const bool primeDrop = touchOn
                    ? (domainBusiestPm[1] < 280u && utilPm[1] < 220u && !activeGpuLoad)
                    : (utilPm[1] < 250u && !activeGpuLoad);
                if (primeDrop) {
                    const unsigned downTicks = touchOn ? 16u : 6u;
                    if (++primeDownStreak >= downTicks) {
                        primeActive = false;
                        primeDownStreak = 0;
                    }
                } else {
                    primeDownStreak = 0;
                }
            }
            __atomic_store_n(&marble_edge_prime_cpu,
                primeActive ? gPrimeCpuId : -1, __ATOMIC_RELEASE);
        }
        const uint32_t effEFloor = marble_effective_e_floor_khz(
            baseEFloorKHz, onNow ? 1 : 0, brightQuiet);
        marble_cpu_thermal_diag[12] = effEFloor;
        marble_cpu_thermal_diag[13] = uint32_t(brightQuiet);

        for (unsigned d = 0; d < 3; ++d) {
            curBusyPct[d] = domainBusiestPm[d] / 10u;
            const MarbleEpssSample s = (frequencyRegisters && (configuredDomains & (1u << d)))
                ? marble_epss_read_sample(frequencyRegisters, d)
                : MarbleEpssSample{};
            const unsigned skhz = s.hw_khz;
            if (frequencyRegisters && (configuredDomains & (1u << d))) {
                const uint32_t prevEn = __atomic_load_n(&domainEnabled[d], __ATOMIC_RELAXED);
                const uint32_t prevHw = __atomic_load_n(&domainHwState[d], __ATOMIC_RELAXED);
                const MarbleEpssTransition tr = marble_epss_transition(prevEn, prevHw, s);
                __atomic_store_n(&domainEnabled[d], s.en, __ATOMIC_RELAXED);
                __atomic_store_n(&domainHwState[d], s.hw_ratio, __ATOMIC_RELAXED);
                if (s.hw_ratio != 0u)
                    __atomic_fetch_or(&domainHwSettled, 1u << d, __ATOMIC_RELAXED);
                static unsigned domTransitionLogs[3];
                if (tr.changed && domTransitionLogs[d] < 8u) {
                    ++domTransitionLogs[d];
                    const uint32_t dcvsNow = marble_epss_domain_regs(frequencyRegisters, d)[kEpssDcvsCtrlOff / 4u];
                    IOLog("MarbleCPU: domain=%u transition en=%u->%u dcvs=%x hw=%u->%u voteRb=%u rb=%u smp=%u/%u\n",
                          d, prevEn & 1u, s.en, dcvsNow,
                          prevHw * kEpssFreqStepKHz, s.hw_khz, s.vote_rb, s.hw_ratio,
                          armcpu_smp_running, armcpu_smp_requested);
                }
            }
            marble_cpu_dvfs_diag[d] = skhz;
            marble_cpu_dvfs_diag[6 + d] = curBusyPct[d];
            if (curBusyPct[d] >= 85u && skhz > 0u) {
                const uint32_t prevMin = marble_cpu_dvfs_diag[9 + d];
                if (!prevMin || skhz < prevMin) marble_cpu_dvfs_diag[9 + d] = skhz;
            }
            const DomainLevels &l = domLevels[d];
            if (!l.count || !(configuredDomains & (1u << d))) continue;
            const uint32_t nonTurboMax = l.khz[l.count - 1u];
            const int domEmerg = thermSt.emerg_latch[d] != 0u;
            const int domFault = thermSt.sensor_fault != 0u;
            const uint32_t effEFloorDom = (domEmerg || domFault) ? 0u : effEFloor;
            uint32_t capKHz = marble_thermal_domain_cap_khz_ex(
                d, nonTurboMax, effEFloorDom, domMc[d], pHotMc,
                memSt.mem_thermal_active, onNow ? 1 : 0, domEmerg, domFault);
            // Apply SM7475 skin-proxy thermal ceiling (Little cluster excluded).
            const uint32_t skinCap = marble_skin_domain_cap_khz(d, batC100, nonTurboMax);
            if (skinCap < capKHz) capKHz = skinCap;
            // Cut Prime X2 top high-voltage OPPs first unless sustained heavy load or touch scroll demands them.
            if (d == 2u && !((heavyBurst && domainBusiestPm[2] >= 650u) || (touchOn && (domainBusiestPm[2] >= 550u || utilPm[2] >= 400u))) && !lpmOn) {
                if (MARBLE_PRIME_SOFT_CAP_KHZ < capKHz) capKHz = MARBLE_PRIME_SOFT_CAP_KHZ;
            }
            if (lpmOn) {
                const uint32_t lpmCap = marble_lpm_domain_cap_khz(d, nonTurboMax);
                if (lpmCap < capKHz) capKHz = lpmCap;
            }
            marble_cpu_thermal_diag[6 + d] = capKHz;
            if (onNow && curBusyPct[d] >= 75u && skhz > 0u) {
                const uint32_t curVoteKHz = l.khz[curLevelIdx[d]];
                if (curVoteKHz > 0u && uint64_t(skhz) * 100ull < uint64_t(curVoteKHz) * 92ull)
                    ++marble_cpu_thermal_diag[9 + d];
            }
            if (!dvfsEnabled && onNow) {
                const unsigned maxIdx = marble_effective_max_index(l.khz, l.count, d, capKHz, effEFloorDom);
                if (curLevelIdx[d] != maxIdx) {
                    curLevelIdx[d] = maxIdx;
                    voteForDomain(d);
                }
                needActive = true;
                continue;
            }
            const unsigned effMax = marble_effective_max_index(l.khz, l.count, d, capKHz, effEFloorDom);
            unsigned want = marble_cluster_target_index_ex(
                l.khz, l.count, d, curLevelIdx[d], domainBusiestPm[d], effMax, (onNow && touchOn) ? 1 : 0);
            if (onNow && touchOn && !lpmOn) {
                const uint32_t tFloor = touchFloorKHz(d);
                while (want < effMax && l.khz[want] < tFloor) ++want;
            }
            if (d == 0u && effEFloorDom > 0u && nonTurboMax >= 1500000u) {
                while (want < effMax && l.khz[want] < effEFloorDom) ++want;
            }
            if (want > effMax) want = effMax;
            const bool urgentDrop = !onNow || curLevelIdx[d] > effMax;
            if (want > curLevelIdx[d]) {
                curLevelIdx[d] = want;
                downNs[d] = 0ull;
                voteForDomain(d);
            } else if (want < curLevelIdx[d]) {
                downNs[d] += ns;
                const uint64_t hold = touchOn ? 192000000ull
                    : ((heavyBurst && d == 2u) ? MARBLE_DOWN_HOLD_D2_NS : MARBLE_DOWN_HOLD_NS);
                if (urgentDrop || downNs[d] >= hold) {
                    curLevelIdx[d] = want;
                    downNs[d] = 0ull;
                    voteForDomain(d);
                }
            } else {
                downNs[d] = 0ull;
            }
            if (curLevelIdx[d] > 0u) needActive = true;
        }

        if (l3Available && l3Levels.count > 0u) {
            const int l3Quiet = marble_l3_idle_step(
                &l3QuietSt, ns, onNow ? 1 : 0, heavyBurst ? 1 : 0,
                activeGpuLoad ? 1 : 0, gpuBusyPm, pBusiestUtilPm, pSumUtilPm);
            marble_cpu_thermal_diag[14] = uint32_t(l3Quiet);
            const uint8_t l3Mode = (!onNow || lpmOn) ? uint8_t(MARBLE_L3_MIN) : uint8_t(MARBLE_L3_ADAPTIVE);
            unsigned wantL3 = marble_l3_target_index(
                l3Levels.count, l3Mode, pBusiestUtilPm, heavyBurst ? 1 : 0, gpuBusyPm, l3Quiet);
            if (onNow && touchOn && !lpmOn && l3Levels.count > 1u) {
                const unsigned touchL3 = ((l3Levels.count - 1u) * 2u) / 3u;
                if (wantL3 < touchL3) wantL3 = touchL3;
            }
            if (l3Mode == MARBLE_L3_ADAPTIVE && wantL3 == 0u && utilPm[0] >= 750u) {
                wantL3 = (l3Levels.count - 1u) / 3u;
            }
            if (wantL3 > l3CurIdx) {
                l3DownNs = 0ull;
                if (heavyBurst || activeGpuLoad || ++l3UpStreak >= 2u) {
                    l3UpStreak = 0u;
                    l3CurIdx = wantL3;
                    setL3State(l3Levels.index[l3CurIdx], l3CurIdx == 0u);
                }
            } else if (wantL3 < l3CurIdx) {
                l3UpStreak = 0u;
                l3DownNs += ns;
                if (!onNow || l3DownNs >= MARBLE_DOWN_HOLD_NS) {
                    l3CurIdx = wantL3;
                    l3DownNs = 0ull;
                    setL3State(l3Levels.index[l3CurIdx], l3CurIdx == 0u);
                }
            } else {
                l3UpStreak = 0u;
                l3DownNs = 0ull;
            }
        }
        marble_cpu_dvfs_diag[12] = l3CurrentState;
        __atomic_store_n(&voteLock, 0u, __ATOMIC_RELEASE);
        ml_set_interrupts_enabled(interrupts);

        if (hotLogCount < 16u &&
            marble_thermal_any_hot(preTemps, memSt.mem_thermal_active) != 0) {
            hotLogAccumNs += ns;
            if (hotLogAccumNs >= 5000000000ull) {
                hotLogAccumNs = 0;
                ++hotLogCount;
                IOLog("MarbleCPU: hot d0=%d d1=%d d2=%d gpu=%d ddr=%d cap=%u/%u/%u bat=%d park=%u prime=%d peak=%d fault=%u stale=%u zones=%02x/%02x\n",
                      d0Mc, d1Mc, d2Mc, gpuMc,
                      __atomic_load_n(&marble_thermal_now[4], __ATOMIC_RELAXED),
                      marble_cpu_thermal_diag[6] / 1000u,
                      marble_cpu_thermal_diag[7] / 1000u,
                      marble_cpu_thermal_diag[8] / 1000u,
                      batC100, primeThermPark ? 1u : 0u, primeActive ? 1 : 0,
                      thermSt.peak_mc, thermSt.sensor_fault, thermSt.stale_streak,
                      thermSt.zone_valid_mask, thermSt.zone_fault_mask);
            }
        } else {
            hotLogAccumNs = 0;
        }
        if (!epssPostBootSnapshotLogged && frequencyRegisters) {
            uint64_t nowNs = 0;
            absolutetime_to_nanoseconds(now, &nowNs);
            if (nowNs >= bootNs + 3000000000ull) {
                epssPostBootSnapshotLogged = true;
                const MarbleEpssSample s0 = marble_epss_read_sample(frequencyRegisters, 0);
                const MarbleEpssSample s1 = marble_epss_read_sample(frequencyRegisters, 1);
                const MarbleEpssSample s2 = marble_epss_read_sample(frequencyRegisters, 2);
                IOLog("MarbleCPU: postboot en=%u/%u/%u dcvs=%x/%x/%x hw=%u/%u/%u voteRb=%u/%u/%u rb=%u/%u/%u smp=%u/%u psci=%d/%d/%d/%d/%d/%d/%d/%d\n",
                      s0.en, s1.en, s2.en,
                      marble_epss_domain_regs(frequencyRegisters, 0)[kEpssDcvsCtrlOff / 4u],
                      marble_epss_domain_regs(frequencyRegisters, 1)[kEpssDcvsCtrlOff / 4u],
                      marble_epss_domain_regs(frequencyRegisters, 2)[kEpssDcvsCtrlOff / 4u],
                      s0.hw_khz, s1.hw_khz, s2.hw_khz,
                      s0.vote_rb, s1.vote_rb, s2.vote_rb,
                      s0.hw_ratio, s1.hw_ratio, s2.hw_ratio,
                      armcpu_smp_running, armcpu_smp_requested,
                      armcpu_smp_psci_rc[0], armcpu_smp_psci_rc[1],
                      armcpu_smp_psci_rc[2], armcpu_smp_psci_rc[3],
                      armcpu_smp_psci_rc[4], armcpu_smp_psci_rc[5],
                      armcpu_smp_psci_rc[6], armcpu_smp_psci_rc[7]);
                // Always publish one thermal line at the postboot snapshot so
                // the boot log carries peak/fault/zone state without a hot trip.
                IOLog("MarbleCPU: thermal d0=%d d1=%d d2=%d gpu=%d ddr=%d peak=%d fault=%u stale=%u zones=%02x/%02x cap=%u/%u/%u\n",
                      int32_t(marble_thermal_now[0]), int32_t(marble_thermal_now[1]),
                      int32_t(marble_thermal_now[2]), int32_t(marble_thermal_now[3]),
                      int32_t(marble_thermal_now[4]), thermSt.peak_mc,
                      thermSt.sensor_fault, thermSt.stale_streak,
                      thermSt.zone_valid_mask, thermSt.zone_fault_mask,
                      marble_cpu_thermal_diag[6] / 1000u,
                      marble_cpu_thermal_diag[7] / 1000u,
                      marble_cpu_thermal_diag[8] / 1000u);
            }
        }

        if (memBcmEnabled) {
            if (!memInitAttempted) {
                uint64_t nowNs = 0;
                absolutetime_to_nanoseconds(now, &nowNs);
                if (nowNs >= bootNs + 3000000000ull) {
                    memInitAttempted = true;
                    (void)initMemBcm();
                }
            }
            if (gMemBcm.ready) {
                uint64_t memDownHoldNs = MARBLE_MEM_HOLD_DESK_NS;
                uint32_t wantTier = marble_mem_bcm_want_tier(
                    &memSt, onNow ? 1 : 0, heavyBurst ? 1 : 0,
                    utilPm[1], utilPm[2], pSumUtilPm, &memDownHoldNs);
                if (onNow && touchOn && !lpmOn) {
                    const uint32_t touchTier = (domainBusiestPm[1] >= 500u || domainBusiestPm[2] >= 400u ||
                                                utilPm[1] >= 350u || utilPm[2] >= 350u || gpuBusyPm >= 80u) ? 2u : 1u;
                    if (wantTier < touchTier) wantTier = touchTier;
                }
                const uint32_t maxTier = marble_mem_bcm_max_tier(
                    &memSt, onNow ? 1 : 0, activeGpuLoad ? 1 : 0, gpuBusyPm,
                    gpuMc != MARBLE_THERM_NONE && (pHotMc == MARBLE_THERM_NONE || gpuMc > pHotMc) ? gpuMc : pHotMc,
                    memSt.mem_thermal_active);
                marble_cpu_mem_diag[2] = wantTier;
                marble_cpu_mem_diag[13] = maxTier;
                marble_cpu_mem_diag[15] = memSt.hi_streak;
                if (wantTier > maxTier) {
                    wantTier = maxTier;
                    ++marble_cpu_mem_diag[14];
                }
                if (__atomic_load_n(&ipaRequested,__ATOMIC_ACQUIRE)!=gMemBcm.ipaTier && wantTier<=gMemBcm.tier) {
                    (void)sendMemBcmTier(gMemBcm.tier);
                } else if (wantTier > gMemBcm.tier) {
                    memDownNs = 0ull;
                    (void)sendMemBcmTier(wantTier);
                } else if (wantTier < gMemBcm.tier) {
                    memDownNs += ns;
                    if (!onNow || gMemBcm.tier > maxTier || memDownNs >= memDownHoldNs) {
                        if (sendMemBcmTier(wantTier)) memDownNs = 0ull;
                    }
                } else {
                    memDownNs = 0ull;
                }
                if (gMemBcm.tier > 0u) needActive = true;
            }
        }
        lastDisplayOn = onNow;
        active = onNow && (needActive || domainBusiestPm[1] >= 300u || domainBusiestPm[2] >= 300u);
    }
}

extern "C" void native_marble_cpu_start(void) {
    if (__atomic_load_n(&votesReady, __ATOMIC_ACQUIRE)) return;
    const ml_topology_info_t *topology = ml_get_topology_info();
    MarbleCpuDomainCpuMask topologyMasks = {};
    for (unsigned cpu = 0; cpu < topology->num_cpus; ++cpu)
        marble_cpu_domain_mask_add(topologyMasks, topology->cpus[cpu].phys_id);
    for (unsigned domain = 0; domain < 3; ++domain) {
        domainCpuMask[domain] = topologyMasks.mask[domain];
        domainCpuCount[domain] = topologyMasks.count[domain];
        domainCpuLanes[domain] = topologyMasks.lanes[domain];
    }
    IOLog("MarbleCPU: EPSS topology masks d0=%x d1=%x d2=%x counts=%u/%u/%u\n",
        domainCpuMask[0], domainCpuMask[1], domainCpuMask[2],
        domainCpuCount[0], domainCpuCount[1], domainCpuCount[2]);
    auto *memory = IODeviceMemory::withRange(0x17d90000, 0x4000);
    auto *mapping = memory ? memory->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;
    OSSafeReleaseNULL(memory);
    auto *votes = IODeviceMemory::withRange(0x17d09000, 0x1000);
    auto *voteMap = votes ? votes->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;
    OSSafeReleaseNULL(votes);
    if (!mapping || !voteMap) {
        IOLog("MarbleCPU: EPSS mapping failed\n");
        OSSafeReleaseNULL(mapping);
        OSSafeReleaseNULL(voteMap);
        return;
    }
    auto *base = reinterpret_cast<volatile uint32_t *>(mapping->getVirtualAddress());
    auto *pdmem = reinterpret_cast<volatile uint32_t *>(voteMap->getVirtualAddress());
    const unsigned lutCoreCount = 4;
    for (unsigned domain = 0; domain < 3; ++domain) {
        auto *registers = marble_epss_domain_regs(base, domain);
        const uint32_t en = registers[kEpssEnableOff / 4];
        const uint32_t dcvs = registers[kEpssDcvsCtrlOff / 4];
        const uint32_t hwPreRaw = registers[kEpssHwStateOff / 4];
        const uint32_t hwPreKHz = marble_epss_hw_khz(hwPreRaw);
        domainDcvsCtrl[domain] = dcvs;
        if (!domainCpuMask[domain]) {
            IOLog("MarbleCPU: domain=%u has no topology CPUs; skipping EPSS setup\n", domain);
            continue;
        }
        DomainLevels &lvl = domLevels[domain];
        lvl.count = 0;
        unsigned previous = registers[kEpssPerfStateOff / 4], selected = 0, best = 0, last = 0;
        unsigned floor = UINT32_MAX, floorState = 0, offFrequency = 0, offState = 0;
        unsigned maxAny = 0, maxAnyIdx = 0, maxAnyCore = 0, rowCount = 0;
        for (unsigned index = 0; index < 40; ++index) {
            uint32_t row = registers[kEpssLutOff / 4 + index];
            unsigned frequency = row >> 30 ? (row & 255) * kEpssFreqStepKHz : 300000;
            unsigned coreCnt = (row >> 16) & 7;
            if (index && frequency == last) break;
            last = frequency;
            domainLutKHz[domain][index] = frequency;
            rowCount = index + 1;
            if (frequency > maxAny) { maxAny = frequency; maxAnyIdx = index; maxAnyCore = coreCnt; }
            if (coreCnt != lutCoreCount) continue;
            // Insert sorted ascending into lvl.
            unsigned at = lvl.count;
            while (at > 0 && lvl.khz[at - 1] > frequency) {
                lvl.khz[at] = lvl.khz[at - 1];
                lvl.index[at] = lvl.index[at - 1];
                --at;
            }
            lvl.khz[at] = frequency;
            lvl.index[at] = uint8_t(index);
            ++lvl.count;
            if (frequency > best) { selected = index; best = frequency; }
            if (frequency < floor) { floor = frequency; floorState = index; }
            if (frequency <= 1209600 && frequency > offFrequency) { offFrequency = frequency; offState = index; }
        }
        domainLutCount[domain] = rowCount;
        if (!best || !lvl.count) {
            IOLog("MarbleCPU: domain=%u has no normal operating point (en=%x rows=%u maxAny=%u@%u/c%u)\n",
                domain, en, rowCount, maxAny, maxAnyIdx, maxAnyCore);
            continue;
        }
        curLevelIdx[domain] = lvl.count - 1;
        const unsigned lowTarget = best * 38 / 100;
        const unsigned midTarget = best * 72 / 100;
        unsigned lowFreq = 0, lowIdx = floorState, midFreq = 0, midIdx = selected;
        for (unsigned index = 0; index < rowCount; ++index) {
            uint32_t row = registers[kEpssLutOff / 4 + index];
            if (((row >> 16) & 7) != lutCoreCount) continue;
            unsigned frequency = domainLutKHz[domain][index];
            if (frequency <= lowTarget && frequency > lowFreq) { lowFreq = frequency; lowIdx = index; }
            if (frequency <= midTarget && frequency > midFreq) { midFreq = frequency; midIdx = index; }
        }
        // marble_live.dts sets qcom,skip-enable-check on qcom,cpufreq-hw; do not
        // write REG_ENABLE (0x0). Vote via pdmem/0x320 and verify hwState (0x20).
        pdmem[kEpssPdmemVoteOff / 4 + domain] = selected;
        writeDomainPerf(base, domain, selected);
        __asm__ volatile("dsb sy" ::: "memory");
        const MarbleEpssSample post = marble_epss_wait_hw_state(
            base, domain, best, kEpssBootPollLimit, kEpssBootPollDelayUs, epssDelayUs, nullptr);
        domainFrequency[domain] = best;
        domainState[domain] = post.vote_rb;
        domainHwState[domain] = post.hw_ratio;
        domainEnabled[domain] = post.en;
        if (post.hw_ratio != 0u)
            domainHwSettled |= 1u << domain;
        else
            ++domainHwMismatch[domain];
        configuredDomains |= 1u << domain;
        minimumState[domain] = floorState;
        lowState[domain] = lowIdx;
        midState[domain] = midIdx;
        peakState[domain] = selected;
        screenOffState[domain] = offFrequency ? offState : floorState;
        marble_cpu_screen_budget[1 + domain] = screenOffState[domain];
        marble_cpu_screen_budget[4 + domain] = domainState[domain];
        marble_cpu_idle_power[5 + domain] = floorState;
        marble_cpu_idle_power[8 + domain] = selected;
        marble_cpu_idle_power[17 + domain] = domainState[domain];
        marble_cpu_dvfs_diag[domain] = post.hw_khz;
        marble_cpu_dvfs_diag[3 + domain] = votedKHzForState(domain, post.vote_rb);
        // voteRb= is requested PERF_STATE (0x320); rb= is actual hwState ratio (0x20 & 0xff).
        IOLog("MarbleCPU: domain=%u en=%u->%u dcvs=%x hw=%u->%u state=%u->%u freq=%u levels=%u maxAny=%u(i%u/c%u) voteRb=%u rb=%u settled=%u polls=%u\n",
            domain, en & 1u, post.en, dcvs, hwPreKHz, post.hw_khz, previous, selected, best,
            lvl.count, maxAny, maxAnyIdx, maxAnyCore, post.vote_rb, post.hw_ratio,
            post.converged ? 1u : 0u, post.polls);
        if (!post.converged) {
            IOLog("MarbleCPU: domain=%u hwState unsettled en=%u voteRb=%u hw=%u target=%u (%s)\n",
                domain, post.en, post.vote_rb, post.hw_khz, best,
                post.en ? "en=1 hw-not-at-target" : "en=0 skip-enable-check");
        }
    }
    unsigned l3Index = 0, l3Frequency = 0, l3Previous = 0, l3Floor = UINT32_MAX;
    l3Levels.count = 0;
    for (unsigned index = 0; index < 40; ++index) {
        const uint32_t row = base[0x100 / 4 + index];
        const unsigned frequency = row >> 30 ? (row & 255) * 19200 : 300000;
        if (index && frequency == l3Previous) break;
        l3Previous = frequency;
        unsigned at = l3Levels.count;
        while (at > 0 && l3Levels.khz[at - 1] > frequency) {
            l3Levels.khz[at] = l3Levels.khz[at - 1];
            l3Levels.index[at] = l3Levels.index[at - 1];
            --at;
        }
        l3Levels.khz[at] = frequency;
        l3Levels.index[at] = uint8_t(index);
        ++l3Levels.count;
        if (frequency > l3Frequency) { l3Frequency = frequency; l3Index = index; }
        if (frequency && frequency < l3Floor) { l3Floor = frequency; l3Minimum = index; }
    }
    l3Maximum = l3Index;
    l3MidState = l3Minimum;
    unsigned l3MidFreq = 0;
    const unsigned l3MidTarget = l3Frequency / 2;
    for (unsigned i = 0; i < l3Levels.count; ++i) {
        if (l3Levels.khz[i] <= l3MidTarget && l3Levels.khz[i] > l3MidFreq) {
            l3MidFreq = l3Levels.khz[i];
            l3MidState = l3Levels.index[i];
        }
    }
    l3Available = l3Frequency && l3Floor != UINT32_MAX && l3Levels.count > 0;
    l3CurrentState = l3Maximum;
    l3CurIdx = l3Levels.count ? l3Levels.count - 1 : 0;
    marble_cpu_l3_power[0] = l3Available ? l3Floor : 0;
    marble_cpu_l3_power[1] = l3Frequency;
    marble_cpu_l3[0] = base[0x90 / 4];
    base[0x90 / 4] = l3Index;
    __asm__ volatile("dsb sy" ::: "memory");
    marble_cpu_l3[1] = l3Index; marble_cpu_l3[2] = l3Frequency; marble_cpu_l3[3] = base[0x90 / 4];
    IOLog("MarbleCPU: L3 state=%u->%u frequency_khz=%u levels=%u readback=%u\n",
        marble_cpu_l3[0], l3Index, l3Frequency, l3Levels.count, marble_cpu_l3[3]);
    uint32_t enabled = 0;
    for (unsigned domain = 0; domain < 3; ++domain) {
        for (unsigned lane = 0; lane < domainCpuLanes[domain]; ++lane)
            if (domainCpuMask[domain] & (1u << lane)) {
                const unsigned physical = (domain == 0u ? 0u : domain == 1u ? 4u : 7u) + lane;
                enabled |= 1u << physical;
            }
    }
    idlePolicy.configure(enabled);
    for (unsigned domain = 0; domain < 3; ++domain)
        marble_cpu_idle_power[2 + domain] = idlePolicy.active(domain);
    frequencyMap = mapping;
    voteMemoryMap = voteMap;
    frequencyRegisters = base;
    voteRegisters = pdmem;
    marble_cpu_idle_power[0] = marble_cpu_screen_budget[0] = 1;
    unsigned dvfsArg = 1, memArg = 1, brightArg = 1, eMinMHz = 0;
    PE_parse_boot_argn("marble-cpu-dvfs", &dvfsArg, sizeof(dvfsArg));
    PE_parse_boot_argn("marble-mem-bcm", &memArg, sizeof(memArg));
    PE_parse_boot_argn("marble-bright-save", &brightArg, sizeof(brightArg));
    PE_parse_boot_argn("marble-e-min", &eMinMHz, sizeof(eMinMHz));
    if (&marble_edge_prime_cpu) {
        gPrimeCpuId = __atomic_load_n(&marble_edge_prime_cpu, __ATOMIC_RELAXED);
        __atomic_store_n(&marble_edge_prime_cpu, -1, __ATOMIC_RELEASE);
    }
    dvfsEnabled = dvfsArg != 0;
    memBcmEnabled = memArg != 0;
    brightSaveEnabled = brightArg != 0;
    baseEFloorKHz = eMinMHz * 1000u;
    dvfsPolicy.reset(2);
    uint64_t frequency;
    __asm__ volatile("mrs %0,cntfrq_el0" : "=r"(frequency));
    l3SampleTicks = frequency * 64 / 1000;
    dvfsSampleTicks = frequency * 16 / 1000;
    IOLog("MarbleCPU: fuxi-parity DVFS=%u memBcm=%u brightSave=%u eMin=%u\n",
        dvfsEnabled ? 1u : 0u, memBcmEnabled ? 1u : 0u, brightSaveEnabled ? 1u : 0u, eMinMHz);
    __atomic_store_n(&votesReady, 1u, __ATOMIC_RELEASE);
    thread_t govThread = THREAD_NULL;
    if (kernel_thread_start(governorThread, nullptr, &govThread) == KERN_SUCCESS && govThread) {
        __atomic_store_n(&governorRunning, true, __ATOMIC_RELEASE);
        thread_deallocate(govThread);
        IOLog("MarbleCPU: fuxi-parity governor thread started (16ms/40ms/128ms)\n");
    } else {
        IOLog("MarbleCPU: governor thread start failed; falling back to idle hook\n");
    }
    native_marble_system_sleep_configure();
}

extern "C" unsigned native_marble_cpu_report(char *out, unsigned cap) {
    unsigned at = snprintf(out, cap, "CPU smp=%u secondaries=%u free_pages=%u kHz=%u/%u/%u states=%u/%u/%u en=%u/%u/%u hw=%u/%u/%u mm=%u/%u/%u\n",
        armcpu_smp_requested, armcpu_smp_running, vm_page_free_count,
        domainFrequency[0], domainFrequency[1], domainFrequency[2],
        __atomic_load_n(&domainState[0], __ATOMIC_RELAXED),
        __atomic_load_n(&domainState[1], __ATOMIC_RELAXED),
        __atomic_load_n(&domainState[2], __ATOMIC_RELAXED),
        __atomic_load_n(&domainEnabled[0], __ATOMIC_RELAXED),
        __atomic_load_n(&domainEnabled[1], __ATOMIC_RELAXED),
        __atomic_load_n(&domainEnabled[2], __ATOMIC_RELAXED),
        __atomic_load_n(&domainHwState[0], __ATOMIC_RELAXED),
        __atomic_load_n(&domainHwState[1], __ATOMIC_RELAXED),
        __atomic_load_n(&domainHwState[2], __ATOMIC_RELAXED),
        __atomic_load_n(&domainHwMismatch[0], __ATOMIC_RELAXED),
        __atomic_load_n(&domainHwMismatch[1], __ATOMIC_RELAXED),
        __atomic_load_n(&domainHwMismatch[2], __ATOMIC_RELAXED));
    for (unsigned core = 0; core < 8 && at + 100 < cap; ++core)
        at += snprintf(out + at, cap - at, "CPU%u step=%u failure=%u psci=%d timer=%u ipi=%u\n",
            core, armcpu_smp_step[core], armcpu_smp_fail[core], armcpu_smp_psci_rc[core],
            armcpu_core_timer[core], armcpu_core_sgi[core]);
    at += snprintf(out + at, cap - at, "IPI sent=%llu received=%llu GICD_TYPER=%x\n",
        armcpu_ipi_sent, armcpu_ipi_interrupts, armcpu_gic_boot[3]);
    return at;
}

extern "C" void marble_cpu_report(char *out, unsigned cap) {
    if (!out || !cap) return;
    const int prime = &marble_edge_prime_cpu ? __atomic_load_n(&marble_edge_prime_cpu, __ATOMIC_RELAXED) : -2;
    const uint32_t ps0 = &marble_prime_stats ? marble_prime_stats[0] : 0u;
    const uint32_t ps1 = &marble_prime_stats ? marble_prime_stats[1] : 0u;
    const uint32_t ps2 = &marble_prime_stats ? marble_prime_stats[2] : 0u;
    const uint32_t ps3 = &marble_prime_stats ? marble_prime_stats[3] : 0u;
    const uint32_t lpm = (&marble_low_power_mode && __atomic_load_n(&marble_low_power_mode, __ATOMIC_RELAXED)) ? 1u : 0u;
    snprintf(out, cap,
             "khz=%u/%u/%u vote=%u/%u/%u busy=%u/%u/%u l3=%u mem=%u t=%d/%d/%d/%d/%d cap=%u/%u/%u lpm=%u prime=%d pstats=%u/%u/%u/%u",
             marble_cpu_dvfs_diag[0], marble_cpu_dvfs_diag[1], marble_cpu_dvfs_diag[2],
             marble_cpu_dvfs_diag[3], marble_cpu_dvfs_diag[4], marble_cpu_dvfs_diag[5],
             marble_cpu_dvfs_diag[6], marble_cpu_dvfs_diag[7], marble_cpu_dvfs_diag[8],
             marble_cpu_dvfs_diag[12], marble_cpu_dvfs_diag[13],
             int32_t(marble_cpu_thermal_diag[0]) / 1000,
             int32_t(marble_cpu_thermal_diag[1]) / 1000,
             int32_t(marble_cpu_thermal_diag[2]) / 1000,
             int32_t(marble_cpu_thermal_diag[3]) / 1000,
             int32_t(marble_cpu_thermal_diag[4]) / 1000,
             marble_cpu_thermal_diag[6] / 1000u,
             marble_cpu_thermal_diag[7] / 1000u,
             marble_cpu_thermal_diag[8] / 1000u,
             lpm, prime, ps0, ps1, ps2, ps3);
}

extern "C" void marble_cpu_idle_snapshot(uint64_t out[34])
{
    // Read on demand only, without adding another timer to idle CPUs.
    const bool interrupts = ml_set_interrupts_enabled(false);
    while (__atomic_exchange_n(&voteLock, 1u, __ATOMIC_ACQUIRE)) __asm__ volatile("yield");
    const uint64_t now = counterTicks();
    out[0] = now;
    out[1] = displayOn;
    for (unsigned i = 0; i < 8; ++i) {
        out[2+i] = idleElapsed[i] + (idleSince[i] ? now-idleSince[i] : 0);
        out[10+i] = __atomic_load_n(&coreBusyPm[i], __ATOMIC_RELAXED);
        out[18+i] = armcpu_core_timer[i];
        out[26+i] = armcpu_core_sgi[i];
    }
    __atomic_store_n(&voteLock, 0u, __ATOMIC_RELEASE);
    ml_set_interrupts_enabled(interrupts);
}
