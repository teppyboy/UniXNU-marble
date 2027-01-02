// SPDX-License-Identifier: BSD-2-Clause-Patent
// Dynamic 60/90/120 Hz LTPS panel refresh-rate governor for marble (m16t_36_0d_0b).
// Default mode 1 (60/90/120) when sheng-vsync=120 and marble-power=1.
// Override via boot-arg marble-vrr=0 (locked 120), 1 (60/90/120), or 2 (60/120).
#include <IOKit/IOLib.h>
#include <kern/clock.h>
#include <kern/sched_prim.h>
#include <kern/thread.h>
#include <pexpert/pexpert.h>
#include <string.h>
#include "MarbleRefreshPolicy.h"
#include "MarblePowerMode.h"

extern "C" {
volatile uint32_t marble_low_power_mode = 0;
volatile uint32_t marble_limit_frame_rate = 0;
extern volatile uint32_t sheng_sched_low_power __attribute__((weak_import));
bool native_marble_panel_control_available(void);
IOReturn native_marble_panel_set_refresh(uint32_t hz);
bool native_gop_scanout_is_parked(void);
unsigned native_legacy_refresh_hz(void);
unsigned native_marble_get_max_refresh_hz(void);
bool native_marble_publish_refresh(unsigned hz);
void native_legacy_refresh_changed(unsigned hz) __attribute__((weak_import));

extern uint64_t marbleLastTouch __attribute__((weak_import));
extern volatile uint32_t native_legacy_direct[14];
extern volatile uint32_t marble_display_transfers;
extern volatile uint64_t marble_gpu_boost_active __attribute__((weak_import));
extern volatile uint32_t marble_gpu_busy_pm __attribute__((weak_import));
extern volatile uint64_t marble_gpu_idle_power[16] __attribute__((weak_import));
extern volatile uint32_t native_gpu_dcvs[15] __attribute__((weak_import));
extern volatile uint32_t marble_panel_mode_state[12];

volatile uint32_t marble_vrr_diag[8];
volatile uint32_t marble_vrr_publish[4];
}

