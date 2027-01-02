#!/usr/bin/env python3
"""Host-verifiable ArmCpu bring-up invariants and bounded secondary-start poll logic.

The kernel kext itself cannot be linked on the host; this test compiles the
extracted pure polling helper with stubs and asserts the source-level fail-closed
contract (PSCI result recording, bounded wait, diagnostic panic, cache ranges).
"""
import subprocess
import tempfile
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
source = (repo / 'shared/sources/ArmCpu/ArmCpu.cpp').read_text()

assert 'cleanToMemory (LowResetVectorBase, 0x10000)' not in source
assert 'LowResetVectorEnd' in source and 'LowResetVectorBase' in source
assert 'resetEnd - resetBase' in source
assert 'sizeof (reset_handler_data_t)' in source
assert 'sizeof (boot_args)' in source
assert '#include <pexpert/arm64/boot.h>' in source
assert 'reset_handler_data_t' in source and 'LowResetVectorEnd' in source
assert 'armcpu_smp_fail[logicalId] = 5' in source, 'PSCI CPU_ON failure not recorded'
assert 'armcpu_smp_fail[logicalId] = 6' in source, 'missing PSCI conduit not recorded'
assert 'armcpuPollSecondary' in source and 'kArmCpuStartTimeoutMs' in source
assert 'panic ("ArmCpu: CPU %u failed to start step=%u fail=%u psci=%d"' in source
assert 'processor_start (self->machProcessor);' in source

consts_start = source.index('static constexpr uint32_t kArmCpuStartFailTimeout')
consts_end = source.index('static constexpr unsigned kArmCpuStartTimeoutMs', consts_start)
poll_start = source.index('static unsigned armcpuPollSecondary', consts_end)
poll_end = source.index('// Polls until the bits clear.', poll_start)
helpers = source[consts_start:consts_end] + '\n' + source[poll_start:poll_end]

program = r'''#include <cassert>
#include <cstdint>

static unsigned sleeps;
static uint64_t now_ticks;
static volatile uint32_t *poll_step;
static uint64_t fakeNow(void) { return now_ticks; }
static void fakeSleep(unsigned ms) { assert(ms == 1); ++sleeps; now_ticks += 10; }
static uint64_t advancingNow(void) {
    now_ticks += 10;
    if (now_ticks == 30 && poll_step) *poll_step = 7;
    return now_ticks;
}

''' + helpers + r'''
int main() {
    // Already running.
    volatile uint32_t step = 7, fail = 0;
    sleeps = 0; now_ticks = 0;
    assert(armcpuPollSecondary(&step, &fail, 1000, fakeNow, fakeSleep) == 0 && sleeps == 0);

    // Recorded failure surfaces immediately (e.g. PSCI CPU_ON rc != 0 sets fail=5).
    step = 4; fail = 5; sleeps = 0;
    assert(armcpuPollSecondary(&step, &fail, 1000, fakeNow, fakeSleep) == 5 && sleeps == 0);

    // Core never reaches initCPU: bounded deadline returns timeout code.
    step = 4; fail = 0; sleeps = 0; now_ticks = 0;
    assert(armcpuPollSecondary(&step, &fail, 100, fakeNow, fakeSleep) == kArmCpuStartFailTimeout);
    assert(sleeps == 10 && now_ticks == 100);

    // Core reaches step 7 before the deadline.
    step = 4; fail = 0; sleeps = 0; now_ticks = 0; poll_step = &step;
    assert(armcpuPollSecondary(&step, &fail, 100, advancingNow, fakeSleep) == 0);
    assert(sleeps == 2);
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix='marble-armcpu-boot-') as tmp:
    path = Path(tmp)
    (path / 'test.cpp').write_text(program)
    subprocess.run(['xcrun', 'clang++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    str(path / 'test.cpp'), '-o', str(path / 'test')], check=True)
    subprocess.run([str(path / 'test')], check=True)
print('PASS: ArmCpu bounded secondary wait helper and source fail-closed assertions')
