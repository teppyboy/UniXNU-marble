// SPDX-License-Identifier: BSD-2-Clause-Patent
/*
 * marble (SM7475 / ukee) camera bring-up gate.
 *
 * Opt-in via boot-arg marble-camera=1 (default 0). When enabled it maps the
 * camera MMIO windows, programs CAMCC MCLK/CCI clocks and the titan_top GDSC,
 * drives the vendor PMIC/GPIO rails through RPMh/TCSS and probes the four
 * board sensors over CCI0/CCI1. Frame capture through MarbleCameraCsi is
 * host-tested but not wired to a device node yet; live hardware verification
 * of the register sequences remains pending.
 */
#include <IOKit/IOLib.h>
#include <IOKit/IODeviceMemory.h>
#include <pexpert/pexpert.h>
#include <sys/errno.h>
#include <string.h>
extern "C" {
#include "MarbleCameraRegs.h"
#include "MarbleCameraWiring.h"
#include "MarbleCameraCci.h"
#include "MarbleCameraPower.h"
#include "MarbleCameraPm8008.h"
#include "GeniI2c.h"
#include "QcomRpmh.h"
}
volatile int32_t native_camera_stats[16];

namespace {
constexpr uint64_t kRsc = 0x17a20000, kCmdDb = 0x80860000, kCmdDbSize = 0x20000;
constexpr uint32_t kRscTcs = 0xd00;
constexpr unsigned kOwnedTcs = 2; /* shared with USB/video through the TCS2 lock */
constexpr uint64_t kTlmmGpioBase = 0x0f100000;
constexpr uint64_t kTlmmGpioSize = 0x00100000;
constexpr uint8_t kPm8008EnableGpio = 11;   /* pm8008j_active */
constexpr uint8_t kSe5SclGpio = 206;        /* qupv3_se5_i2c_active */
constexpr uint8_t kSe5SdaGpio = 207;
constexpr uint8_t kQuP5Function = 1;        /* PINGROUP(206/207, qup5, ...) f1 */
constexpr uint8_t kCamMclkFunction = 1;     /* PINGROUP(100..105, cam_mclk, ...) f1 */
constexpr uint8_t kCciI2cFunction = 1;      /* PINGROUP(110..113, cci_i2c, ...) f1 */

struct Window {
    IOMemoryMap *map;
    volatile uint8_t *va;
    uint64_t size;
};
bool mapWindow(Window &w, uint64_t base, uint64_t size)
{
    IODeviceMemory *memory = IODeviceMemory::withRange(base, size);
    w.map = memory ? memory->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;
    if (memory) memory->release();
    w.va = w.map ? reinterpret_cast<volatile uint8_t *>(w.map->getVirtualAddress()) : nullptr;
    w.size = size;
    return w.va != nullptr;
}
void unmap(Window &w) { if (w.map) w.map->release(); w = {}; }
void barrier() { __asm__ volatile("dsb sy" ::: "memory"); }
uint32_t rd(const Window &w, uint32_t at) { return *reinterpret_cast<volatile uint32_t *>(w.va + at); }
void wr(const Window &w, uint32_t at, uint32_t value) { *reinterpret_cast<volatile uint32_t *>(w.va + at) = value; barrier(); }
void update(const Window &w, uint32_t at, uint32_t mask, uint32_t value)
{
    wr(w, at, (rd(w, at) & ~mask) | (value & mask));
}

struct Camera {
    Window camcc, tlmm, gcc, se5, cci[2], rsc;
    uint8_t *cmddb;
    QcomRscLayout layout;
    bool mapped, rpmhReady, clocksOn, se5Ready;
    struct marble_camera_power power;
    struct marble_camera_pm8008 pm8008;
    struct marble_camera_pm8008_io pm8008Io;
    GeniI2c se5Bus;
    struct marble_camera_cci cciDev[2][2];
    struct marble_camera_cci_io cciIo[2];
    struct marble_camera_power_io powerIo;
};
Camera *cam;

/* ---- RPMh PMIC rails (cmd-db names lower-case; live verification pending) ---- */
bool rpmhVote(uint32_t address, uint32_t value)
{
    QcomRpmhWrite writes[16];
    const unsigned n = qcom_rpmh_active_request(&cam->layout, kOwnedTcs, &address, &value, 1, writes, 16);
    if (!n) return false;
    for (unsigned tries = 0; !qcom_rpmh_tcs2_trylock(); ++tries) {
        if (tries >= 200) return false;
        IOSleep(1);
    }
    for (unsigned i = 0; i < n; ++i) wr(cam->rsc, kRscTcs + writes[i].offset, writes[i].value);
    const uint32_t statusOff = kRscTcs + kOwnedTcs * cam->layout.tcs_stride + cam->layout.cmd_data + 4;
    const uint32_t complete = (1u << 8) | (1u << 16);
    bool done = false;
    for (unsigned t = 0; t < 100; ++t) {
        if ((rd(cam->rsc, statusOff) & complete) == complete) { done = true; break; }
        IOSleep(1);
    }
    const unsigned m = qcom_rpmh_finish(&cam->layout, kOwnedTcs, writes, 16);
    for (unsigned i = 0; i < m; ++i) wr(cam->rsc, kRscTcs + writes[i].offset, writes[i].value);
    qcom_rpmh_tcs2_unlock();
    return done;
}
bool rpmhInit()
{
    if (cam->rpmhReady) return true;
    if (!mapWindow(cam->rsc, kRsc, 0x10000)) return false;
    cam->cmddb = static_cast<uint8_t *>(IOMallocData(kCmdDbSize));
    Window dbw = {};
    if (!cam->cmddb || !mapWindow(dbw, kCmdDb, kCmdDbSize)) { unmap(dbw); return false; }
    for (uint32_t i = 0; i < kCmdDbSize; i += 4) {
        const uint32_t word = rd(dbw, i);
        memcpy(cam->cmddb + i, &word, 4);
    }
    unmap(dbw);
    cam->layout = qcom_rsc_layout(rd(cam->rsc, 0));
    cam->rpmhReady = true;
    return true;
}
struct Pm8008Rail {
    enum marble_camera_rail rail;
    enum marble_pm8008_ldo ldo;
    uint32_t mv;
};
/* marble_live.dts pm8008j@d regulator@4000..4600 (L1J..L7J). */
constexpr Pm8008Rail kPm8008Rails[] = {
    {MARBLE_RAIL_L1J, MARBLE_PM8008_LDO_L1J, 1000},
    {MARBLE_RAIL_L2J, MARBLE_PM8008_LDO_L2J, 1200},
    {MARBLE_RAIL_L3J, MARBLE_PM8008_LDO_L3J, 2800},
    {MARBLE_RAIL_L4J, MARBLE_PM8008_LDO_L4J, 2800},
    {MARBLE_RAIL_L5J, MARBLE_PM8008_LDO_L5J, 1800},
    {MARBLE_RAIL_L6J, MARBLE_PM8008_LDO_L6J, 2800},
    {MARBLE_RAIL_L7J, MARBLE_PM8008_LDO_L7J, 2800},
};
int railSet(void *, enum marble_camera_rail rail, bool on)
{
    if (rail == MARBLE_RAIL_CAMERA_W_AVDD || rail == MARBLE_RAIL_CAMERA_W_DVDD) {
        const uint8_t gpio = rail == MARBLE_RAIL_CAMERA_W_AVDD ? 64u : 2u;
        /* gpio mode, no pull, 2 mA, output enable; IO register bit1 = level. */
        wr(cam->tlmm, gpio * 0x1000u + 4u, on ? 2u : 0u);
        wr(cam->tlmm, gpio * 0x1000u, 1u << 9);
        return 0;
    }
    for (const auto &entry : kPm8008Rails) {
        if (entry.rail != rail) continue;
        if (!cam->se5Ready) return -1;
        const int rc = on
            ? marble_camera_pm8008_ldo_enable(&cam->pm8008, entry.ldo, entry.mv)
            : marble_camera_pm8008_ldo_disable(&cam->pm8008, entry.ldo);
        if (rc)
            IOLog("MarbleCamera: pm8008j ldo %u %s rc=%d\n", (unsigned)entry.ldo,
                  on ? "on" : "off", rc);
        return rc;
    }
    /* L4H is the only RPMh-owned camera rail. */
    if (rail != MARBLE_RAIL_L4H) return -1;
    if (!rpmhInit()) return -1;
    QcomRpmhResource res = {};
    if (qcom_cmd_db_find(cam->cmddb, kCmdDbSize, "ldoh4", &res)) {
        IOLog("MarbleCamera: rail ldoh4 missing from cmd-db\n");
        return -1;
    }
    if (on) {
        if (!rpmhVote(res.address + 8, 7u) || !rpmhVote(res.address, 1800u) ||
            !rpmhVote(res.address + 4, 1u))
            return -1;
    } else {
        if (!rpmhVote(res.address + 4, 0u)) return -1;
    }
    return 0;
}

/* ---- CAMCC clocks / GDSC ---- */
enum {
    CamccGdscCfg = 0x4,
    CamccPllMode = 0x00, CamccPllOpmode = 0x04, CamccPllLVal = 0x10, CamccPllAlpha = 0x14,
    CamccPllUserCtl = 0x18, CamccPllUserCtlU = 0x1c, CamccPllConfigCtl = 0x20,
    CamccPllConfigCtlU = 0x24, CamccPllConfigCtlU1 = 0x28, CamccPllTestCtl = 0x2c,
    CamccPllTestCtlU = 0x30, CamccPllTestCtlU1 = 0x34, CamccPllTestCtlU2 = 0x38,
};
constexpr uint32_t kPllOutCtrl = 1u << 0, kPllResetN = 1u << 2, kPllLockDet = 1u << 31;
constexpr uint32_t kGdscSwCollapse = 1u << 0, kGdscRetain = 1u << 11;
constexpr uint32_t kGdscWaitMask = (0xfu << 20) | (0xfu << 16) | (0xfu << 12);
constexpr uint32_t kGdscPowerUp = 1u << 16, kGdscPowerDown = 1u << 15;
constexpr uint32_t kRcgRootEn = 1u << 1, kRcgRootOff = 1u << 31, kRcgUpdate = 1u << 0;
constexpr uint32_t kBranchEnable = 1u << 0, kBranchOff = 1u << 31;

bool camccGdscSet(bool on)
{
    const uint32_t gdscr = MARBLE_CAMCC_TITAN_TOP_GDSC;
    if (on) {
        /* Linux gdsc_init: software collapse, wait fields 2/2/15, GDSC clock branch. */
        update(cam->camcc, gdscr, 0x00fff006u, 0x0022f000u);
        update(cam->camcc, MARBLE_CAMCC_GDSC_CLK_BRANCH, 1u, 1u);
        update(cam->camcc, gdscr, kGdscSwCollapse, 0u);
        bool done = false;
        for (unsigned i = 0; i < 2000; ++i) {
            if (rd(cam->camcc, gdscr + CamccGdscCfg) & kGdscPowerUp) { done = true; break; }
            IODelay(1);
        }
        if (done) update(cam->camcc, gdscr, kGdscRetain, kGdscRetain);
        return done;
    }
    update(cam->camcc, gdscr, kGdscSwCollapse, kGdscSwCollapse);
    for (unsigned i = 0; i < 2000; ++i) {
        if (rd(cam->camcc, gdscr + CamccGdscCfg) & kGdscPowerDown) return true;
        IODelay(1);
    }
    return (rd(cam->camcc, gdscr + CamccGdscCfg) & kGdscPowerDown) != 0;
}
bool rcgSet(uint32_t rcg, uint32_t cfg)
{
    update(cam->camcc, rcg, kRcgRootEn, kRcgRootEn);
    bool ok = false;
    for (unsigned i = 0; i < 500; ++i) {
        if (!(rd(cam->camcc, rcg) & kRcgRootOff)) { ok = true; break; }
        IODelay(1);
    }
    if (ok) {
        update(cam->camcc, rcg + 4u, 0xffu | (7u << 8) | (3u << 12) | (1u << 20), cfg);
        update(cam->camcc, rcg, kRcgUpdate, kRcgUpdate);
        ok = false;
        for (unsigned i = 0; i < 500; ++i) {
            if (!(rd(cam->camcc, rcg) & kRcgUpdate)) { ok = true; break; }
            IODelay(1);
        }
    }
    if (!ok)
        update(cam->camcc, rcg, kRcgRootEn, 0u);
    return ok;
}
bool branchSet(uint32_t cbcr, bool on)
{
    update(cam->camcc, cbcr, kBranchEnable, on ? kBranchEnable : 0u);
    for (unsigned i = 0; i < 500; ++i) {
        if (((rd(cam->camcc, cbcr) & kBranchOff) != 0) != on) return true;
        IODelay(1);
    }
    return false;
}
bool pll0Enable()
{
    const uint32_t pll = 0u;
    const struct { uint32_t off, value; } writes[] = {
        {CamccPllLVal, 0x3eu | (0x44u << 16)},
        {CamccPllAlpha, 0x8000u},
        {CamccPllConfigCtl, 0x20485699u},
        {CamccPllConfigCtlU, 0x00182261u},
        {CamccPllConfigCtlU1, 0x82aa299cu},
        {CamccPllUserCtl, 0x00008400u},
        {CamccPllUserCtlU, 0x00000005u},
        {CamccPllTestCtl, 0x00000000u},
        {CamccPllTestCtlU, 0x00000003u},
        {CamccPllTestCtlU1, 0x00009000u},
        {CamccPllTestCtlU2, 0x00000034u},
    };
    for (const auto &w : writes) wr(cam->camcc, pll + w.off, w.value);
    update(cam->camcc, pll + CamccPllMode, kPllOutCtrl, 0u);
    wr(cam->camcc, pll + CamccPllOpmode, 0u);
    update(cam->camcc, pll + CamccPllMode, kPllResetN, kPllResetN);
    wr(cam->camcc, pll + CamccPllOpmode, 1u);
    bool locked = false;
    for (unsigned i = 0; i < 1500; ++i) {
        if (rd(cam->camcc, pll + CamccPllMode) & kPllLockDet) { locked = true; break; }
        IODelay(1);
    }
    if (!locked) return false;
    /* PLL0_OUT_EVEN post-divider /2 -> 600 MHz lives in USER_CTL bits 13:10. */
    update(cam->camcc, pll + CamccPllUserCtl, 0x3cu << 10, 1u << 10);
    update(cam->camcc, pll + CamccPllUserCtl, 7u, 7u);
    update(cam->camcc, pll + CamccPllMode, kPllOutCtrl, kPllOutCtrl);
    return true;
}
bool ahbClocksOn()
{
    /* GCC camera AHB/AXI branches: critical clocks the boot loader leaves on. */
    update(cam->gcc, MARBLE_GCC_CAMERA_AHB_CLK, 1u, 1u);
    update(cam->gcc, MARBLE_GCC_CAMERA_HF_AXI_CLK, 1u, 1u);
    update(cam->gcc, MARBLE_GCC_CAMERA_SF_AXI_CLK, 1u, 1u);
    update(cam->gcc, MARBLE_GCC_CAMERA_XO_CLK, 1u, 1u);
    IODelay(10);
    /* CPAS AHB source TCXO/1 = 19.2 MHz feeds cam_cc_cpas_ahb_clk and core AHB. */
    if (!rcgSet(MARBLE_CAMCC_SLOW_AHB_SRC, 1u)) return false;
    if (!branchSet(MARBLE_CAMCC_CPAS_AHB_BRANCH, true)) return false;
    /* core AHB is BRANCH_HALT_DELAY: no halt bit, enable and settle. */
    update(cam->camcc, MARBLE_CAMCC_CORE_AHB_BRANCH, 1u, 1u);
    IODelay(1);
    /* CAMNOC AXI source PLL0_OUT_EVEN/2 = 300 MHz. */
    if (!rcgSet(MARBLE_CAMCC_CAMNOC_AXI_SRC, (2u << 8) | 3u)) return false;
    if (!branchSet(MARBLE_CAMCC_CAMNOC_AXI_BRANCH, true)) return false;
    return true;
}
bool cciClocksOn()
{
    if (cam->clocksOn) return true;
    if (!pll0Enable()) return false;
    if (!ahbClocksOn()) return false;
    /* CCI source: PLL0_OUT_EVEN (parent cfg 2, camcc parent map 0) / 16 = 37.5 MHz. */
    const uint32_t cfg = (2u << 8) | (2u * 16u - 1u);
    if (!rcgSet(MARBLE_CAMCC_CCI0_SRC, cfg) || !rcgSet(MARBLE_CAMCC_CCI1_SRC, cfg)) return false;
    if (!branchSet(MARBLE_CAMCC_CCI0_BRANCH, true) || !branchSet(MARBLE_CAMCC_CCI1_BRANCH, true))
        return false;
    cam->clocksOn = true;
    return true;
}
bool cciResetAll()
{
    for (unsigned master = 0; master < 2; ++master) {
        wr(cam->cci[master], MARBLE_CCI_RESET_CMD, MARBLE_CCI_RESET_ALL);
        bool done = false;
        for (unsigned i = 0; i < 1000; ++i) {
            if (rd(cam->cci[master], MARBLE_CCI_IRQ_STATUS_0) & MARBLE_CCI_RST_DONE_ACK) {
                done = true;
                break;
            }
            IODelay(100);
        }
        wr(cam->cci[master], MARBLE_CCI_IRQ_CLEAR_0, MARBLE_CCI_RST_DONE_ACK);
        wr(cam->cci[master], MARBLE_CCI_IRQ_CLEAR_GLOBAL, 1u);
        if (!done) return false;
    }
    return true;
}

/* ---- PM8008J camera PMIC over qupv3_se5_i2c ---- */
uint32_t se5Read(void *, uint32_t reg) { return rd(cam->se5, reg); }
void se5Write(void *, uint32_t reg, uint32_t value) { wr(cam->se5, reg, value); }
void se5Delay(unsigned us)
{
    if (us >= 1000u) IOSleep((us + 999u) / 1000u);
    else IODelay(us);
}
int se5Transaction()
{
    for (unsigned phase = 0; phase < 3; ++phase) {
        for (unsigned tick = 0; tick < 2500; ++tick) {
            const int result = geni_i2c_poll(&cam->se5Bus);
            if (result == GeniDone) return 0;
            if (result == GeniFailed) {
                IOLog("MarbleCamera: SE5 I2C failed addr=0x%02x err=%d status=0x%x\n",
                      cam->se5Bus.address, cam->se5Bus.error, cam->se5Bus.error_status);
                geni_i2c_recover(&cam->se5Bus, se5Delay);
                return -1;
            }
            IODelay(10);
        }
        if (geni_i2c_busy(&cam->se5Bus) && geni_i2c_timeout(&cam->se5Bus) == GeniFailed) break;
    }
    geni_i2c_recover(&cam->se5Bus, se5Delay);
    return -1;
}
int pm8008Write(void *, uint8_t addr, uint16_t reg, const uint8_t *data, uint8_t len)
{
    if (!cam->se5Ready || len == 0u || len > 4u) return -1;
    uint8_t bytes[6] = {(uint8_t)(reg >> 8), (uint8_t)(reg & 0xffu), 0, 0, 0, 0};
    for (uint8_t i = 0; i < len; ++i) bytes[2u + i] = data[i];
    cam->se5Bus.address = addr;
    if (geni_i2c_start_write_bytes(&cam->se5Bus, bytes, len + 2u)) return -1;
    return se5Transaction();
}
int pm8008Read(void *, uint8_t addr, uint16_t reg, uint8_t *data, uint8_t len)
{
    if (!cam->se5Ready || len == 0u || len > 4u) return -1;
    const uint8_t command[2] = {(uint8_t)(reg >> 8), (uint8_t)(reg & 0xffu)};
    cam->se5Bus.address = addr;
    if (geni_i2c_start_read_bytes(&cam->se5Bus, command, 2u, len)) return -1;
    const int rc = se5Transaction();
    if (rc) return rc;
    for (uint8_t i = 0; i < len; ++i) data[i] = (uint8_t)(cam->se5Bus.rx >> (8u * i));
    return 0;
}
void pm8008Delay(void *, unsigned us) { se5Delay(us); }
bool pm8008Init()
{
    /* pm8008j_active: TLMM GPIO11 output high, then wait for internal I2C boot. */
    wr(cam->tlmm, kPm8008EnableGpio * 0x1000u, 1u << 9);
    wr(cam->tlmm, kPm8008EnableGpio * 0x1000u + 4u, 2u);
    IOSleep(5);
    if (!cam->se5Ready) {
        if (!mapWindow(cam->se5, MARBLE_SE5_BASE, MARBLE_SE5_SIZE)) return false;
        /* SE5 clocks (same GCC vote MarbleUsb programs). Preserve firmware
         * pinmux on GPIO206/207 when already muxed; only program qup5 (f1)
         * if a pin is still left in plain GPIO mode. */
        update(cam->gcc, MARBLE_GCC_QUPV3_SE5_CLOCKS,
               (1u << 15) | (1u << 9) | (1u << 8) | (1u << 7) | (1u << 6),
               (1u << 15) | (1u << 9) | (1u << 8) | (1u << 7) | (1u << 6));
        const uint32_t sclCfg = rd(cam->tlmm, kSe5SclGpio * 0x1000u);
        const uint32_t sdaCfg = rd(cam->tlmm, kSe5SdaGpio * 0x1000u);
        const uint32_t sclIo = rd(cam->tlmm, kSe5SclGpio * 0x1000u + 4u);
        const uint32_t sdaIo = rd(cam->tlmm, kSe5SdaGpio * 0x1000u + 4u);
        IOLog("MarbleCamera: SE5 pre-mux gpio206=0x%x/%u gpio207=0x%x/%u gpio11=0x%x/%u\n",
              sclCfg, sclIo & 1u, sdaCfg, sdaIo & 1u,
              rd(cam->tlmm, kPm8008EnableGpio * 0x1000u),
              rd(cam->tlmm, kPm8008EnableGpio * 0x1000u + 4u) & 1u);
        if (((sclCfg >> 2) & 0xfu) == 0u)
            wr(cam->tlmm, kSe5SclGpio * 0x1000u, ((uint32_t)kQuP5Function << 2) | 3u);
        if (((sdaCfg >> 2) & 0xfu) == 0u)
            wr(cam->tlmm, kSe5SdaGpio * 0x1000u, ((uint32_t)kQuP5Function << 2) | 3u);
        GeniIo io = {se5Read, se5Write, nullptr};
        uint32_t config = 0;
        if (geni_i2c_prepare(&cam->se5Bus, &io, MARBLE_PM8008_ADDR_LDO, &config) != 0) {
            IOLog("MarbleCamera: SE5 I2C prepare failed (config=0x%06x)\n", config);
            return false;
        }
        cam->se5Ready = true;
    }
    cam->pm8008Io = {nullptr, pm8008Write, pm8008Read, pm8008Delay};
    marble_camera_pm8008_init(&cam->pm8008, &cam->pm8008Io);
    static const uint8_t probeAddrs[] = {0x4fu, 0x08u, 0x0cu};
    for (uint8_t addr : probeAddrs) {
        uint8_t b = 0;
        const uint16_t reg = addr == 0x4fu ? 0x0800u : MARBLE_PM8008_REG_REVID;
        const uint8_t cmdLen = addr == 0x4fu ? 1u : 2u;
        const uint8_t cmd[2] = {addr == 0x4fu ? (uint8_t)0x08u : (uint8_t)(reg >> 8),
                                (uint8_t)(reg & 0xffu)};
        cam->se5Bus.address = addr;
        int rc = geni_i2c_start_read_bytes(&cam->se5Bus, cmd, cmdLen, 1u);
        if (!rc) rc = se5Transaction();
        if (!rc) b = (uint8_t)(cam->se5Bus.rx & 0xffu);
        IOLog("MarbleCamera: SE5 probe addr=0x%02x rc=%d val=0x%02x\n", addr, rc, b);
    }
    return true;
}
int mclkSet(void *, uint8_t index, uint32_t hz, bool on)
{
    if (hz != 19200000u) return -1;
    uint32_t src = 0, branch = 0;
    switch (index) {
    case 0: src = MARBLE_CAMCC_MCLK0_SRC; branch = MARBLE_CAMCC_MCLK0_BRANCH; break;
    case 1: src = MARBLE_CAMCC_MCLK1_SRC; branch = MARBLE_CAMCC_MCLK1_BRANCH; break;
    case 2: src = MARBLE_CAMCC_MCLK2_SRC; branch = MARBLE_CAMCC_MCLK2_BRANCH; break;
    case 5: src = MARBLE_CAMCC_MCLK5_SRC; branch = MARBLE_CAMCC_MCLK5_BRANCH; break;
    default: return -1;
    }
    if (on) {
        /* MCLK source = TCXO 19.2 MHz, divider 1. */
        if (!rcgSet(src, 1u)) return -1;
        if (!branchSet(branch, true)) return -1;
    } else {
        (void)branchSet(branch, false);
    }
    return 0;
}
int gdscSet(void *, bool on) { return camccGdscSet(on) ? 0 : -1; }
int pinmuxSet(void *, uint8_t gpio, uint8_t function)
{
    if (gpio > 209u) return -1;
    if (function == 1u) {
        /* cam_mclk is TLMM PINGROUP f1 (pinctrl-sm8450.c), 4 mA, no pull. */
        wr(cam->tlmm, gpio * 0x1000u, ((uint32_t)kCamMclkFunction << 2) | (1u << 6));
    } else {
        /* gpio mode, no pull, 2 mA, output enabled. */
        wr(cam->tlmm, gpio * 0x1000u, 1u << 9);
    }
    return 0;
}
int gpioSet(void *, uint8_t gpio, bool high)
{
    if (gpio > 209u) return -1;
    wr(cam->tlmm, gpio * 0x1000u + 4u, high ? 2u : 0u);
    return 0;
}
void delayUs(void *, unsigned us)
{
    if (us >= 1000u) IOSleep((us + 999u) / 1000u);
    else IODelay(us);
}

/* ---- CCI ops ---- */
uint32_t cciRead(void *ctx, uint32_t reg)
{
    const unsigned master = static_cast<unsigned>(reinterpret_cast<uintptr_t>(ctx));
    return rd(cam->cci[master], reg);
}
void cciWrite(void *ctx, uint32_t reg, uint32_t value)
{
    const unsigned master = static_cast<unsigned>(reinterpret_cast<uintptr_t>(ctx));
    wr(cam->cci[master], reg, value);
}
void cciDelay(void *, unsigned us) { IODelay(us); }

bool cciPins()
{
    /* marble_live.dts:
     *   cam_cci0 m0_active (cci0_active): GPIO110/111, cci_i2c f1, pull-up, 2 mA
     *   cam_cci0 m1_active (cci1_active): GPIO112/113, cci_i2c f1, pull-up, 4 mA
     *   cam_cci1 m0_active (cci2_active): GPIO114/115, cci_i2c f1, pull-up, 2 mA */
    for (unsigned gpio = 110; gpio <= 111; ++gpio)
        wr(cam->tlmm, gpio * 0x1000u, ((uint32_t)kCciI2cFunction << 2) | 3u);
    for (unsigned gpio = 112; gpio <= 113; ++gpio)
        wr(cam->tlmm, gpio * 0x1000u, ((uint32_t)kCciI2cFunction << 2) | (1u << 6) | 3u);
    for (unsigned gpio = 114; gpio <= 115; ++gpio)
        wr(cam->tlmm, gpio * 0x1000u, ((uint32_t)kCciI2cFunction << 2) | 3u);
    return true;
}

bool start()
{
    if (cam) return true;
    static Camera cameraStorage;
    cam = &cameraStorage;
    if (!mapWindow(cam->camcc, MARBLE_CAMCC_BASE, MARBLE_CAMCC_SIZE) ||
        !mapWindow(cam->tlmm, kTlmmGpioBase, kTlmmGpioSize) ||
        !mapWindow(cam->gcc, MARBLE_GCC_BASE, MARBLE_GCC_SIZE) ||
        !mapWindow(cam->cci[0], MARBLE_CCI_BASE(0), 0x1000u) ||
        !mapWindow(cam->cci[1], MARBLE_CCI_BASE(1), 0x1000u)) {
        IOLog("MarbleCamera: MMIO map failed\n");
        cam = nullptr;
        return false;
    }
    cam->mapped = true;
    cam->powerIo = {nullptr, gdscSet, railSet, mclkSet, pinmuxSet, gpioSet, delayUs};
    marble_camera_power_init(&cam->power, &cam->powerIo);
    cam->cciIo[0] = {reinterpret_cast<void *>(0), cciRead, cciWrite, cciDelay};
    cam->cciIo[1] = {reinterpret_cast<void *>(1), cciRead, cciWrite, cciDelay};
    cciPins();
    if (!camccGdscSet(true)) {
        IOLog("MarbleCamera: titan_top GDSC enable failed\n");
        cam = nullptr;
        return false;
    }
    if (!cciClocksOn()) {
        IOLog("MarbleCamera: CAMCC CCI clock/PLL setup failed\n");
        cam = nullptr;
        return false;
    }
    const bool resetOk = cciResetAll();
    const bool pmOk = pm8008Init();
    IOLog("MarbleCamera: CCI hwver cci0=0x%08x cci1=0x%08x gdsc=0x%08x cci0_cbcr=0x%08x cci1_cbcr=0x%08x cpas_cbcr=0x%08x core_cbcr=0x%08x slow_src=0x%08x reset=%d pm8008=%d\n",
          rd(cam->cci[0], 0u), rd(cam->cci[1], 0u),
          rd(cam->camcc, MARBLE_CAMCC_TITAN_TOP_GDSC + CamccGdscCfg),
          rd(cam->camcc, MARBLE_CAMCC_CCI0_BRANCH),
          rd(cam->camcc, MARBLE_CAMCC_CCI1_BRANCH),
          rd(cam->camcc, MARBLE_CAMCC_CPAS_AHB_BRANCH),
          rd(cam->camcc, MARBLE_CAMCC_CORE_AHB_BRANCH),
          rd(cam->camcc, MARBLE_CAMCC_SLOW_AHB_SRC),
          resetOk ? 1 : 0, pmOk ? 1 : 0);
    if (!pmOk) IOLog("MarbleCamera: pm8008j bus unavailable; camera LDOs will fail\n");
    return true;
}

void probeAll()
{
    for (uint8_t slot = 0; slot < 4; ++slot) {
        const int powerRc = marble_camera_power_on(&cam->power, slot);
        if (powerRc) {
            IOLog("MarbleCamera: slot=%u power rc=%d\n", slot, powerRc);
            native_camera_stats[slot] = powerRc;
            continue;
        }
        const struct MarbleCameraRoute *route = &marble_camera_routes[slot];
        if (route->cci > 1u || route->master > 1u) {
            IOLog("MarbleCamera: slot=%u invalid route cci=%u master=%u\n",
                  slot, route->cci, route->master);
            (void)marble_camera_power_off(&cam->power, slot);
            continue;
        }
        struct marble_camera_cci *cci = &cam->cciDev[route->cci][route->master];
        const int initRc = marble_camera_cci_init(cci, &cam->cciIo[route->cci], route->master);
        if (initRc != MARBLE_CCI_OK) {
            IOLog("MarbleCamera: slot=%u cci=%u master=%u init rc=%d\n",
                  slot, route->cci, route->master, initRc);
            native_camera_stats[slot] = initRc;
            (void)marble_camera_power_off(&cam->power, slot);
            continue;
        }
        struct marble_camera_probe probe;
        marble_camera_probe_start(&probe, cci, &marble_camera_sensors[slot]);
        const int rc = marble_camera_probe_run(&probe);
        native_camera_stats[slot] = rc == 1 ? (int32_t)probe.chip_id : rc;
        native_camera_stats[8 + slot] = rc == 1 ? (int32_t)probe.matched_addr : 0;
        IOLog("MarbleCamera: slot=%u %s cci=%u master=%u addr=0x%02x chip=0x%06x rc=%d nacks=%u timeouts=%u irq=0x%08x\n",
              slot, marble_camera_sensors[slot].name, route->cci, route->master,
              probe.matched_addr, probe.chip_id, rc, cci->nacks, cci->timeouts,
              rd(cam->cci[route->cci], MARBLE_CCI_IRQ_STATUS_0));
        if (rc != 1) {
            const uint32_t mclkSrc = route->mclk == 0u ? MARBLE_CAMCC_MCLK0_SRC
                                   : route->mclk == 1u ? MARBLE_CAMCC_MCLK1_SRC
                                   : route->mclk == 2u ? MARBLE_CAMCC_MCLK2_SRC
                                                       : MARBLE_CAMCC_MCLK5_SRC;
            IOLog("MarbleCamera: slot=%u gpio cci0=%u/%u cci1=%u/%u cci2=%u/%u w=%u/%u rst=%u mclk_cbcr=0x%08x mclk_cmd=0x%08x mclk_cfg=0x%08x\n",
                  slot,
                  rd(cam->tlmm, 110u * 0x1000u + 4u) & 1u, rd(cam->tlmm, 111u * 0x1000u + 4u) & 1u,
                  rd(cam->tlmm, 112u * 0x1000u + 4u) & 1u, rd(cam->tlmm, 113u * 0x1000u + 4u) & 1u,
                  rd(cam->tlmm, 114u * 0x1000u + 4u) & 1u, rd(cam->tlmm, 115u * 0x1000u + 4u) & 1u,
                  rd(cam->tlmm, 64u * 0x1000u + 4u) & 1u, rd(cam->tlmm, 2u * 0x1000u + 4u) & 1u,
                  rd(cam->tlmm, (uint32_t)route->reset_gpio * 0x1000u + 4u) & 1u,
                  rd(cam->camcc, route->mclk == 0u ? MARBLE_CAMCC_MCLK0_BRANCH
                               : route->mclk == 1u ? MARBLE_CAMCC_MCLK1_BRANCH
                               : route->mclk == 2u ? MARBLE_CAMCC_MCLK2_BRANCH
                                                   : MARBLE_CAMCC_MCLK5_BRANCH),
                  rd(cam->camcc, mclkSrc), rd(cam->camcc, mclkSrc + 4u));
            IOLog("MarbleCamera: slot=%u cfg mclk%u(g%u)=0x%x/%u rst(g%u)=0x%x/%u cci_scl(g%u)=0x%x cci_sda(g%u)=0x%x w64=0x%x/%u w2=0x%x/%u\n",
                  slot, route->mclk, route->mclk_gpio,
                  rd(cam->tlmm, (uint32_t)route->mclk_gpio * 0x1000u),
                  rd(cam->tlmm, (uint32_t)route->mclk_gpio * 0x1000u + 4u) & 3u,
                  route->reset_gpio,
                  rd(cam->tlmm, (uint32_t)route->reset_gpio * 0x1000u),
                  rd(cam->tlmm, (uint32_t)route->reset_gpio * 0x1000u + 4u) & 3u,
                  route->cci ? 114u : (route->master ? 112u : 110u),
                  rd(cam->tlmm, (route->cci ? 114u : (route->master ? 112u : 110u)) * 0x1000u),
                  route->cci ? 115u : (route->master ? 113u : 111u),
                  rd(cam->tlmm, (route->cci ? 115u : (route->master ? 113u : 111u)) * 0x1000u),
                  rd(cam->tlmm, 64u * 0x1000u), rd(cam->tlmm, 64u * 0x1000u + 4u) & 3u,
                  rd(cam->tlmm, 2u * 0x1000u), rd(cam->tlmm, 2u * 0x1000u + 4u) & 3u);
            if (cam->se5Ready) {
                for (const auto &entry : kPm8008Rails) {
                    const uint16_t base = (uint16_t)MARBLE_PM8008_LDO_BASE((unsigned)entry.ldo);
                    uint8_t st = 0, en = 0, vval = 0, vset[2] = {0, 0};
                    (void)pm8008Read(nullptr, MARBLE_PM8008_ADDR_LDO, (uint16_t)(base + MARBLE_PM8008_LDO_STATUS1), &st, 1u);
                    (void)pm8008Read(nullptr, MARBLE_PM8008_ADDR_LDO, (uint16_t)(base + MARBLE_PM8008_LDO_VSET), vset, 2u);
                    (void)pm8008Read(nullptr, MARBLE_PM8008_ADDR_LDO, (uint16_t)(base + 0x42u), &vval, 1u);
                    (void)pm8008Read(nullptr, MARBLE_PM8008_ADDR_LDO, (uint16_t)(base + MARBLE_PM8008_LDO_ENABLE), &en, 1u);
                    IOLog("MarbleCamera: slot=%u pm8008 L%uJ st=0x%02x en=0x%02x vset=%umv valid=0x%02x sw_on=%u\n",
                          slot, (unsigned)entry.ldo + 1u, st, en,
                          (unsigned)vset[0] | ((unsigned)vset[1] << 8), vval,
                          marble_camera_pm8008_ldo_is_on(&cam->pm8008, entry.ldo) ? 1u : 0u);
                }
            }
            if (cci->timeouts == 0u) {
                const uint32_t n0 = cci->nacks, t0 = cci->timeouts;
                const uint8_t rb = marble_camera_sensors[slot].chip_reg_bytes;
                for (uint8_t addr = 0x08u; addr <= 0x77u; ++addr) {
                    uint8_t id = 0;
                    if (marble_camera_cci_read(cci, addr, 0x0000u, rb, &id, 1u) == MARBLE_CCI_OK)
                        IOLog("MarbleCamera: slot=%u scan ACK addr=0x%02x reg0=0x%02x\n", slot, addr, id);
                }
                IOLog("MarbleCamera: slot=%u scan done +nacks=%u +timeouts=%u\n",
                      slot, cci->nacks - n0, cci->timeouts - t0);
            }
        }
        (void)marble_camera_power_off(&cam->power, slot);
    }
}
} // namespace

extern "C" void native_marble_camera_start(void);
extern "C" void native_marble_camera_start(void)
{
    unsigned enabled = 0;
    PE_parse_boot_argn("marble-camera", &enabled, sizeof(enabled));
    if (enabled != 1u) return;
    if (!start()) {
        IOLog("MarbleCamera: start failed\n");
        return;
    }
    IOLog("MarbleCamera: probing four slots\n");
    probeAll();
}
