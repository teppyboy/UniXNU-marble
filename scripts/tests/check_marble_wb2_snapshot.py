#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Check the DPU 8.x WB_2 + CWB_0 linear snapshot path and its guards."""
import re
import subprocess
import tempfile
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
header = (repo / 'package/MarbleDisplaySlots.h').read_text()
scanout = (repo / 'package/MarbleScanout.cpp').read_text()
display = (repo / 'package/MarbleDisplay.cpp').read_text()
legacy = (repo / 'shared/sources/GopFramebuffer/NativeLegacyDisplay.cpp').read_text()

harness = r'''
#include <cassert>
#include <cstdint>
#include "MarbleDisplaySlots.h"

int main() {
    using namespace MarbleDisplay;
    using namespace MarbleDisplay::Wb2;

    // Slot layout: 12 direct slots, HUD at 12, WB_2 target at 13, 14 mapped slots.
    static_assert(slots == 12);
    static_assert(hudSlot == 12);
    static_assert(wbSlot == 13);
    static_assert(mapSlots == 14);
    static_assert(mapSlotTables == 16);
    static_assert(mapTablePages == 128 + 14 * 16);
    static_assert(mapTablePages <= 512);

    // Offsets relative to the MDSS mapping at 0xae00000 (Linux catalog + 0x1000).
    static_assert(ctl == 0x16000);
    static_assert(ctlFlush == 0x16018);
    static_assert(ctlWbActive == 0x160ec);
    static_assert(ctlCwbActive == 0x160f0);
    static_assert(ctlWbFlush == 0x16108);
    static_assert(ctlCwbFlush == 0x1610c);
    static_assert(mdpTopIntrStatus == 0x1014);
    static_assert(mdpTopIntrClear == 0x1018);
    static_assert(mdpTopClkCtrl == 0x12bc);
    static_assert(wb == 0x66000);
    static_assert(cwb == 0x66a00);
    static_assert(wbDstFormat == 0x66000);
    static_assert(wbDst0Addr == 0x6600c);
    static_assert(wbDstYstride0 == 0x6601c);
    static_assert(wbOutSize == 0x66074);
    static_assert(wbMux == 0x66150);
    static_assert(wbOutImageSize == 0x662c0);
    static_assert(cwbMux == 0x66a00);
    static_assert(cwbMode == 0x66a04);

    // Register bitfields from upstream dpu_hw_wb.c / dpu_hw_cwb.c / dpu_hw_ctl.c.
    static_assert(wb2ActiveBit == (1u << 2));
    static_assert(cwb0ActiveBit == 1u);
    static_assert(wb2FlushBit == (1u << 2));
    static_assert(cwb0FlushBit == 1u);
    static_assert(ctlWbFlushBit == (1u << 16));
    static_assert(ctlCwbFlushBit == (1u << 28));
    static_assert(wbDoneBit == (1u << 4));
    static_assert(wbMuxCwb0 == 0xd);
    static_assert(muxDisabled == 0xf);
    static_assert(cwbInputLmOut == 0);
    static_assert(formatLinearArgb8888 == 0x237ff);
    static_assert(packPatternArgb8888 == 0x03020001);
    static_assert(alphaX == 0xff);
    static_assert(flushTimeoutMs > 0 && doneTimeoutMs > 0);

    const uint64_t slotBytes = 32ull << 20;
    assert(geometryValid(1080, 2400, 4352, 4352ull * 2400, slotBytes));
    assert(geometryValid(1080, 2400, 4320, 4320ull * 2400, slotBytes));
    assert(!geometryValid(0, 2400, 4320, slotBytes, slotBytes));
    assert(!geometryValid(1080, 0, 4320, slotBytes, slotBytes));
    assert(!geometryValid(1080, 2400, 4319, slotBytes, slotBytes));
    assert(!geometryValid(1080, 2400, 4318, slotBytes, slotBytes));
    assert(!geometryValid(1080, 2400, 0x10000, slotBytes, slotBytes));
    assert(!geometryValid(1080, 2400, 4352, 4352ull * 2400 - 1, slotBytes));
    assert(!geometryValid(1080, 2400, 4352, slotBytes, 4352ull * 2400 - 1));
    assert(!geometryValid(4097, 2400, 4097 * 4, 32ull << 20, slotBytes));
    assert(!geometryValid(1080, 8193, 4320, 4320ull * 8193, slotBytes));
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix='marble-wb2-') as directory:
    directory = Path(directory)
    source = directory / 'test.cpp'
    binary = directory / 'test'
    source.write_text(harness)
    subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    '-I', str(repo / 'package'), str(source), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)

# Slot bounds in the production translation unit.
assert 'kDpuHudSlot = MarbleDisplay::hudSlot, kDpuWbSlot = MarbleDisplay::wbSlot' in scanout
assert 'kDpuMapSlots = MarbleDisplay::mapSlots' in scanout
assert 'static_assert(128 + kDpuMapSlots * kDpuSlotTables <= 512' in scanout
assert 'static_assert(mapTablePages <= 512u' in header
assert 'native_marble_wb_dpu_map' in scanout
assert 'gDpuTables + 1024 + static_cast<size_t>(kDpuWbSlot)' in scanout

# Writeback register programming and register restore.
for token in (
    'native_marble_dpu_writeback_snapshot',
    'wr(cwbMux, 0)',
    'wr(cwbMode, cwbInputLmOut)',
    'wbMuxCwb0',
    'wr(wbDstFormat, formatLinearArgb8888)',
    'wr(wbDstPackPattern, packPatternArgb8888)',
    'wr(wbDst0Addr, gWbIova)',
    'wr(wbDstYstride0, rowBytes & 0xffffu)',
    'wr(wbOutSize, (height << 16) | width)',
    'wr(ctlWbActive, savedWbActive | wb2ActiveBit)',
    'wr(ctlCwbActive, savedCwbActive | cwb0ActiveBit)',
    'wr(ctlCwbFlush, cwb0FlushBit)',
    'wr(ctlWbFlush, wb2FlushBit)',
    'wr(ctlFlush, ctlWbFlushBit | ctlCwbFlushBit | ctlFlushMaskCtl)',
    'wr(mdpTopIntrClear, wbDoneBit)',
    'dpuClean(gWbBase, bytes)',
    'memcpy(out, gWbBase, bytes)',
):
    assert token in scanout, token

start = scanout.index('extern "C" bool native_marble_dpu_writeback_snapshot')
end = scanout.index('\nextern "C"', start + 10)
wb_body = scanout[start:end]
assert 'while' not in wb_body, 'writeback wait loops must be bounded'
assert 'for (uint32_t ms = 0; ms < timeoutMs; ++ms)' in wb_body
assert 'IOSleep(1)' in wb_body
assert 'flushTimeoutMs' in wb_body and 'doneTimeoutMs' in wb_body
# Each failure path restores the saved WB/CWB state before returning.
for code in range(1, 7):
    assert re.search(r'fail\(%d\)' % code, wb_body), 'missing failure code %d' % code
assert re.search(r'if \(!waitFlush\(flushTimeoutMs, &flushMs\)\)[\s\S]*?restore\(\);[\s\S]*?return fail\(4\);', wb_body)
assert re.search(r'if \(!done\)[\s\S]*?restore\(\);[\s\S]*?return fail\(5\);', wb_body)
assert re.search(r'if \(!restore\(\)\)[\s\S]*?return fail\(6\);', wb_body)
assert 'wr(cwbMux, muxDisabled)' in wb_body
assert 'wr(wbMux, (savedWbMux & ~0xfu) | muxDisabled)' in wb_body
assert 'wr(ctlWbActive, savedWbActive)' in wb_body
assert 'wr(ctlCwbActive, savedCwbActive)' in wb_body
assert 'wr(mdpTopClkCtrl, savedClk)' in wb_body
assert 'for (const auto &r : cfg) wr(r.off, r.value)' in wb_body

# UBWC guards in the shared display snapshot.
assert 'native_marble_dpu_writeback_snapshot' in legacy
assert 'auto captureUbwc=[&]() -> bool' in legacy
assert 'native_marble_dpu_writeback_snapshot(out,bootMapping->getLength(),width,height' in legacy
assert 'uint32_t(video.v_rowBytes)' in legacy
assert 'if(ubwcMask) {' in legacy
assert 'marble_display_snapshot_diag[0] = 3u' not in legacy
assert re.search(r'if\(ubwcMask\) \{[\s\S]*?captureUbwc\(\)[\s\S]*?marble_display_snapshot_diag\[0\] = 7u', legacy)
guard = re.search(
    r'if\(directSlots\[shown\.slot\]\.ubwcActive\) \{[\s\S]*?captureUbwc\(\)[\s\S]*?return;\s*\}\s*'
    r'IOMemoryDescriptor \*source=directSlots\[shown\.slot\]\.memory;', legacy)
assert guard, 'single-layer snapshot must guard UBWC before the linear read'

# A failed writeback must not republish stale boot pixels as valid.
assert 'marble_display_snapshot_diag[8]' in display
assert 'diag == 0u || diag == 1u' in display
assert '__atomic_store_n(&marble_display_snapshot_state[2], 0u, __ATOMIC_RELAXED);' in display

print('PASS: WB_2/CWB_0 offsets, slot bounds, timeout/restore paths and UBWC snapshot guards')
