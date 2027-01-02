#!/usr/bin/env python3
"""Host test for XDCI parameter computation/reset preservation, VBUS restore paths, and SMMU ordering."""
import subprocess
import tempfile
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
source = (repo / 'package/MarbleUsb.cpp').read_text()

# Source-order assertions for the SMMU firmware-stream contract.
assert 'readUsbStreams();' in source
assert source.index('readUsbStreams();') < source.index('const uint32_t idr0')
assert source.index('clearSavedUsbStreams();') > source.index('if(!waitBits(cb+kCbTlbStatus/4,1u,0,10))')
assert 'restoreUsbStreamEntry(slot, slotSmr, slotS2cr);' in source
assert 'restoreUsbStreams();' in source
assert 'undoUsbSmmuIdentity();' in source
assert 'for (unsigned j = 0; j < gSavedCount; ++j)' in source
assert 'if (gSavedStreams[j].index == i) { saved = true; break; }' in source

helpers_start = source.index('// 24B119 AppleUSBXDCI parameter block')
helpers_end = source.index('void vbusOverride(bool on)', helpers_start)
helpers = source[helpers_start:helpers_end]

reset_start = source.index('    bool recoveryUsed =')
reset_end = source.index('public:', reset_start)
reset_body = source[reset_start:reset_end]

program = r'''
#include <cassert>
#include <cstdint>
#include "RuntimeUsbRegisters.h"
using IOReturn = int;
constexpr int kIOReturnNotReady=-1, kIOReturnTimeout=-2, kIOReturnSuccess=0;
static bool gStopping, gPhyInitialized=true, clocks=true, present=true, failRepeater=false, stopAfterResetPhy=false, stopAfterPhyInit=false;
static struct {uint32_t va[1024];} gScratch, gCoreMap;
constexpr unsigned kHsPhyControl=0, kHsVbusOverride=3;
static unsigned recoveries, resets, repeaterRestarts, vbusRestores;
static bool waitBits(volatile uint32_t*, uint32_t, uint32_t, unsigned) { return false; }
static bool restartRepeater() { ++repeaterRestarts; return !failRepeater; }
static void vbusOverride(bool on) { if (on) ++vbusRestores; present=on; }
static bool boardClocks() { return clocks; }
static void resetCore() { ++recoveries; }
static void resetPhy(bool sleepable) { assert(sleepable); if (stopAfterResetPhy) gStopping=true; }
static void initializePhy() { if (stopAfterPhyInit) gStopping=true; }
struct AppleUSBXDCI {
    uint32_t regs[1024]={};
    int error=0;
    bool persistent=false;
    uint32_t read(uint32_t offset) { return regs[offset/4]; }
    void write(uint32_t offset,uint32_t v) { regs[offset/4]=v; }
    int XDCI_CONTROLLER_RESET() { ++resets; int r=error; if(!persistent) error=0; return r; }
    void wakePipes() {}
};
struct Reset : AppleUSBXDCI {
''' + reset_body + r'''
};
''' + helpers + r'''
int main() {
    // Parameter computation: deterministic fields from hardware.
    uint32_t f[4] = {9,9,9,9};
    const uint32_t gctl = (0x123u << 19) | 0x12u;
    // mdwidth = (hw0>>8)&0xff | ((hw6>>8)&3)<<8; ram2 = hw7>>16.
    // ram2=4096, mdwidth=8 -> 4096 bytes > 40 -> (4096-40)/1024 = 3.
    xdciComputeParameters(gctl, 0x00000800u, 0u, 0x10000000u, f);
    assert(f[0] == 1u && f[1] == 0x123u && f[2] == 3u && f[3] == 4u);
    // Clamp to 16.
    uint32_t big[4];
    xdciComputeParameters(0u, 0x0000ff00u, 0x00000300u, 0xffff0000u, big);
    assert(big[2] == 16u);
    // Zero hardware (unmapped before start) still yields deterministic defaults.
    uint32_t zero[4];
    xdciComputeParameters(0u, 0u, 0u, 0u, zero);
    assert(zero[0] == 1u && zero[1] == 0u && zero[2] == 1u && zero[3] == 4u);
    // Reset updates only hardware-derived fields [1]/[2]; preserves [0]/[3].
    uint32_t resetf[4] = {7u, 0u, 4u, 11u};
    xdciUpdateResetParameters(gctl, 0x00000800u, 0u, 0x10000000u, resetf);
    assert(resetf[0] == 7u && resetf[3] == 11u);
    assert(resetf[1] == f[1] && resetf[2] == f[2]);

    // VBUS restoration on every failure path after vbusOverride(false).
    auto run = [&](bool failRep, bool stopPhy, bool stopInit, bool persistent) {
        Reset r;
        r.regs[0x704/4] = DWC3_DCTL_CSFTRST;
        r.error = kIOReturnTimeout;
        r.persistent = persistent;
        failRepeater = failRep; stopAfterResetPhy = stopPhy; stopAfterPhyInit = stopInit;
        gStopping = false; present = true; gScratch.va[kHsPhyControl] = kHsVbusOverride;
        recoveries = resets = repeaterRestarts = vbusRestores = 0;
        r.write(0x704, DWC3_DCTL_CSFTRST);
        return r.resetController();
    };
    // restartRepeater failure restores VBUS.
    run(true, false, false, false);
    assert(present && vbusRestores == 1);
    // gStopping after resetPhy restores VBUS.
    run(false, true, false, false);
    assert(present && vbusRestores == 1);
    // gStopping after initializePhy/wakePipes restores VBUS.
    run(false, false, true, false);
    assert(present && vbusRestores == 1);
    // Second reset retry failure restores VBUS (idempotent restore on failed retry).
    run(false, false, false, true);
    assert(present && vbusRestores >= 1);
    // Success path leaves VBUS present.
    run(false, false, false, false);
    assert(present && vbusRestores == 1);
    return 0;
}
'''

with tempfile.TemporaryDirectory(prefix='marble-usb-reset-') as tmp:
    path = Path(tmp)
    (path / 'test.cpp').write_text(program)
    subprocess.run(['xcrun', 'clang++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    '-I', str(repo / 'package'), str(path / 'test.cpp'),
                    '-o', str(path / 'test')], check=True)
    subprocess.run([str(path / 'test')], check=True)
print('PASS: XDCI parameter computation/reset preservation, VBUS restore paths and SMMU ordering')
