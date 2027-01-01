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
