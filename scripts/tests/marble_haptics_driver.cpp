// SPDX-License-Identifier: BSD-2-Clause-Patent
// Host harness for package/MarbleHaptics.cpp restore ordering and resonance math.
#define MARBLE_TEST_KERNEL_THREAD_POINTER 1
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <assert.h>
#include <IOKit/IOLib.h>
#include <kern/thread.h>

extern "C" {
void *IOMalloc(size_t size) { return malloc(size); }
void IOFree(void *address, size_t) { free(address); }
void IOLog(const char *, ...) {}
void IODelay(unsigned) {}
void thread_set_thread_name(thread_t, const char *) {}
int PE_parse_boot_argn(const char *, void *, int) { return 0; }
kern_return_t kernel_thread_start(void (*)(void *, wait_result_t), void *, thread_t *) { return 1; }
void thread_deallocate(thread_t) {}
thread_t current_thread(void) { return nullptr; }
void IOSleep(unsigned) {}
void thread_wakeup(event_t) {}
}
extern "C" {
void native_marble_haptics_runtime(void) {}
void native_marble_haptics_runtime_stop(void) {}
}
#include "../../package/MarbleHapticsMath.h"
#include "../../package/MarbleHaptics.cpp"

int main(void) {
    // readResonance arithmetic inside/outside the 160-180 Hz window.
    assert(marble_haptics_resonance_in_window(5882));
    assert(marble_haptics_resonance_in_window(5556)); // 180 Hz
    assert(marble_haptics_resonance_in_window(6250)); // 160 Hz
    assert(!marble_haptics_resonance_in_window(5500)); // >180 Hz
    assert(!marble_haptics_resonance_in_window(6300)); // <160 Hz
    assert(marble_haptics_resonance_period_us(0, 10) == 0);
    assert(marble_haptics_programmed_period(5882) == 1204);
    assert(marble_haptics_period_register(5882) == 1204);
    assert(marble_haptics_period_register(4000) == 819);
    assert(marble_haptics_period_register(100000) == 0xfff);

    // Fake SPMI windows so restore()'s writes complete immediately.
    static uint32_t cfgChannel[8], sdamChannel[8];
    memset(cfgChannel, 0, sizeof(cfgChannel));
    memset(sdamChannel, 0, sizeof(sdamChannel));
    cfgChannel[2] = 1;
    sdamChannel[2] = 1;
    cfg.found = true; cfg.apid = 0; cfg.writer.va = cfgChannel;
    ptn.found = true; ptn.apid = 0; ptn.writer.va = cfgChannel;
    sdam.found = true; sdam.apid = 0; sdam.writer.va = sdamChannel;
    observer.va = cfgChannel; observerStride = 0;

    stopping = 0;
    restored = 0;
    __atomic_store_n(&boostHeld, 1, __ATOMIC_RELEASE);
    __atomic_store_n(&driveActive, 1, __ATOMIC_RELEASE);
    carrierPeriodUS = 5882;

    // Drive before restore is accepted (writes config) and marks active.
    cfgChannel[0] = 0; sdamChannel[0] = 0;
    native_marble_haptics_restore();
    assert(__atomic_load_n(&stopping, __ATOMIC_ACQUIRE) == 1);
    assert(__atomic_load_n(&boostHeld, __ATOMIC_ACQUIRE) == 0);
    assert(__atomic_load_n(&driveActive, __ATOMIC_ACQUIRE) == 0);
    assert(carrierPeriodUS == 0);
    assert(marble_haptics_stats[57] == 1);
    // Restore wrote cfg 0x4c=0 and boost vreg off; last sdam value is the off command.
    assert(cfgChannel[4] == 0);
    assert(sdamChannel[4] == 1);

    // Once restore has set stopping, concurrent drive() is rejected without writes.
    const uint32_t beforeCfg = cfgChannel[0], beforeSdam = sdamChannel[0];
    assert(native_marble_haptics_drive(128, 5882) == kIOReturnBadArgument);
    assert(cfgChannel[0] == beforeCfg && sdamChannel[0] == beforeSdam);
    assert(__atomic_load_n(&boostHeld, __ATOMIC_ACQUIRE) == 0);
    assert(__atomic_load_n(&driveActive, __ATOMIC_ACQUIRE) == 0);

    // Second restore is a no-op.
    native_marble_haptics_restore();
    assert(cfgChannel[0] == beforeCfg && sdamChannel[0] == beforeSdam);
    puts("PASS: resonance window arithmetic and restore() rejects drive, clears boost/drive flags and writes off state once");
    return 0;
}
