#!/usr/bin/env python3
"""Model the MarbleCpu govSleepMs wake race against XNU's TH_UNINT clear_wait rule."""
import subprocess
import tempfile
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
source = (repo / 'package/MarbleCpu.cpp').read_text()
start = source.index('static void govSleepMs(')
depth = 0
end = start
for i in range(start, len(source)):
    if source[i] == '{':
        depth += 1
    elif source[i] == '}':
        depth -= 1
        if depth == 0:
            end = i + 1
            break
gov_sleep_ms = source[start:end]

harness = r'''
#include <cassert>
#include <cstdint>

enum { THREAD_UNINT = 1, THREAD_INTERRUPTED = 2, THREAD_AWAKENED = 3, THREAD_CONTINUE_NULL = 0 };
typedef void *event_t;
static volatile uint32_t gGovWake = 0;
static int wait_state = 0, unint_state = 0, wakeups = 0;
static int race_kick = 0;
static uint64_t now = 0;

static inline uint64_t mach_absolute_time(void) { return now; }
static inline void nanoseconds_to_absolutetime(uint64_t ns, uint64_t *out) { *out = ns; }
static inline void *current_thread(void) { return (void *)1; }
static int clear_wait(void *, int result) {
    // XNU clear_wait_internal: THREAD_INTERRUPTED is refused for TH_UNINT.
    if (result == THREAD_INTERRUPTED && unint_state) return 1;
    if (!wait_state) return 2;
    wait_state = 0;
    return 0;
}
static void assert_wait_deadline(event_t, int interruptible, uint64_t) {
    wait_state = 1;
    unint_state = (interruptible == THREAD_UNINT);
    // Kicker stores gGovWake before calling thread_wakeup; simulate that gap.
    if (race_kick) { race_kick = 0; gGovWake = 1; }
}
static void thread_block(int) { if (wait_state) wait_state = 0; }
static void thread_wakeup(event_t) { ++wakeups; if (wait_state) wait_state = 0; }
'''