namespace {
constexpr uint32_t kPollActiveMs = 250;
constexpr uint32_t kPollParkedMs = 2000;

volatile uint32_t gVrrWake = 0;
volatile bool gVrrStarted = false;
volatile bool gVrrPanelOn = true;
volatile bool gVrrWakeBoost = false;
volatile bool gVrrCapChanged = false;
volatile uint32_t gVrrMode = MARBLE_VRR_OFF;
volatile uint32_t gVrrTargetHz = 120;
volatile uint32_t gVrrLastRate = 0;
volatile uint32_t gVrrLastGpuPm = 0;
volatile uint32_t gVrrLastTouchMs = 0;
volatile uint32_t gVrrSwitches = 0;
volatile uint32_t gVrrFails = 0;
volatile int32_t gVrrLastErr = 0;
volatile uint64_t gVrrMs60 = 0, gVrrMs90 = 0, gVrrMs120 = 0;

static inline uint64_t absToMs(uint64_t abs) {
    uint64_t ns = 0;
    absolutetime_to_nanoseconds(abs, &ns);
    return ns / 1000000ULL;
}

static void sleepMs(uint32_t ms) {
    uint64_t delta = 0, deadline = 0;
    nanoseconds_to_absolutetime(uint64_t(ms) * 1000000ULL, &delta);
    deadline = mach_absolute_time() + delta;
    if (__atomic_exchange_n(&gVrrWake, 0u, __ATOMIC_ACQ_REL)) return;
    assert_wait_deadline(event_t(&gVrrWake), THREAD_UNINT, deadline);
    if (__atomic_load_n(&gVrrWake, __ATOMIC_ACQUIRE)) {
        clear_wait(current_thread(), THREAD_AWAKENED);
        __atomic_store_n(&gVrrWake, 0u, __ATOMIC_RELEASE);
        return;
    }
    thread_block(THREAD_CONTINUE_NULL);
    __atomic_store_n(&gVrrWake, 0u, __ATOMIC_RELEASE);
}

static void vrrWorker(void *, wait_result_t) {
    // Wait until compositor scanout is live and first frames have settled.
    while (!native_marble_panel_control_available() ||
           (native_legacy_direct[0] + marble_display_transfers) < 5u) {
        IOSleep(500);
    }

    uint64_t prevAbs = mach_absolute_time();
    uint64_t prevMs = absToMs(prevAbs);
    uint32_t prevFrames = native_legacy_direct[0] + marble_display_transfers;
    uint32_t curHz = native_legacy_refresh_hz();
    if (!marble_refresh_hz_valid(curHz)) curHz = 120u;

    MarbleRefreshPolicy policy;
    marble_refresh_policy_init(&policy, gVrrMode, curHz, prevMs);
    __atomic_store_n(&gVrrTargetHz, curHz, __ATOMIC_RELAXED);

    IOLog("MarbleVrr: started mode=%u initial=%u Hz\n", gVrrMode, curHz);

    for (;;) {
        const bool parked = native_gop_scanout_is_parked() || !__atomic_load_n(&gVrrPanelOn, __ATOMIC_ACQUIRE);
        sleepMs(parked ? kPollParkedMs : kPollActiveMs);

        const uint64_t nowAbs = mach_absolute_time();
        const uint64_t nowMs = absToMs(nowAbs);
        const uint64_t dtMs = (nowMs > prevMs) ? (nowMs - prevMs) : 1ULL;
        const uint32_t curFrames = native_legacy_direct[0] + marble_display_transfers;

        // Only recompute swapRate and accumulate dwell on windows >= 150 ms so early touch wakeups never spike rate.
        uint32_t swapRate = gVrrLastRate;
        if (parked) {
            swapRate = 0u;
            prevAbs = nowAbs;
            prevMs = nowMs;
            prevFrames = curFrames;
            __atomic_store_n(&gVrrLastRate, 0u, __ATOMIC_RELAXED);
        } else if (dtMs >= 150ULL) {
            if (policy.current_hz == 60u) __atomic_add_fetch(&gVrrMs60, dtMs, __ATOMIC_RELAXED);
            else if (policy.current_hz == 90u) __atomic_add_fetch(&gVrrMs90, dtMs, __ATOMIC_RELAXED);
            else __atomic_add_fetch(&gVrrMs120, dtMs, __ATOMIC_RELAXED);
            swapRate = uint32_t((uint64_t(curFrames - prevFrames) * 1000ULL) / dtMs);
            prevAbs = nowAbs;
            prevMs = nowMs;
            prevFrames = curFrames;
            __atomic_store_n(&gVrrLastRate, swapRate, __ATOMIC_RELAXED);
        }

        if (native_gop_scanout_is_parked() || !__atomic_load_n(&gVrrPanelOn, __ATOMIC_ACQUIRE)) {
            continue;
        }

        if (__atomic_exchange_n(&gVrrWakeBoost, false, __ATOMIC_ACQ_REL)) {
            marble_refresh_policy_wake(&policy, nowMs);
        }
        if (__atomic_exchange_n(&gVrrCapChanged, false, __ATOMIC_ACQ_REL)) {
            policy.backoff_until_ms = 0;
            policy.low_since_ms = 0;
        }

        uint64_t touchAgeMs = 60000ULL;
        if (&marbleLastTouch) {
            const uint64_t lastT = __atomic_load_n(&marbleLastTouch, __ATOMIC_ACQUIRE);
            if (lastT && nowAbs >= lastT) touchAgeMs = absToMs(nowAbs - lastT);
        }
        const bool gpuBoost = (&marble_gpu_boost_active &&
                               __atomic_load_n(&marble_gpu_boost_active, __ATOMIC_ACQUIRE) != 0ULL);
        const uint32_t gpuPm = &marble_gpu_busy_pm ? __atomic_load_n(&marble_gpu_busy_pm, __ATOMIC_RELAXED) : 0u;
        const bool heavyGpu = gpuBoost || gpuPm >= 150u;

        __atomic_store_n(&gVrrLastGpuPm, gpuPm, __ATOMIC_RELAXED);
        __atomic_store_n(&gVrrLastTouchMs, touchAgeMs > UINT32_MAX ? UINT32_MAX : uint32_t(touchAgeMs), __ATOMIC_RELAXED);

        // Keep policy in sync if another path changed the hardware mode.
        const uint32_t hwHz = native_legacy_refresh_hz();
        if ((hwHz == 60u || hwHz == 90u || hwHz == 120u) && hwHz != policy.current_hz) {
            policy.current_hz = hwHz;
        }

        const uint32_t lpm = __atomic_load_n(&marble_low_power_mode, __ATOMIC_ACQUIRE);
        const uint32_t lim = __atomic_load_n(&marble_limit_frame_rate, __ATOMIC_ACQUIRE);
        const uint32_t maxHz = (lpm || lim) ? 60u : 120u;
        const uint32_t target = marble_refresh_policy_decide(
            &policy, nowMs, true, touchAgeMs, swapRate, heavyGpu, maxHz);
        __atomic_store_n(&gVrrTargetHz, target, __ATOMIC_RELAXED);

        if (target == policy.current_hz) continue;

        const IOReturn rc = native_marble_panel_set_refresh(target);
        __atomic_store_n(&gVrrLastErr, int32_t(rc), __ATOMIC_RELAXED);
        if (rc == kIOReturnSuccess) {
            const uint32_t prevHz = policy.current_hz;
            const bool published = native_marble_publish_refresh(target);
            if (&native_legacy_refresh_changed) native_legacy_refresh_changed(target);
            marble_refresh_policy_note_result(&policy, target, true, absToMs(mach_absolute_time()));
            IOLog("MarbleVrr: switch %u->%u published=%u\n", prevHz, target, published ? 1u : 0u);
            const uint32_t sw = __atomic_add_fetch(&gVrrSwitches, 1u, __ATOMIC_RELAXED);
            marble_vrr_diag[0] = target;
            marble_vrr_diag[1] = sw;
            marble_vrr_diag[2] = swapRate;
            marble_vrr_diag[3] = uint32_t(touchAgeMs);
        } else {
            const uint32_t fl = __atomic_add_fetch(&gVrrFails, 1u, __ATOMIC_RELAXED);
            marble_refresh_policy_note_result(&policy, target, false, absToMs(mach_absolute_time()));
            marble_vrr_diag[4] = fl;
            marble_vrr_diag[5] = uint32_t(rc);
            marble_vrr_diag[6] = marble_panel_mode_state[2];
            marble_vrr_diag[7] = target;
            IOLog("MarbleVrr: switch %u->%u failed rc=%x mode_st=%u\n",
                  policy.current_hz, target, rc, marble_panel_mode_state[2]);
        }
    }
}
} // namespace

