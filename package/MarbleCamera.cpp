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
#include "QcomRpmh.h"
}
volatile int32_t native_camera_stats[16];

namespace {
constexpr uint64_t kRsc = 0x17a20000, kCmdDb = 0x80860000, kCmdDbSize = 0x20000;
constexpr uint32_t kRscTcs = 0xd00;
constexpr unsigned kOwnedTcs = 2; /* shared with USB/video through the TCS2 lock */
constexpr uint64_t kTlmmGpioBase = 0x0f100000;
constexpr uint64_t kTlmmGpioSize = 0x00100000;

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
    Window camcc, tlmm, cci[2], rsc;
    uint8_t *cmddb;
    QcomRscLayout layout;
    bool mapped, rpmhReady, clocksOn;
    struct marble_camera_power power;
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
int railSet(void *, enum marble_camera_rail rail, bool on)
{
    if (rail == MARBLE_RAIL_CAMERA_W_AVDD || rail == MARBLE_RAIL_CAMERA_W_DVDD) {
        const uint8_t gpio = rail == MARBLE_RAIL_CAMERA_W_AVDD ? 64u : 2u;
        /* gpio mode, no pull, 2 mA, output enable; IO register bit1 = level. */
        wr(cam->tlmm, gpio * 0x1000u + 4u, on ? 2u : 0u);
        wr(cam->tlmm, gpio * 0x1000u, 1u << 9);
        return 0;
    }
    static const char *const names[] = {
        "ldoh4", "ldoj5", "ldoj1", "ldoj2", "ldoj3", "ldoj4", "ldoj6", "ldoj7",
    };
    static const uint32_t mv[] = {1800, 1800, 1000, 1200, 2800, 2800, 2800, 2800};
    if ((unsigned)rail >= sizeof(names) / sizeof(names[0])) return -1;
    if (!rpmhInit()) return -1;
    QcomRpmhResource res = {};
    if (qcom_cmd_db_find(cam->cmddb, kCmdDbSize, names[rail], &res)) {
        IOLog("MarbleCamera: rail %s missing from cmd-db\n", names[rail]);
        return -1;
    }
    if (on) {
        if (!rpmhVote(res.address + 8, 7u) || !rpmhVote(res.address, mv[rail]) ||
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
        update(cam->camcc, rcg + 4u, 0x1fu | (7u << 8) | (3u << 12) | (1u << 20), cfg);
        update(cam->camcc, rcg, kRcgUpdate, kRcgUpdate);
        ok = false;
        for (unsigned i = 0; i < 500; ++i) {
            if (!(rd(cam->camcc, rcg) & kRcgUpdate)) { ok = true; break; }
            IODelay(1);
        }
    }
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
        {CamccPllLVal, 0x3eu | (0x44u << 16) | (0x44u << 24)},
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
    /* PLL0_OUT_EVEN post-divider /2 -> 600 MHz (camcc-sm8450.c). */
    update(cam->camcc, pll + CamccPllMode, 0x3cu << 10, 1u << 10);
    update(cam->camcc, pll + CamccPllUserCtl, 7u, 7u);
    update(cam->camcc, pll + CamccPllMode, kPllOutCtrl, kPllOutCtrl);
    return true;
}
bool cciClocksOn()
{
    if (cam->clocksOn) return true;
    if (!pll0Enable()) return false;
    /* CCI source: PLL0_OUT_EVEN (source 1) / 16 = 37.5 MHz. */
    const uint32_t cfg = (1u << 8) | (2u * 16u - 1u);
    if (!rcgSet(MARBLE_CAMCC_CCI0_SRC, cfg) || !rcgSet(MARBLE_CAMCC_CCI1_SRC, cfg)) return false;
    if (!branchSet(MARBLE_CAMCC_CCI0_BRANCH, true) || !branchSet(MARBLE_CAMCC_CCI1_BRANCH, true))
        return false;
    cam->clocksOn = true;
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
        /* cam_mclk is TLMM function index 5 (pinctrl-sm8450.c), 4 mA, no pull. */
        wr(cam->tlmm, gpio * 0x1000u, (5u << 2) | (1u << 6));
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
void delayUs(void *, unsigned us) { IODelay(us); }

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
    /* CCI0 GPIO110/111, CCI1 GPIO112/113: function cci_i2c=7, pull-up, 2 mA. */
    for (unsigned gpio = 110; gpio <= 113; ++gpio)
        wr(cam->tlmm, gpio * 0x1000u, (7u << 2) | 3u);
    return true;
}

bool start()
{
    if (cam) return true;
    static Camera cameraStorage;
    cam = &cameraStorage;
    if (!mapWindow(cam->camcc, MARBLE_CAMCC_BASE, MARBLE_CAMCC_SIZE) ||
        !mapWindow(cam->tlmm, kTlmmGpioBase, kTlmmGpioSize) ||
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
    IOLog("MarbleCamera: CCI hwver cci0=0x%08x cci1=0x%08x gdsc=0x%08x cci0_cbcr=0x%08x cci1_cbcr=0x%08x\n",
          rd(cam->cci[0], 0u), rd(cam->cci[1], 0u),
          rd(cam->camcc, MARBLE_CAMCC_TITAN_TOP_GDSC + CamccGdscCfg),
          rd(cam->camcc, MARBLE_CAMCC_CCI0_BRANCH),
          rd(cam->camcc, MARBLE_CAMCC_CCI1_BRANCH));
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
        IOLog("MarbleCamera: slot=%u %s cci=%u master=%u addr=0x%02x chip=0x%06x rc=%d nacks=%u timeouts=%u\n",
              slot, marble_camera_sensors[slot].name, route->cci, route->master,
              probe.matched_addr, probe.chip_id, rc, cci->nacks, cci->timeouts);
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