cases = r'''
int main() {
    // Race: gGovWake is set after assert_wait_deadline but before thread_wakeup.
    // govSleepMs must leave the thread out of the wait state so the next
    // assert_wait_deadline does not run on a thread already in TH_WAIT.
    race_kick = 1;
    govSleepMs(250);
    assert(wait_state == 0);
    assert(gGovWake == 0);
    thread_wakeup(event_t(&gGovWake));
    assert(wait_state == 0);

    // Normal timeout path still clears the wait.
    race_kick = 0;
    govSleepMs(250);
    assert(wait_state == 0);
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix='marble-cpu-sleep-') as tmp:
    path = Path(tmp)
    (path / 'test.cpp').write_text(harness + '\n' + gov_sleep_ms + '\n' + cases)
    subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    str(path / 'test.cpp'), '-o', str(path / 'test')], check=True)
    subprocess.run([str(path / 'test')], check=True)
print('PASS: MarbleCpu govSleepMs clears the TH_UNINT wait with THREAD_AWAKENED')

# Retained-sleep deadline calculation and bounded park wait.
sleep_source = (repo / 'package/MarbleCpuSleep.c').read_text()

def extract(source, signature):
    start = source.index(signature)
    depth = 0
    for i in range(start, len(source)):
        if source[i] == '{':
            depth += 1
        elif source[i] == '}':
            depth -= 1
            if depth == 0:
                return source[start:i + 1]
    raise AssertionError(signature)

deadline_fn = extract(sleep_source, 'uint64_t marble_retained_deadline(')
park_fn = extract(sleep_source, 'int marble_retained_park_wait(')

# DTS-defined suspend parameter (firmware/inputs/marble_live.dts APSS_OFF).
dts = (repo / 'firmware/inputs/marble_live.dts').read_text()
apss = dts.index('APSS_OFF:')
param_line = dts[apss:apss + 400].split('arm,psci-suspend-param = <')[1].split('>')[0]
assert param_line == '0x4100c344', param_line
assert '0x4100c344u' in sleep_source and 'MARBLE_PSCI_SUSPEND_APSS_OFF' in sleep_source
assert 'armcpu_retained_standby' not in sleep_source
assert 'marble_psci_cpu_suspend(MARBLE_PSCI_SUSPEND_APSS_OFF)' in sleep_source

# Kernel wake deadline must be read from the virtual timer in virtual-counter
# ticks and must not discard an already-due compare (that cancelled XNU's timer
# and parked the boot CPU with no wake deadline).
kernel_deadline_fn = extract(sleep_source, 'static uint64_t retained_kernel_deadline(')
assert 'cntv_ctl_el0' in kernel_deadline_fn and 'cntv_cval_el0' in kernel_deadline_fn
assert 'if (ctl & 1ULL) return cval;' in kernel_deadline_fn
assert 'cval > now' not in kernel_deadline_fn
assert 'retained_kernel_deadline(retained_counter())' not in sleep_source
assert 'retained_kernel_deadline()' in sleep_source

# The retained sleep loop always keeps a bounded recheck deadline so it cannot
# park the boot CPU without any armed wake timer.
assert 'true, recheck_deadline,' in sleep_source
assert 'recheck_deadline = now + frequency;' in sleep_source
assert 'needs_mailbox_timer && (!mailbox_check' not in sleep_source

# Non-boot CPUs park with interrupts masked so they do not service wake
# interrupts (or run network work) while the boot CPU sleeps.
park = sleep_source.index('if(cdp!=&BootCpuData) {')
park_end = sleep_source.index('goto resume_cpu;', park)
park_block = sleep_source[park:park_end]
assert 'ml_set_interrupts_enabled(false)' in park_block
assert 'retained_parked[cpu],1' in park_block
assert 'while(!__atomic_load_n(&retained_release[cpu],__ATOMIC_ACQUIRE))' in park_block
assert park_block.index('ml_set_interrupts_enabled(false)') < park_block.index('retained_parked[cpu],1')
assert park_block.index('ml_set_interrupts_enabled(interrupts)') > park_block.index('while(!__atomic_load_n(&retained_release[cpu],__ATOMIC_ACQUIRE))')

# PMRD OSLog suppression follows the actual retained-sleep readiness instead of
# only checking whether the weak symbol exists.
patch = (repo / 'patches/xnu-11417/marble-retained-sleep.patch').read_text()
assert '#define PMRD_OSLOG_ENABLED() (!native_marble_cpu_sleep_ready || !native_marble_cpu_sleep_ready())' in patch

# ArmCpu::quiesceCPU must preserve cntv_ctl_el0 ENABLE while masking IMASK (bit 1)
# before ml_arm_sleep() so retained_kernel_deadline() observes XNU's compare value.
armcpu = (repo / 'shared/sources/ArmCpu/ArmCpu.cpp').read_text()
quiesce = extract(armcpu, 'void ArmCpu::quiesceCPU (void)')
assert 'ctl = (ctl & 1ULL) | 2ULL;' in quiesce
assert quiesce.index('ctl = (ctl & 1ULL) | 2ULL;') < quiesce.index('ml_arm_sleep();')
assert 'enableCPUTimeBase(false);' not in quiesce.split('ml_arm_sleep();')[0]

sleep_harness = r'''
#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
'''

sleep_cases = r'''
static uint64_t fake_now;
static uint64_t now_fn(void) { return ++fake_now; }
int main(void) {
    // No deadline sources -> nothing armed (documents the old gap).
    assert(marble_retained_deadline(100, 0, 0, 0, false, 0, 0) == 0);
    // Kernel wake deadline is honored even when nothing else is pending.
    assert(marble_retained_deadline(100, 5000, 0, 0, false, 0, 0) == 5000);
    assert(marble_retained_deadline(100, 0, 0, 0, true, 250, 0) == 250);
    assert(marble_retained_deadline(100, 5000, 0, 0, true, 1200, 0) == 1200);
    assert(marble_retained_deadline(100, 5000, 1, 800, false, 0, 0) == 800);
    assert(marble_retained_deadline(100, 5000, 1, 9000, false, 0, 0) == 5000);
    assert(marble_retained_deadline(100, 5000, 0, 0, false, 0, 3000) == 3000);
    assert(marble_retained_deadline(100, 5000, 0, 0, false, 0, 6000) == 5000);

    // Bounded park wait: a CPU that never parks times out instead of hanging.
    volatile unsigned parked[8] = {0, 1, 0, 0, 0, 0, 0, 0};
    unsigned mask = 0;
    fake_now = 0;
    assert(marble_retained_park_wait(0x7u, 0, parked, &mask, 100, now_fn) == -1);
    assert(mask == 0x3u); // cpus 0 (self) and 1 observed parked
    // Offline CPUs outside the required mask do not block sleep.
    assert(marble_retained_park_wait(0x3u, 0, parked, &mask, 100, now_fn) == 0);
    assert(mask == 0x3u);
    parked[2] = 1;
    assert(marble_retained_park_wait(0x7u, 0, parked, &mask, 100, now_fn) == 0);
    assert(mask == 0x7u);
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix='marble-retained-sleep-') as tmp:
    path = Path(tmp)
    (path / 'test.c').write_text(sleep_harness + '\n' + deadline_fn + '\n' + park_fn + '\n' + sleep_cases)
    subprocess.run(['clang', '-std=c11', '-Wall', '-Wextra', '-Werror',
                    str(path / 'test.c'), '-o', str(path / 'test')], check=True)
    subprocess.run([str(path / 'test')], check=True)
print('PASS: retained sleep deadline honors kernel/registered wake and park wait is bounded')
