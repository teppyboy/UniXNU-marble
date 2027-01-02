// SPDX-License-Identifier: MIT
#pragma once
#include <stdint.h>
namespace MarbleDisplay {
constexpr unsigned layers = 4;
constexpr unsigned slots = 3 * layers; // shown, parked and incoming
constexpr unsigned flushMask = 0x7u | (1u<<18) | (1u<<6) | (1u<<17); // VIG0..3, LM0, CTL
constexpr unsigned keys = 3 * layers;  // shown, armed and reserved
constexpr unsigned slotMask = 0xfff;   // DPU mappings use aligned 4 KiB pages
// DPU SMMU slots: direct scanout slots, HUD overlay and WB_2 writeback target.
constexpr unsigned hudSlot = slots;
constexpr unsigned wbSlot = slots + 1;
constexpr unsigned mapSlots = slots + 2;
constexpr unsigned mapSlotTables = (32u << 20) >> 21; // one L3 table per 2 MiB of a 32 MiB slot
constexpr unsigned mapTablePages = 128u + mapSlots * mapSlotTables;
static_assert(slots <= slotMask, "DPU slot index");
static_assert(mapTablePages <= 512u, "DPU L1 table overflow");

// DPU 8.x writeback (WB_2 + CWB_0) register map. Offsets are relative to the
// MDSS base mapped by MarbleScanout (0xae00000); upstream Linux
// dpu_8_1_sm8450.h catalog offsets are relative to the MDP base (0xae01000),
// so they are 0x1000 lower here. WB_2=0x65000, PINGPONG_CWB_0=0x65800,
// PINGPONG_CWB_1=0x65c00 and MERGE_3D_3=0x65f00 in that catalog.
namespace Wb2 {
constexpr uint32_t ctl = 0x16000;
constexpr uint32_t ctlFlush = ctl + 0x018;
constexpr uint32_t ctlWbActive = ctl + 0x0ec;
constexpr uint32_t ctlCwbActive = ctl + 0x0f0;
constexpr uint32_t ctlWbFlush = ctl + 0x108;
constexpr uint32_t ctlCwbFlush = ctl + 0x10c;
constexpr uint32_t mdpTopIntrEn = 0x1000 + 0x010;
constexpr uint32_t mdpTopIntrStatus = 0x1000 + 0x014;
constexpr uint32_t mdpTopIntrClear = 0x1000 + 0x018;
constexpr uint32_t mdpTopClkCtrl = 0x1000 + 0x2bc; // DPU_CLK_CTRL_WB2 bit 16
constexpr uint32_t wb = 0x66000; // WB_2, upstream 0x65000 + 0x1000
// CWB_0 mux sits 0x200 after PINGPONG_CWB_0, matching SM8650's
// pingpong_cwb_0 0x66000 / cwb_0 0x66200 layout.
constexpr uint32_t cwb = 0x66a00;
constexpr uint32_t wbDstFormat = wb + 0x000;
constexpr uint32_t wbDstOpMode = wb + 0x004;
constexpr uint32_t wbDstPackPattern = wb + 0x008;
constexpr uint32_t wbDst0Addr = wb + 0x00c;
constexpr uint32_t wbDst1Addr = wb + 0x010;
constexpr uint32_t wbDst2Addr = wb + 0x014;
constexpr uint32_t wbDst3Addr = wb + 0x018;
constexpr uint32_t wbDstYstride0 = wb + 0x01c;
constexpr uint32_t wbDstYstride1 = wb + 0x020;
constexpr uint32_t wbDstWriteConfig = wb + 0x048;
constexpr uint32_t wbOutSize = wb + 0x074;
constexpr uint32_t wbAlphaXValue = wb + 0x078;
constexpr uint32_t wbUbwcStaticCtrl = wb + 0x144;
constexpr uint32_t wbMux = wb + 0x150;
constexpr uint32_t wbCropCtrl = wb + 0x154;
constexpr uint32_t wbCropOffset = wb + 0x158;
constexpr uint32_t wbDstAddrSwStatus = wb + 0x2b0;
constexpr uint32_t wbOutImageSize = wb + 0x2c0;
constexpr uint32_t wbOutXy = wb + 0x2c4;
constexpr uint32_t cwbMux = cwb + 0x000;
constexpr uint32_t cwbMode = cwb + 0x004;

// DPU enum dpu_wb: WB_0=1, WB_1=2, WB_2=3; enum dpu_cwb: CWB_0=1.
constexpr uint32_t wb2ActiveBit = 1u << 2;
constexpr uint32_t cwb0ActiveBit = 1u << 0;
constexpr uint32_t wb2FlushBit = 1u << 2;
constexpr uint32_t cwb0FlushBit = 1u << 0;
constexpr uint32_t ctlWbFlushBit = 1u << 16;  // WB_IDX
constexpr uint32_t ctlFlushMaskCtl = 1u << 17; // CTL_FLUSH_MASK_CTL
constexpr uint32_t ctlCwbFlushBit = 1u << 28; // CWB_IDX
constexpr uint32_t wbDoneBit = 1u << 4;       // MDP_SSPP_TOP0_INTR WB_DONE
constexpr uint32_t wbMuxCwb0 = 0x0du;         // dpu_hw_wb_bind_pingpong_blk
constexpr uint32_t muxDisabled = 0x0fu;
constexpr uint32_t cwbInputLmOut = 0u;        // INPUT_MODE_LM_OUT
constexpr uint32_t wb2ClockForceBit = 1u << 16;
// Linear ARGB8888 (memory B,G,R,A): bpc 8x4, alpha enable, bpp 4,
// unpack_count 4, unpack tight; pack pattern C3_ALPHA,C2_R,C0_G,C1_B.
constexpr uint32_t formatLinearArgb8888 = 0x237ffu;
constexpr uint32_t packPatternArgb8888 = 0x03020001u;
constexpr uint32_t alphaX = 0xffu;
constexpr uint32_t flushTimeoutMs = 50u;
constexpr uint32_t doneTimeoutMs = 50u;

inline bool geometryValid(uint32_t width, uint32_t height, uint32_t rowBytes,
                          uint64_t capacity, uint64_t slotBytes) {
    if (!width || !height || width > 4096u || height > 8192u) return false;
    if (rowBytes < uint64_t(width) * 4u || rowBytes > 0xffffu || (rowBytes & 3u)) return false;
    const uint64_t bytes = uint64_t(rowBytes) * height;
    return bytes && bytes <= capacity && bytes <= slotBytes;
}
} // namespace Wb2
}
