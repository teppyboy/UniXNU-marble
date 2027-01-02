#!/usr/bin/env python3
"""Host test for topology-derived EPSS domain masks and masked PERF_STATE writes."""
import subprocess
import sys
import tempfile
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
cpu_source = (repo / 'package/MarbleCpu.cpp').read_text()

assert 'kDomainCpuCount' not in cpu_source, 'hardcoded EPSS domain counts must be gone'
assert 'gRuntimeUsbMode' not in cpu_source, 'mode-3 EPSS special case must be gone'
assert 'marble_cpu_domain_mask_add' in cpu_source, 'topology mask derivation missing'
assert 'ml_get_topology_info' in cpu_source, 'topology lookup missing'

source = r'''#include "MarbleCpuIdlePolicy.h"
#include "MarbleEpss.h"
#include <cassert>
#include <cstring>

static void testMasks(const uint32_t *ids, unsigned n,
                      uint32_t d0, uint32_t d1, uint32_t d2,
                      unsigned c0, unsigned c1, unsigned c2,
                      unsigned l0, unsigned l1, unsigned l2) {
    MarbleCpuDomainCpuMask m = marble_cpu_domain_cpu_masks(ids, n);
    assert(m.mask[0] == d0 && m.mask[1] == d1 && m.mask[2] == d2);
    assert(m.count[0] == c0 && m.count[1] == c1 && m.count[2] == c2);
    assert(m.lanes[0] == l0 && m.lanes[1] == l1 && m.lanes[2] == l2);
}

int main() {
    // 7-core resident-USB topology: affinity 0x100 (physical core 1, domain 0 lane 1)
    // is firmware-owned. EPSS per-core lanes are domain-local (0..3 / 0..2 / 0).
    const uint32_t seven[7] = {0x000, 0x200, 0x300, 0x400, 0x500, 0x600, 0x700};
    testMasks(seven, 7, 0x0d, 0x07, 0x01, 3, 3, 1, 4, 3, 1);
    MarbleCpuDomainCpuMask m7 = marble_cpu_domain_cpu_masks(seven, 7);
    assert((m7.mask[0] & (1u << 1)) == 0);
    assert((m7.mask[0] | m7.mask[1] | m7.mask[2]) == 0x0f);

    // 8-core kernel-USB topology: all physical cores 0..7 present.
    const uint32_t eight[8] = {0x000, 0x100, 0x200, 0x300, 0x400, 0x500, 0x600, 0x700};
    testMasks(eight, 8, 0x0f, 0x07, 0x01, 4, 3, 1, 4, 3, 1);
    MarbleCpuDomainCpuMask m8 = marble_cpu_domain_cpu_masks(eight, 8);
    assert((m8.mask[0] | m8.mask[1] | m8.mask[2]) == 0x0f);

    // Physical-to-domain mapping.
    assert(MarbleCpuIdlePolicy::domain(0) == 0 && MarbleCpuIdlePolicy::domain(3) == 0);
    assert(MarbleCpuIdlePolicy::domain(4) == 1 && MarbleCpuIdlePolicy::domain(6) == 1);
    assert(MarbleCpuIdlePolicy::domain(7) == 2);

    // Masked per-core DCVS write: lane 1 is untouched in the 7-core mask, lanes 0/2/3 are written.
    uint32_t regs[0x4000 / 4];
    for (uint32_t &v : regs) v = 0xdeadbeefu;
    volatile uint32_t *perf = &marble_epss_domain_regs(regs, 0)[kEpssPerfStateOff / 4u];
    marble_epss_write_vote_masked(regs, 0, 1u /* per-core DCVS */, m7.lanes[0], m7.mask[0], 42u);
    assert(perf[0] == 42u && perf[1] == 0xdeadbeefu && perf[2] == 42u && perf[3] == 42u);
    assert(perf[4] == 0xdeadbeefu && perf[7] == 0xdeadbeefu);

    // Domain vote with an empty mask must not touch PERF_STATE at all.
    for (uint32_t &v : regs) v = 0xdeadbeefu;
    marble_epss_write_vote_masked(regs, 0, 0u, m7.lanes[0], 0u, 9u);
    assert(perf[0] == 0xdeadbeefu);
    // Non-DCVS domain vote writes lane 0 only when the domain owns at least one CPU.
    marble_epss_write_vote_masked(regs, 0, 0u, m7.lanes[0], m7.mask[0], 9u);
    assert(perf[0] == 9u && perf[1] == 0xdeadbeefu);

    // Domain 1 uses domain-local lanes 0..2 for physical cores 4..6.
    for (uint32_t &v : regs) v = 0xdeadbeefu;
    volatile uint32_t *perf1 = &marble_epss_domain_regs(regs, 1)[kEpssPerfStateOff / 4u];
    marble_epss_write_vote_masked(regs, 1, 1u, m8.lanes[1], m8.mask[1], 77u);
    assert(perf1[0] == 77u && perf1[1] == 77u && perf1[2] == 77u);
    assert(perf1[3] == 0xdeadbeefu && perf1[4] == 0xdeadbeefu && perf1[7] == 0xdeadbeefu);

    // Existing write_vote compatibility helper still writes lanes 0..count-1.
    for (uint32_t &v : regs) v = 0xdeadbeefu;
    marble_epss_write_vote(regs, 0, 1u, 4u, 5u);
    assert(perf[0] == 5u && perf[1] == 5u && perf[2] == 5u && perf[3] == 5u && perf[4] == 0xdeadbeefu);
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix='marble-cpu-epss-') as tmp:
    path = Path(tmp)
    (path / 'test.cpp').write_text(source)
    subprocess.run([
        'xcrun', 'clang++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
        '-fsanitize=address,undefined', '-I', str(repo / 'package'),
        str(path / 'test.cpp'), '-o', str(path / 'test')
    ], check=True)
    subprocess.run([str(path / 'test')], check=True)
print('PASS: topology-derived EPSS masks and masked PERF_STATE writes (ASan/UBSan)')