extern "C" void native_marble_vrr_kick(void) {
    if (!__atomic_load_n(&gVrrStarted, __ATOMIC_ACQUIRE)) return;
    __atomic_store_n(&gVrrWake, 1u, __ATOMIC_RELEASE);
    thread_wakeup(event_t(&gVrrWake));
}

extern "C" void native_marble_vrr_display_power(bool on) {
    __atomic_store_n(&gVrrPanelOn, on, __ATOMIC_RELEASE);
    if (on) {
        __atomic_store_n(&gVrrWakeBoost, true, __ATOMIC_RELEASE);
        native_marble_vrr_kick();
    }
}

extern "C" void native_marble_set_low_power_mode(bool on) {
    const uint32_t next = on ? 1u : 0u;
    const uint32_t prev = __atomic_exchange_n(&marble_low_power_mode, next, __ATOMIC_ACQ_REL);
    if (&sheng_sched_low_power && on) {
        __atomic_store_n(&sheng_sched_low_power, 1u, __ATOMIC_RELEASE);
    }
    if (prev != next) {
        IOLog("MarbleVrr: Low Power Mode=%u\n", next);
        __atomic_store_n(&gVrrCapChanged, true, __ATOMIC_RELEASE);
        native_marble_vrr_kick();
    }
}

extern "C" void native_marble_set_limit_frame_rate(bool on) {
    const uint32_t next = on ? 1u : 0u;
    const uint32_t prev = __atomic_exchange_n(&marble_limit_frame_rate, next, __ATOMIC_ACQ_REL);
    if (prev != next) {
        IOLog("MarbleVrr: Limit Frame Rate=%u\n", next);
        __atomic_store_n(&gVrrCapChanged, true, __ATOMIC_RELEASE);
        native_marble_vrr_kick();
    }
}

extern "C" void native_marble_vrr_start(void) {
    if (__atomic_load_n(&gVrrStarted, __ATOMIC_ACQUIRE)) return;
    const unsigned maxHz = native_marble_get_max_refresh_hz();
    if (maxHz != 120u) return;

    unsigned powerPolicy = 0;
    PE_parse_boot_argn("marble-power", &powerPolicy, sizeof(powerPolicy));
    unsigned mode = (powerPolicy == 1u) ? MARBLE_VRR_60_90_120 : MARBLE_VRR_OFF;
    PE_parse_boot_argn("marble-vrr", &mode, sizeof(mode));
    if (mode > MARBLE_VRR_60_120) mode = MARBLE_VRR_60_90_120;
    gVrrMode = mode;

    thread_t worker = THREAD_NULL;
    if (kernel_thread_start(vrrWorker, nullptr, &worker) == KERN_SUCCESS && worker) {
        __atomic_store_n(&gVrrStarted, true, __ATOMIC_RELEASE);
        thread_deallocate(worker);
    } else {
        IOLog("MarbleVrr: worker thread creation failed\n");
    }
}

extern "C" void marble_vrr_report(char *out, unsigned cap) {
    if (!out || !cap) return;
    const uint32_t lpm = __atomic_load_n(&marble_low_power_mode, __ATOMIC_RELAXED);
    const uint32_t lim = __atomic_load_n(&marble_limit_frame_rate, __ATOMIC_RELAXED);
    const char *capName = (lpm && lim) ? "BOTH" : (lpm ? "LPM" : (lim ? "LIM" : "AUTO"));
    const uint32_t gpuMhz = &marble_gpu_idle_power ? uint32_t(marble_gpu_idle_power[11] / 1000000ULL) : 0u;
    const uint32_t gpuLvl = &native_gpu_dcvs ? native_gpu_dcvs[1] : 0u;
    snprintf(out, cap,
             "enabled=%u mode=%u cap=%s lpm=%u lim=%u hz=%u target=%u switches=%u fails=%u err=%x rate=%u gpu_pm=%u gpu=%uM/L%u touch_ms=%u ms60=%llu ms90=%llu ms120=%llu",
             gVrrStarted ? 1u : 0u, gVrrMode, capName, lpm, lim, native_legacy_refresh_hz(),
             gVrrTargetHz, gVrrSwitches, gVrrFails, uint32_t(gVrrLastErr),
             gVrrLastRate, gVrrLastGpuPm, gpuMhz, gpuLvl, gVrrLastTouchMs, gVrrMs60, gVrrMs90, gVrrMs120);
}
