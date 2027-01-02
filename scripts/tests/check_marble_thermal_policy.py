#!/usr/bin/env python3
"""Host test for the SM7475 thermal ceiling policy in MarbleSchedPolicy.h."""
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from marble_workspace import BUILD

repo = Path(__file__).resolve().parents[2]
out = BUILD / 'host-tests/thermal-policy'
out.mkdir(parents=True, exist_ok=True)

source = r'''#include "MarbleSchedPolicy.h"
#include <cassert>

int main() {
    const int32_t none = MARBLE_THERM_NONE;

    // 1. d1 (A710) and d2 (X2) share the tsens0 die bank: a hot prime cluster
    //    must cap the gold cluster even when its own sensors read cool.
    const uint32_t shared = marble_thermal_domain_cap_pct_ex(1, 70000, 93000, 0, 0, 0);
    const uint32_t own_hot = marble_thermal_domain_cap_pct_ex(1, 93000, 93000, 0, 0, 0);
    const uint32_t own_cool = marble_thermal_domain_cap_pct_ex(1, 70000, 70000, 0, 0, 0);
    assert(shared == own_hot);
    assert(shared < own_cool);
    assert(marble_thermal_domain_cap_pct_ex(2, 70000, 93000, 0, 0, 0) ==
           marble_thermal_domain_cap_pct_ex(2, 93000, 93000, 0, 0, 0));

    // 2. The measured 92.3 C peak on zone 2 caps the prime cluster to <= 50 %.
    assert(marble_thermal_domain_cap_pct_ex(2, 92300, 92300, 0, 0, 0) <= 50u);
    assert(marble_thermal_domain_cap_khz_ex(2, 2918400u, 0u, 92300, 92300, 0, 1, 0, 0) <= 1500000u);

    // 3. Each cluster's cap is monotonic non-increasing with temperature.
    for (unsigned domain = 0; domain < 3; ++domain) {
        uint32_t previous = 101u;
        for (int32_t mc = 60000; mc <= 115000; mc += 1000) {
            const uint32_t pct = marble_thermal_domain_cap_pct_ex(domain, mc, mc, 0, 0, 0);
            assert(pct <= previous);
            assert(pct >= 15u && pct <= 100u);
            previous = pct;
        }
    }

    // 4. The marble-e-min floor never lifts a cluster above its thermal cap
    //    once the little cluster passes its first thermal knee (90 C).
    assert(marble_thermal_domain_cap_khz_ex(0, 1804800u, 1804800u, 104000, none, 0, 1, 0, 0) == 902400u);
    // Below the knee the floor still applies when the cap is otherwise lower.
    assert(marble_thermal_domain_cap_khz_ex(0, 1804800u, 1500000u, 40000, none, 1, 1, 0, 0) == 1500000u);
    // Emergency throttling and sensor faults still override the floor.
    assert(marble_thermal_domain_cap_khz_ex(0, 1804800u, 1500000u, 40000, none, 0, 1, 1, 0) == 451200u);
    assert(marble_thermal_domain_cap_khz_ex(0, 1804800u, 1500000u, 40000, none, 0, 1, 0, 1) == 1191168u);

    // 5. An OPP floor above the effective cap yields to the cap.
    const uint32_t khz[4] = {300000u, 900000u, 1200000u, 1804800u};
    assert(marble_effective_max_index(khz, 4, 0, 900000u, 1200000u) == 1u);
    assert(marble_effective_max_index(khz, 4, 0, 1804800u, 1200000u) == 3u);
    assert(marble_effective_max_index(khz, 4, 1, 900000u, 1200000u) == 1u);
    return 0;
}
'''

(out / 'test.cpp').write_text(source)
subprocess.run([
    'xcrun', 'clang++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
    '-fsanitize=address,undefined', '-I', str(repo / 'package'),
    str(out / 'test.cpp'), '-o', str(out / 'test')
], check=True)
subprocess.run([str(out / 'test')], check=True)
print('PASS: MarbleSchedPolicy thermal ceiling host test (ASan/UBSan)')
