// SPDX-License-Identifier: BSD-2-Clause-Patent
// Hardware-composited DMA0 performance and power overlay for SM7475 (marble).
// Controlled by boot-arg marble-hud=1 (optional marble-hud-x / marble-hud-y).
#include <IOKit/IOLib.h>
#include <IOKit/IOBufferMemoryDescriptor.h>
#include <kern/clock.h>
#include <kern/task.h>
#include <kern/thread.h>
#include <pexpert/pexpert.h>
#include <string.h>
#include "MarbleDisplaySlots.h"

extern "C" {
bool native_marble_hud_dpu_ready(void);
volatile uint32_t *native_marble_hud_mdp(void);
uint32_t native_marble_hud_dpu_map(const uint64_t *pages, unsigned count);
uint32_t native_marble_hud_dpu_fsr(void);
bool native_gop_direct_begin(void);
void native_gop_direct_end(void);
bool native_gop_scanout_is_parked(void);
unsigned native_legacy_refresh_hz(void);
uint64_t native_marble_vblank_count(void);

extern volatile int32_t native_battery_stats[16];
extern volatile int32_t native_charger_stats[16];
extern volatile uint32_t marble_display_transfers;
extern volatile uint32_t native_legacy_direct[14];
extern volatile uint32_t native_legacy_hud_pacing[6];
extern volatile uint32_t native_adreno_method_stats[22][4];
extern volatile uint32_t marble_cpu_dvfs_diag[16];
extern volatile uint32_t marble_cpu_thermal_diag[16];
extern volatile uint64_t marble_gpu_idle_power[16];
extern volatile uint32_t native_gpu_dcvs[15];
extern volatile uint32_t marble_low_power_mode __attribute__((weak_import));
extern volatile uint32_t marble_limit_frame_rate __attribute__((weak_import));
}

namespace {
constexpr uint32_t kHudWidth = 528;
constexpr uint32_t kHudHeight = 168;
constexpr uint32_t kHudStride = kHudWidth * 4u;
constexpr uint32_t kHudBufBytes = kHudStride * kHudHeight;
constexpr uint32_t kHudBufAligned = (kHudBufBytes + 16383u) & ~16383u;
constexpr uint32_t kHudTotalBytes = kHudBufAligned * 2u;
constexpr uint32_t kHudRadius = 22;
constexpr uint32_t kHudRefreshMs = 200;
constexpr uint32_t kHudParkedMs = 2000;

constexpr uint32_t kPipeVig0 = 0x4000u / 4u;
constexpr uint32_t kPipeDma0 = 0x24000u / 4u;
constexpr uint32_t kCtlBase = 0x15000u / 4u;
constexpr uint32_t kLmBase = 0x44000u / 4u;
constexpr uint32_t kDma0FlushBit = 1u << 11;
constexpr uint32_t kLm0FlushBit = 1u << 6;
constexpr uint32_t kCtlFlushBit = 1u << 17;
constexpr uint32_t kDma0FetchBit = 1u << 0;
constexpr uint32_t kDma0StageShift = 18;
constexpr uint32_t kDma0ExtShift = 16;
constexpr uint32_t kDpuFaultMask = 0xc00001feU;
constexpr uint32_t kLmBlendOpPremul = 0x00000600u;
constexpr uint32_t kLmBlendConstAlpha = 0x00ff0000u;

volatile bool gHudEnabled = false;
volatile bool gHudActive = false;
volatile bool gHudAttached = false;
volatile int32_t gHudState = 0; // 0 off, 1 waiting, 2 running, -1 alloc/map fail, -2 faulted
volatile uint32_t gHudFaultFsr = 0;
volatile uint32_t gHudIova[2] = {0, 0};
volatile uint32_t gHudFront = 0;
volatile uint32_t gHudStage = 6;
volatile uint32_t gHudUpdates = 0;
volatile uint32_t gHudSkips = 0;
volatile uint32_t gHudLastCtl = 0;
volatile uint32_t gHudX = 24;
volatile uint32_t gHudY = 172;
volatile uint32_t gHudLastFps10 = 0;
volatile uint32_t gHudLastLow10 = 0;
volatile uint32_t gHudLastMaxGapUs = 0;
volatile uint32_t gHudLastSubHz = 0;
volatile uint32_t gHudLastDupHz = 0;
volatile uint32_t gHudLastJank = 0;
volatile uint32_t gHudLastMiss = 0;
volatile uint32_t gHudLastPrimaryDup = 0;
volatile uint32_t gHudLastVb10 = 0;
volatile int32_t gHudLastBatMw = 0;
volatile int32_t gHudLastUsbMw = 0;
volatile int32_t gHudLastSysMw = 0;

IOBufferMemoryDescriptor *gHudMem = nullptr;
uint8_t *gHudBuf[2] = {nullptr, nullptr};
uint32_t *gCardTemplate = nullptr;
uint64_t gHudStartFsr = 0;

static inline uint32_t packPremul(uint8_t r, uint8_t g, uint8_t b, uint8_t a) {
    const uint32_t pr = (uint32_t(r) * a + 127u) / 255u;
    const uint32_t pg = (uint32_t(g) * a + 127u) / 255u;
    const uint32_t pb = (uint32_t(b) * a + 127u) / 255u;
    return (uint32_t(a) << 24) | (pr << 16) | (pg << 8) | pb;
}

static inline uint32_t blendOver(uint32_t dst, uint8_t r, uint8_t g, uint8_t b, uint8_t a) {
    if (a == 0) return dst;
    if (a == 255) return packPremul(r, g, b, 255);
    const uint32_t inv = 255u - a;
    const uint32_t da = dst >> 24;
    const uint32_t dr = (dst >> 16) & 255u;
    const uint32_t dg = (dst >> 8) & 255u;
    const uint32_t db = dst & 255u;
    const uint32_t sr = (uint32_t(r) * a + 127u) / 255u;
    const uint32_t sg = (uint32_t(g) * a + 127u) / 255u;
    const uint32_t sb = (uint32_t(b) * a + 127u) / 255u;
    const uint32_t oa = a + (da * inv + 127u) / 255u;
    const uint32_t orr = sr + (dr * inv + 127u) / 255u;
    const uint32_t og = sg + (dg * inv + 127u) / 255u;
    const uint32_t ob = sb + (db * inv + 127u) / 255u;
    return ((oa > 255u ? 255u : oa) << 24) |
           ((orr > 255u ? 255u : orr) << 16) |
           ((og > 255u ? 255u : og) << 8) |
           (ob > 255u ? 255u : ob);
}

static void cleanRange(const void *start, size_t bytes) {
    const uintptr_t begin = reinterpret_cast<uintptr_t>(start) & ~uintptr_t(63);
    const uintptr_t end = reinterpret_cast<uintptr_t>(start) + bytes;
    for (uintptr_t p = begin; p < end; p += 64)
        __asm__ volatile("dc cvac, %0" :: "r"(p) : "memory");
    __asm__ volatile("dsb sy" ::: "memory");
}

// Minimal crisp 5x7 ASCII glyph table (each row is 5 bits, MSB on left).
static const uint8_t *glyphRows(char c) {
    static const uint8_t kSpace[7] = {0,0,0,0,0,0,0};
    if (c >= 'a' && c <= 'z') c = char(c - 'a' + 'A');
    switch (c) {
    case '0': { static const uint8_t g[7]={0x0e,0x11,0x13,0x15,0x19,0x11,0x0e}; return g; }
    case '1': { static const uint8_t g[7]={0x04,0x0c,0x04,0x04,0x04,0x04,0x0e}; return g; }
    case '2': { static const uint8_t g[7]={0x0e,0x11,0x01,0x06,0x08,0x10,0x1f}; return g; }
    case '3': { static const uint8_t g[7]={0x1e,0x01,0x01,0x0e,0x01,0x01,0x1e}; return g; }
    case '4': { static const uint8_t g[7]={0x02,0x06,0x0a,0x12,0x1f,0x02,0x02}; return g; }
    case '5': { static const uint8_t g[7]={0x1f,0x10,0x1e,0x01,0x01,0x11,0x0e}; return g; }
    case '6': { static const uint8_t g[7]={0x06,0x08,0x10,0x1e,0x11,0x11,0x0e}; return g; }
    case '7': { static const uint8_t g[7]={0x1f,0x01,0x02,0x04,0x08,0x08,0x08}; return g; }
    case '8': { static const uint8_t g[7]={0x0e,0x11,0x11,0x0e,0x11,0x11,0x0e}; return g; }
    case '9': { static const uint8_t g[7]={0x0e,0x11,0x11,0x0f,0x01,0x02,0x0c}; return g; }
    case 'A': { static const uint8_t g[7]={0x0e,0x11,0x11,0x1f,0x11,0x11,0x11}; return g; }
    case 'B': { static const uint8_t g[7]={0x1e,0x11,0x11,0x1e,0x11,0x11,0x1e}; return g; }
    case 'C': { static const uint8_t g[7]={0x0e,0x11,0x10,0x10,0x10,0x11,0x0e}; return g; }
    case 'D': { static const uint8_t g[7]={0x1c,0x12,0x11,0x11,0x11,0x12,0x1c}; return g; }
    case 'E': { static const uint8_t g[7]={0x1f,0x10,0x10,0x1e,0x10,0x10,0x1f}; return g; }
    case 'F': { static const uint8_t g[7]={0x1f,0x10,0x10,0x1e,0x10,0x10,0x10}; return g; }
    case 'G': { static const uint8_t g[7]={0x0e,0x11,0x10,0x17,0x11,0x11,0x0f}; return g; }
    case 'H': { static const uint8_t g[7]={0x11,0x11,0x11,0x1f,0x11,0x11,0x11}; return g; }
    case 'I': { static const uint8_t g[7]={0x0e,0x04,0x04,0x04,0x04,0x04,0x0e}; return g; }
    case 'J': { static const uint8_t g[7]={0x07,0x02,0x02,0x02,0x12,0x12,0x0c}; return g; }
    case 'K': { static const uint8_t g[7]={0x11,0x12,0x14,0x18,0x14,0x12,0x11}; return g; }
    case 'L': { static const uint8_t g[7]={0x10,0x10,0x10,0x10,0x10,0x10,0x1f}; return g; }
    case 'M': { static const uint8_t g[7]={0x11,0x1b,0x15,0x15,0x11,0x11,0x11}; return g; }
    case 'N': { static const uint8_t g[7]={0x11,0x19,0x15,0x13,0x11,0x11,0x11}; return g; }
    case 'O': { static const uint8_t g[7]={0x0e,0x11,0x11,0x11,0x11,0x11,0x0e}; return g; }
    case 'P': { static const uint8_t g[7]={0x1e,0x11,0x11,0x1e,0x10,0x10,0x10}; return g; }
    case 'Q': { static const uint8_t g[7]={0x0e,0x11,0x11,0x11,0x15,0x12,0x0d}; return g; }
    case 'R': { static const uint8_t g[7]={0x1e,0x11,0x11,0x1e,0x14,0x12,0x11}; return g; }
    case 'S': { static const uint8_t g[7]={0x0f,0x10,0x10,0x0e,0x01,0x01,0x1e}; return g; }
    case 'T': { static const uint8_t g[7]={0x1f,0x04,0x04,0x04,0x04,0x04,0x04}; return g; }
    case 'U': { static const uint8_t g[7]={0x11,0x11,0x11,0x11,0x11,0x11,0x0e}; return g; }
    case 'V': { static const uint8_t g[7]={0x11,0x11,0x11,0x11,0x11,0x0a,0x04}; return g; }
    case 'W': { static const uint8_t g[7]={0x11,0x11,0x11,0x15,0x15,0x1b,0x11}; return g; }
    case 'X': { static const uint8_t g[7]={0x11,0x11,0x0a,0x04,0x0a,0x11,0x11}; return g; }
    case 'Y': { static const uint8_t g[7]={0x11,0x11,0x0a,0x04,0x04,0x04,0x04}; return g; }
    case 'Z': { static const uint8_t g[7]={0x1f,0x01,0x02,0x04,0x08,0x10,0x1f}; return g; }
    case '.': { static const uint8_t g[7]={0x00,0x00,0x00,0x00,0x00,0x0c,0x0c}; return g; }
    case ',': { static const uint8_t g[7]={0x00,0x00,0x00,0x00,0x04,0x04,0x08}; return g; }
    case ':': { static const uint8_t g[7]={0x00,0x0c,0x0c,0x00,0x0c,0x0c,0x00}; return g; }
    case '/': { static const uint8_t g[7]={0x01,0x01,0x02,0x04,0x08,0x10,0x10}; return g; }
    case '-': { static const uint8_t g[7]={0x00,0x00,0x00,0x1f,0x00,0x00,0x00}; return g; }
    case '+': { static const uint8_t g[7]={0x00,0x04,0x04,0x1f,0x04,0x04,0x00}; return g; }
    case '%': { static const uint8_t g[7]={0x18,0x19,0x02,0x04,0x08,0x13,0x03}; return g; }
    case '(': { static const uint8_t g[7]={0x02,0x04,0x08,0x08,0x08,0x04,0x02}; return g; }
    case ')': { static const uint8_t g[7]={0x08,0x04,0x02,0x02,0x02,0x04,0x08}; return g; }
    case '^': { static const uint8_t g[7]={0x06,0x09,0x09,0x06,0x00,0x00,0x00}; return g; } // degree mark
    default:  return kSpace;
    }
}

struct Color { uint8_t r, g, b, a; };

static void drawChar(uint32_t *px, int x, int y, char c, Color col, int scale = 2) {
    const uint8_t *rows = glyphRows(c);
    for (int gy = 0; gy < 7; ++gy) {
        const uint8_t bits = rows[gy];
        for (int gx = 0; gx < 5; ++gx) {
            if (!((bits >> (4 - gx)) & 1u)) continue;
            for (int sy = 0; sy < scale; ++sy) {
                const int py = y + gy * scale + sy;
                if (py < 0 || py >= int(kHudHeight)) continue;
                uint32_t *row = px + size_t(py) * kHudWidth;
                for (int sx = 0; sx < scale; ++sx) {
                    const int dx = x + gx * scale + sx;
                    if (dx >= 0 && dx < int(kHudWidth))
                        row[dx] = blendOver(row[dx], col.r, col.g, col.b, col.a);
                }
            }
        }
    }
}

static void drawText(uint32_t *px, int x, int y, const char *s, Color col, int scale = 2) {
    const int adv = 6 * scale;
    while (*s) {
        drawChar(px, x, y, *s++, col, scale);
        x += adv;
    }
}

static void fillRect(uint32_t *px, int x, int y, int w, int h, Color col) {
    for (int dy = 0; dy < h; ++dy) {
        const int py = y + dy;
        if (py < 0 || py >= int(kHudHeight)) continue;
        uint32_t *row = px + size_t(py) * kHudWidth;
        for (int dx = 0; dx < w; ++dx) {
            const int dxp = x + dx;
            if (dxp >= 0 && dxp < int(kHudWidth))
                row[dxp] = blendOver(row[dxp], col.r, col.g, col.b, col.a);
        }
    }
}

static void drawDot(uint32_t *px, int cx, int cy, int r, Color col) {
    const int r2 = r * r;
    for (int dy = -r; dy <= r; ++dy) {
        const int py = cy + dy;
        if (py < 0 || py >= int(kHudHeight)) continue;
        uint32_t *row = px + size_t(py) * kHudWidth;
        for (int dx = -r; dx <= r; ++dx) {
            const int dxp = cx + dx;
            if (dxp < 0 || dxp >= int(kHudWidth)) continue;
            const int d2 = dx * dx + dy * dy;
            if (d2 <= r2) row[dxp] = blendOver(row[dxp], col.r, col.g, col.b, col.a);
        }
    }
}

static void drawCard(uint32_t *px) {
    const int w = int(kHudWidth), h = int(kHudHeight), r = int(kHudRadius);
    for (int y = 0; y < h; ++y) {
        uint32_t *row = px + size_t(y) * w;
        const int topBoost = y < 32 ? (32 - y) / 3 : 0;
        for (int x = 0; x < w; ++x) {
            int dx = 0, dy = 0;
            if (x < r) dx = r - x;
            else if (x >= w - r) dx = x - (w - r - 1);
            if (y < r) dy = r - y;
            else if (y >= h - r) dy = y - (h - r - 1);
            const int d2 = dx * dx + dy * dy;
            if (dx && dy && d2 > r * r) {
                row[x] = 0;
                continue;
            }
            const bool onBorder = (x == 0 || x == w - 1 || y == 0 || y == h - 1) ||
                                  (dx && dy && d2 >= (r - 1) * (r - 1));
            uint32_t base = packPremul(uint8_t(12 + topBoost),
                                       uint8_t(16 + topBoost),
                                       uint8_t(24 + topBoost), 214);
            if (onBorder) base = blendOver(base, 255, 255, 255, 68);
            row[x] = base;
        }
    }
    // Subtle header divider.
    fillRect(px, 16, 36, w - 32, 1, {255, 255, 255, 36});
}

struct Telemetry {
    uint32_t fps10, low10, maxGapMs, subHz, vb10, panelHz;
    uint8_t lpm, lim;
    int32_t batPct, batMv, batMa, batTempC10, batMw;
    bool batTempValid;
    bool external, charging, full;
    int32_t usbMv, usbMa, usbMw;
    int32_t sysMw;
    uint32_t cpuKhz[3], cpuBusy[3];
    uint32_t gpuMhz, gpuLvl;
    int32_t cpuMaxC, gpuC, ddrC;
};

static void formatSignedW(char *out, size_t cap, int32_t mw) {
    const char sign = mw >= 0 ? '+' : '-';
    const uint32_t absMw = uint32_t(mw >= 0 ? mw : -mw);
    snprintf(out, cap, "%c%u.%02uW", sign, absMw / 1000u, (absMw % 1000u) / 10u);
}

static void renderHud(uint32_t *px, const Telemetry &t) {
    if (gCardTemplate) memcpy(px, gCardTemplate, kHudBufBytes);
    else drawCard(px);
    const Color cWhite  = {244, 247, 252, 255};
    const Color cMuted  = {156, 168, 188, 255};
    const Color cGreen  = {72, 224, 138, 255};
    const Color cAmber  = {255, 196, 68, 255};
    const Color cRed    = {255, 92, 92, 255};
    const Color cCyan   = {96, 204, 255, 255};

    // Header row.
    const uint32_t greenFps = t.panelHz >= 100u ? 900u : 520u;
    const uint32_t amberFps = t.panelHz >= 100u ? 550u : 350u;
    const Color fpsColor = t.fps10 == 0 ? cMuted : (t.fps10 >= greenFps ? cGreen : (t.fps10 >= amberFps ? cAmber : cRed));
    const Color lowColor = t.low10 == 0 ? cMuted : (t.low10 >= greenFps ? cGreen : (t.low10 >= amberFps ? cAmber : cRed));
    drawDot(px, 24, 21, 5, t.charging ? cGreen : (t.external ? cCyan : cAmber));
    drawText(px, 36, 14, "MARBLE HUD", cWhite);

    char hdrRight[24];
    if (t.batTempValid)
        snprintf(hdrRight, sizeof(hdrRight), "%3d%% %2d.%d^C",
                 t.batPct, t.batTempC10 / 10, (t.batTempC10 < 0 ? -t.batTempC10 : t.batTempC10) % 10);
    else snprintf(hdrRight, sizeof(hdrRight), "%3d%% --.-^C", t.batPct);
    drawText(px, 300, 14, hdrRight, t.batTempC10 >= 430 ? cRed : cWhite);

    // Battery mini-bar on top right.
    const int bx = 446, by = 15, bw = 62, bh = 12;
    fillRect(px, bx, by, bw, bh, {255, 255, 255, 36});
    const int fill = t.batPct <= 0 ? 0 : (t.batPct >= 100 ? bw - 4 : ((bw - 4) * t.batPct) / 100);
    const Color batBar = t.charging ? cGreen : (t.batPct <= 20 ? cRed : cCyan);
    if (fill > 0) fillRect(px, bx + 2, by + 2, fill, bh - 4, batBar);

    char line[48];
    // Row 1: Real content FPS, rolling 1.2s worst-gap LOW FPS, GPU submit rate, panel Hz, max gap ms.
    drawText(px, 18, 46, "FPS", cMuted);
    snprintf(line, sizeof(line), "%3u", (t.fps10 + 5u) / 10u);
    drawText(px, 58, 46, line, fpsColor);
    drawText(px, 104, 46, "LOW", cMuted);
    snprintf(line, sizeof(line), "%3u", (t.low10 + 5u) / 10u);
    drawText(px, 144, 46, line, lowColor);
    drawText(px, 190, 46, "SUB", cMuted);
    snprintf(line, sizeof(line), "%3u", t.subHz > 999u ? 999u : t.subHz);
    drawText(px, 230, 46, line, cWhite);
    snprintf(line, sizeof(line), "%3uHZ", t.panelHz);
    drawText(px, 280, 46, line, cCyan);
    if (t.lpm || t.lim) {
        const char *tag = (t.lpm && t.lim) ? "CAP" : (t.lpm ? "LPM" : "LIM");
        drawText(px, 354, 46, tag, t.lpm ? cAmber : cCyan);
    }
    snprintf(line, sizeof(line), "%3uM", t.maxGapMs > 999u ? 999u : t.maxGapMs);
    const uint32_t gapRed = t.panelHz >= 100u ? 17u : 25u;
    const uint32_t gapAmber = t.panelHz >= 100u ? 12u : 20u;
    drawText(px, 444, 46, line, t.maxGapMs >= gapRed ? cRed : (t.maxGapMs >= gapAmber ? cAmber : cMuted));

    // Row 2: System draw & battery net power.
    drawText(px, 18, 70, "SYS", cMuted);
    snprintf(line, sizeof(line), "%2u.%02uW", uint32_t(t.sysMw) / 1000u, (uint32_t(t.sysMw) % 1000u) / 10u);
    drawText(px, 66, 70, line, cWhite);
    char batW[16];
    formatSignedW(batW, sizeof(batW), t.batMw);
    drawText(px, 168, 70, "BAT", cMuted);
    drawText(px, 216, 70, batW, t.batMw >= 0 ? cGreen : cAmber);
    snprintf(line, sizeof(line), "%u.%02uV", uint32_t(t.batMv) / 1000u, (uint32_t(t.batMv) % 1000u) / 10u);
    drawText(px, 326, 70, line, cMuted);

    // Row 3: USB input / charging state.
    drawText(px, 18, 94, "USB", cMuted);
    if (t.external) {
        snprintf(line, sizeof(line), "%2u.%02uW  %u.%02uV %4dmA",
                 uint32_t(t.usbMw) / 1000u, (uint32_t(t.usbMw) % 1000u) / 10u,
                 uint32_t(t.usbMv) / 1000u, (uint32_t(t.usbMv) % 1000u) / 10u, t.usbMa);
        drawText(px, 66, 94, line, cCyan);
        const char *st = t.full ? "FULL" : (t.charging ? "CHG" : "HOLD");
        drawText(px, 434, 94, st, t.charging || t.full ? cGreen : cAmber);
    } else {
        drawText(px, 66, 94, "UNPLUGGED", cMuted);
        drawText(px, 422, 94, "DISCH", cAmber);
    }

    // Row 4: CPU cluster clocks & utilization.
    drawText(px, 18, 118, "CPU", cMuted);
    snprintf(line, sizeof(line), "%u.%u/%u.%u/%u.%uG  %02u/%02u/%02u%%",
             t.cpuKhz[0] / 1000000u, (t.cpuKhz[0] % 1000000u) / 100000u,
             t.cpuKhz[1] / 1000000u, (t.cpuKhz[1] % 1000000u) / 100000u,
             t.cpuKhz[2] / 1000000u, (t.cpuKhz[2] % 1000000u) / 100000u,
             t.cpuBusy[0] > 99u ? 99u : t.cpuBusy[0],
             t.cpuBusy[1] > 99u ? 99u : t.cpuBusy[1],
             t.cpuBusy[2] > 99u ? 99u : t.cpuBusy[2]);
    drawText(px, 66, 118, line, cWhite);

    // Row 5: GPU clock / level & thermals.
    drawText(px, 18, 142, "GPU", cMuted);
    snprintf(line, sizeof(line), "%3uM L%u", t.gpuMhz, t.gpuLvl);
    drawText(px, 66, 142, line, cWhite);
    snprintf(line, sizeof(line), "TMP C:%2d G:%2d D:%2d^C", t.cpuMaxC, t.gpuC, t.ddrC);
    const Color tCol = (t.cpuMaxC >= 75 || t.gpuC >= 75) ? cRed : ((t.cpuMaxC >= 60 || t.gpuC >= 60) ? cAmber : cMuted);
    drawText(px, 210, 142, line, tCol);
}

static void programDma0Pipe(volatile uint32_t *mdp, uint32_t iova) {
    volatile uint32_t *p = mdp + kPipeDma0;
    volatile uint32_t *v0 = mdp + kPipeVig0;
    const uint32_t src = kHudWidth | (kHudHeight << 16);
    const uint32_t xy = gHudX | (gHudY << 16);
    p[0x3c / 4] = 0;
    p[0x40 / 4] = 0;
    p[0xb4 / 4] = 0;
    constexpr unsigned qos[] = {0x60, 0x64, 0x6c, 0x74, 0x78, 0x134, 0x330};
    for (unsigned off : qos)
        if (const uint32_t v = v0[off / 4]) p[off / 4] = v;
    p[0x00 / 4] = src;
    p[0x04 / 4] = src;
    p[0x08 / 4] = 0;
    p[0x0c / 4] = src;
    p[0x10 / 4] = xy;
    p[0x14 / 4] = iova;
    p[0x18 / 4] = 0;
    p[0x1c / 4] = 0;
    p[0x20 / 4] = 0;
    p[0x24 / 4] = kHudStride;
    p[0x28 / 4] = 0;
    for (unsigned off = 0x100; off <= 0x120; off += 0x10) {
        p[off / 4] = 0;
        p[off / 4 + 1] = 0;
        p[off / 4 + 2] = src;
    }
    p[0x30 / 4] = 0x000237ffu; // linear BGRA8888, alpha enabled
    p[0x34 / 4] = 0x03020001u; // B, G, R, A unpack
    p[0x38 / 4] = 1u << 31;    // PE override, linear (no UBWC)
    p[0x44 / 4] = 0;
    const uint32_t vigFetch = v0[0x48 / 4];
    p[0x48 / 4] = vigFetch ? vigFetch : 0x87u;
    p[0x170 / 4] = 0;
}

static void attachDma0Stage(volatile uint32_t *mdp, uint32_t stage, uint32_t &stages, uint32_t &ext, uint32_t &fetch) {
    if (stage < 2u || stage > 10u) stage = 9u;
    volatile uint32_t *mix = mdp + kLmBase;
    const unsigned blendReg = (0x20u + (stage - 2u) * 0x18u) / 4u;
    mix[blendReg + 1] = kLmBlendConstAlpha;
    mix[blendReg] = kLmBlendOpPremul;
    stages = (stages & ~(7u << kDma0StageShift)) | ((stage & 7u) << kDma0StageShift);
    ext = (ext & ~(3u << kDma0ExtShift)) | ((stage >> 3) << kDma0ExtShift);
    fetch |= kDma0FetchBit;
    __atomic_store_n(&gHudStage, stage, __ATOMIC_RELEASE);
}

static uint32_t pickStageFromCtl(uint32_t stages, uint32_t ext) {
    const unsigned shifts[4] = {0, 3, 6, 26};
    uint32_t highest = 4;
    for (unsigned i = 0; i < 4; ++i) {
        const uint32_t s = ((stages >> shifts[i]) & 7u) | (((ext >> (2 * i)) & 3u) << 3);
        if (s > highest && s <= 9u) highest = s;
    }
    const uint32_t next = highest + 1u;
    return (next >= 5u && next <= 10u) ? next : 6u;
}

static bool initBuffers() {
    gHudMem = IOBufferMemoryDescriptor::inTaskWithOptions(
        kernel_task,
        static_cast<IOOptionBits>(kIODirectionInOut) |
        static_cast<IOOptionBits>(kIOMemoryPhysicallyContiguous) |
        static_cast<IOOptionBits>(kIOMemoryMapperNone),
        kHudTotalBytes, 4096);
    if (!gHudMem) return false;
    auto *base = static_cast<uint8_t *>(gHudMem->getBytesNoCopy());
    if (!base) return false;
    bzero(base, kHudTotalBytes);
    IOByteCount segLen = 0;
    const uint64_t pa0 = gHudMem->getPhysicalSegment(0, &segLen, kIOMemoryMapperNone);
    if (!pa0 || segLen < kHudTotalBytes || (pa0 & 4095u)) return false;

    const unsigned pageCount = kHudTotalBytes / 4096u;
    auto *pages = static_cast<uint64_t *>(IOMallocData(pageCount * sizeof(uint64_t)));
    if (!pages) return false;
    for (unsigned i = 0; i < pageCount; ++i) pages[i] = pa0 + uint64_t(i) * 4096ULL;
    const uint32_t iovaBase = native_marble_hud_dpu_map(pages, pageCount);
    IOFreeData(pages, pageCount * sizeof(uint64_t));
    if (!iovaBase) return false;

    gHudBuf[0] = base;
    gHudBuf[1] = base + kHudBufAligned;
    gHudIova[0] = iovaBase;
    gHudIova[1] = iovaBase + kHudBufAligned;
    gCardTemplate = static_cast<uint32_t *>(IOMallocData(kHudBufBytes));
    if (gCardTemplate) drawCard(gCardTemplate);
    cleanRange(base, kHudTotalBytes);
    return true;
}

static void detachNow(volatile uint32_t *mdp) {
    volatile uint32_t *ctl = mdp + kCtlBase;
    volatile uint32_t *p = mdp + kPipeDma0;
    p[0x170 / 4] = 0;
    p[0x38 / 4] = 0;
    p[0x44 / 4] = 0;
    ctl[0x00 / 4] = ctl[0x00 / 4] & ~(7u << kDma0StageShift);
    ctl[0x40 / 4] = ctl[0x40 / 4] & ~(3u << kDma0ExtShift);
    ctl[0xfc / 4] = ctl[0xfc / 4] & ~kDma0FetchBit;
    __asm__ volatile("dsb sy" ::: "memory");
    ctl[0x18 / 4] = kDma0FlushBit | kLm0FlushBit | kCtlFlushBit;
    __asm__ volatile("dsb sy" ::: "memory");
    __atomic_store_n(&gHudAttached, false, __ATOMIC_RELEASE);
}

static void hudWorker(void *, wait_result_t) {
    __atomic_store_n(&gHudState, 1, __ATOMIC_RELEASE);
    while (!native_marble_hud_dpu_ready()) {
        IOSleep(500);
    }
    if (!initBuffers()) {
        __atomic_store_n(&gHudState, -1, __ATOMIC_RELEASE);
        IOLog("MarbleHUD: buffer/SMMU allocation failed\n");
        thread_terminate(current_thread());
        return;
    }

    gHudStartFsr = native_marble_hud_dpu_fsr() & kDpuFaultMask;
    __atomic_store_n(&gHudActive, true, __ATOMIC_RELEASE);
    __atomic_store_n(&gHudState, 2, __ATOMIC_RELEASE);
    IOLog("MarbleHUD: active pos=%u,%u size=%ux%u iova=%x/%x\n",
          gHudX, gHudY, kHudWidth, kHudHeight, gHudIova[0], gHudIova[1]);

    uint64_t prevTime = mach_absolute_time();
    uint32_t prevContent = __atomic_load_n(&native_legacy_hud_pacing[0], __ATOMIC_RELAXED);
    uint32_t prevDup = __atomic_load_n(&native_legacy_hud_pacing[2], __ATOMIC_RELAXED);
    uint32_t prevSubs = native_adreno_method_stats[19][0] + native_adreno_method_stats[21][0];
    uint64_t prevVblank = native_marble_vblank_count();
    uint32_t gapRing[6] = {};
    unsigned gapIdx = 0;
    Telemetry prevTel{};
    bool hasPrevTel = false;

    bool wasParked = false;
    for (;;) {
        const bool parked = native_gop_scanout_is_parked();
        IOSleep(parked ? kHudParkedMs : kHudRefreshMs);
        if (!__atomic_load_n(&gHudActive, __ATOMIC_ACQUIRE)) break;
        if (native_gop_scanout_is_parked()) {
            wasParked = true;
            continue;
        }
        if (wasParked) {
            wasParked = false;
            prevTime = mach_absolute_time();
            prevContent = __atomic_load_n(&native_legacy_hud_pacing[0], __ATOMIC_RELAXED);
            prevDup = __atomic_load_n(&native_legacy_hud_pacing[2], __ATOMIC_RELAXED);
            prevSubs = native_adreno_method_stats[19][0] + native_adreno_method_stats[21][0];
            prevVblank = native_marble_vblank_count();
            __atomic_exchange_n(&native_legacy_hud_pacing[1], 0u, __ATOMIC_ACQ_REL);
            for (unsigned i = 0; i < 6; ++i) gapRing[i] = 0;
            hasPrevTel = false;
            __atomic_store_n(&gHudAttached, false, __ATOMIC_RELEASE);
            continue;
        }

        // Fault guard: if DPU SMMU ever reports a new fault after attaching, detach immediately.
        const uint32_t fsr = native_marble_hud_dpu_fsr() & kDpuFaultMask;
        if (__atomic_load_n(&gHudAttached, __ATOMIC_ACQUIRE) && fsr && fsr != gHudStartFsr) {
            __atomic_store_n(&gHudFaultFsr, fsr, __ATOMIC_RELEASE);
            __atomic_store_n(&gHudActive, false, __ATOMIC_RELEASE);
            __atomic_store_n(&gHudState, -2, __ATOMIC_RELEASE);
            if (native_gop_direct_begin()) {
                if (volatile uint32_t *mdp = native_marble_hud_mdp()) detachNow(mdp);
                native_gop_direct_end();
            }
            IOLog("MarbleHUD: detached on DPU SMMU FSR=%x\n", fsr);
            break;
        }

        const uint64_t now = mach_absolute_time();
        uint64_t dtNs = 0;
        absolutetime_to_nanoseconds(now - prevTime, &dtNs);
        if (dtNs < 50000000ULL) dtNs = 50000000ULL;
        const uint32_t curContent = __atomic_load_n(&native_legacy_hud_pacing[0], __ATOMIC_RELAXED);
        const uint32_t curDup = __atomic_load_n(&native_legacy_hud_pacing[2], __ATOMIC_RELAXED);
        const uint32_t curJank = __atomic_load_n(&native_legacy_hud_pacing[3], __ATOMIC_RELAXED);
        const uint32_t curMiss = __atomic_load_n(&native_legacy_hud_pacing[4], __ATOMIC_RELAXED);
        const uint32_t curPrimaryDup = __atomic_load_n(&native_legacy_hud_pacing[5], __ATOMIC_RELAXED);
        const uint32_t curGapUs = __atomic_exchange_n(&native_legacy_hud_pacing[1], 0u, __ATOMIC_ACQ_REL);
        const uint32_t curSubs = native_adreno_method_stats[19][0] + native_adreno_method_stats[21][0];
        const uint64_t curVblank = native_marble_vblank_count();

        gapRing[gapIdx] = curGapUs;
        gapIdx = (gapIdx + 1u) % 6u;
        uint32_t worstGapUs = 0;
        for (unsigned i = 0; i < 6; ++i)
            if (gapRing[i] > worstGapUs) worstGapUs = gapRing[i];

        Telemetry t{};
        t.fps10 = uint32_t((uint64_t(curContent - prevContent) * 10000000000ULL) / dtNs);
        t.subHz = uint32_t((uint64_t(curSubs - prevSubs) * 1000000000ULL) / dtNs);
        t.vb10 = uint32_t(((curVblank - prevVblank) * 10000000000ULL) / dtNs);
        t.panelHz = native_legacy_refresh_hz();
        t.maxGapMs = worstGapUs / 1000u;
        if (worstGapUs >= 1000u) {
            const uint32_t low = uint32_t(10000000ULL / uint64_t(worstGapUs));
            const uint32_t cap = t.panelHz ? (t.panelHz * 10u) : 1200u;
            t.low10 = low > cap ? cap : low;
        }
        const uint32_t dupHz = uint32_t((uint64_t(curDup - prevDup) * 1000000000ULL) / dtNs);
        t.lpm = (&marble_low_power_mode && __atomic_load_n(&marble_low_power_mode, __ATOMIC_RELAXED)) ? 1u : 0u;
        t.lim = (&marble_limit_frame_rate && __atomic_load_n(&marble_limit_frame_rate, __ATOMIC_RELAXED)) ? 1u : 0u;
        prevTime = now;
        prevContent = curContent;
        prevDup = curDup;
        prevSubs = curSubs;
        prevVblank = curVblank;

        t.batPct = native_battery_stats[1];
        t.batMv = native_battery_stats[2];
        t.batMa = native_battery_stats[3];
        const int32_t flags = native_battery_stats[5];
        t.batTempValid = (flags & 32) != 0;
        if (t.batTempValid) t.batTempC10 = native_battery_stats[4] / 10;
        t.external = (flags & 2) != 0;
        t.charging = (flags & 4) != 0;
        t.full = (flags & 8) != 0;
        t.batMw = int32_t((int64_t(t.batMv) * int64_t(t.batMa)) / 1000LL);

        if (t.external) {
            const int32_t uv = native_charger_stats[5];
            const int32_t ua = native_charger_stats[6];
            t.usbMv = uv > 0 ? uv / 1000 : 0;
            t.usbMa = ua > 0 ? ua / 1000 : 0;
            t.usbMw = int32_t((int64_t(t.usbMv) * int64_t(t.usbMa)) / 1000LL);
        }
        t.sysMw = t.usbMw - t.batMw;
        if (t.sysMw < 0) t.sysMw = 0;

        for (unsigned i = 0; i < 3; ++i) {
            t.cpuKhz[i] = marble_cpu_dvfs_diag[i] ? marble_cpu_dvfs_diag[i] : marble_cpu_dvfs_diag[3 + i];
            t.cpuBusy[i] = marble_cpu_dvfs_diag[6 + i];
        }
        t.gpuMhz = uint32_t(marble_gpu_idle_power[11] / 1000000ULL);
        t.gpuLvl = native_gpu_dcvs[1];
        int32_t cpuMaxMc = 0;
        for (unsigned i = 0; i < 3; ++i) {
            const int32_t mc = int32_t(marble_cpu_thermal_diag[i]);
            if (mc > cpuMaxMc && mc < 150000) cpuMaxMc = mc;
        }
        t.cpuMaxC = cpuMaxMc / 1000;
        const int32_t gpuMc = int32_t(marble_cpu_thermal_diag[3]);
        const int32_t ddrMc = int32_t(marble_cpu_thermal_diag[4]);
        t.gpuC = (gpuMc > 0 && gpuMc < 150000) ? gpuMc / 1000 : 0;
        t.ddrC = (ddrMc > 0 && ddrMc < 150000) ? ddrMc / 1000 : 0;

        __atomic_store_n(&gHudLastFps10, t.fps10, __ATOMIC_RELAXED);
        __atomic_store_n(&gHudLastLow10, t.low10, __ATOMIC_RELAXED);
        __atomic_store_n(&gHudLastMaxGapUs, worstGapUs, __ATOMIC_RELAXED);
        __atomic_store_n(&gHudLastSubHz, t.subHz, __ATOMIC_RELAXED);
        __atomic_store_n(&gHudLastDupHz, dupHz, __ATOMIC_RELAXED);
        __atomic_store_n(&gHudLastJank, curJank, __ATOMIC_RELAXED);
        __atomic_store_n(&gHudLastMiss, curMiss, __ATOMIC_RELAXED);
        __atomic_store_n(&gHudLastPrimaryDup, curPrimaryDup, __ATOMIC_RELAXED);
        __atomic_store_n(&gHudLastVb10, t.vb10, __ATOMIC_RELAXED);
        __atomic_store_n(&gHudLastBatMw, t.batMw, __ATOMIC_RELAXED);
        __atomic_store_n(&gHudLastUsbMw, t.usbMw, __ATOMIC_RELAXED);
        __atomic_store_n(&gHudLastSysMw, t.sysMw, __ATOMIC_RELAXED);

        const bool needDraw = !hasPrevTel || !__atomic_load_n(&gHudAttached, __ATOMIC_ACQUIRE) ||
                              memcmp(&t, &prevTel, sizeof(t)) != 0;
        if (!needDraw) continue;

        const uint32_t back = gHudFront ^ 1u;
        renderHud(reinterpret_cast<uint32_t *>(gHudBuf[back]), t);
        cleanRange(gHudBuf[back], kHudBufBytes);

        if (native_gop_scanout_is_parked()) continue;
        if (!native_gop_direct_begin()) {
            __atomic_add_fetch(&gHudSkips, 1u, __ATOMIC_RELAXED);
            continue;
        }
        bool committed = false;
        volatile uint32_t *mdp = native_marble_hud_mdp();
        if (mdp && !native_gop_scanout_is_parked()) {
            volatile uint32_t *ctl = mdp + kCtlBase;
            const uint32_t pending = ctl[0x18 / 4];
            __atomic_store_n(&gHudLastCtl, pending, __ATOMIC_RELAXED);
            const bool attached = __atomic_load_n(&gHudAttached, __ATOMIC_ACQUIRE);
            const uint32_t waitMask = attached ? kDma0FlushBit : (kDma0FlushBit | MarbleDisplay::flushMask);
            if (!(pending & waitMask)) {
                if (!attached) {
                    uint32_t stages = ctl[0x00 / 4];
                    uint32_t ext = ctl[0x40 / 4];
                    uint32_t fetch = ctl[0xfc / 4];
                    const uint32_t stage = pickStageFromCtl(stages, ext);
                    programDma0Pipe(mdp, gHudIova[back]);
                    attachDma0Stage(mdp, stage, stages, ext, fetch);
                    ctl[0x00 / 4] = stages;
                    ctl[0x40 / 4] = ext;
                    ctl[0xfc / 4] = fetch;
                    __asm__ volatile("dsb sy" ::: "memory");
                    ctl[0x18 / 4] = kDma0FlushBit | kLm0FlushBit | kCtlFlushBit;
                    __atomic_store_n(&gHudAttached, true, __ATOMIC_RELEASE);
                } else {
                    mdp[kPipeDma0 + 0x14 / 4] = gHudIova[back];
                    __asm__ volatile("dsb sy" ::: "memory");
                    ctl[0x18 / 4] = kDma0FlushBit | kCtlFlushBit;
                }
                __asm__ volatile("dsb sy" ::: "memory");
                __atomic_store_n(&gHudFront, back, __ATOMIC_RELEASE);
                __atomic_add_fetch(&gHudUpdates, 1u, __ATOMIC_RELAXED);
                committed = true;
            } else {
                __atomic_add_fetch(&gHudSkips, 1u, __ATOMIC_RELAXED);
            }
        }
        native_gop_direct_end();
        if (committed) {
            prevTel = t;
            hasPrevTel = true;
        }
    }
    thread_terminate(current_thread());
}
} // namespace

// Called from MarbleDisplay::Mixer::program (with scanoutLock held) on non-fast scene rebuilds.
extern "C" bool marble_hud_mix_layer(volatile uint32_t *mdp, uint32_t stage,
                                     uint32_t *stages, uint32_t *ext,
                                     uint32_t *fetch, uint32_t *flush) {
    if (!__atomic_load_n(&gHudActive, __ATOMIC_ACQUIRE) || !mdp || !stages || !ext || !fetch)
        return false;
    const uint32_t front = __atomic_load_n(&gHudFront, __ATOMIC_ACQUIRE);
    const uint32_t iova = gHudIova[front];
    if (!iova) return false;
    programDma0Pipe(mdp, iova);
    attachDma0Stage(mdp, stage, *stages, *ext, *fetch);
    if (flush) *flush |= kDma0FlushBit;
    __atomic_store_n(&gHudAttached, true, __ATOMIC_RELEASE);
    return true;
}

// Called from MarbleDisplay::Mixer::handoff on panic console transition.
extern "C" bool marble_hud_detach_layer(volatile uint32_t *mdp) {
    if (!__atomic_load_n(&gHudAttached, __ATOMIC_ACQUIRE) || !mdp) return false;
    volatile uint32_t *p = mdp + kPipeDma0;
    p[0x170 / 4] = 0;
    p[0x38 / 4] = 0;
    p[0x44 / 4] = 0;
    __atomic_store_n(&gHudAttached, false, __ATOMIC_RELEASE);
    return true;
}

extern "C" void native_marble_hud_start(void) {
    unsigned enabled = 1;
    PE_parse_boot_argn("marble-hud", &enabled, sizeof(enabled));
    if (enabled != 1) return;
    unsigned x = 24, y = 172;
    PE_parse_boot_argn("marble-hud-x", &x, sizeof(x));
    PE_parse_boot_argn("marble-hud-y", &y, sizeof(y));
    if (x + kHudWidth > 1080u) x = 1080u - kHudWidth;
    if (y + kHudHeight > 2400u) y = 2400u - kHudHeight;
    gHudX = x;
    gHudY = y;
    gHudEnabled = true;
    thread_t worker = THREAD_NULL;
    if (kernel_thread_start(hudWorker, nullptr, &worker) == KERN_SUCCESS && worker) {
        thread_deallocate(worker);
    } else {
        __atomic_store_n(&gHudState, -1, __ATOMIC_RELEASE);
        IOLog("MarbleHUD: worker thread creation failed\n");
    }
}

extern "C" void marble_hud_report(char *out, unsigned cap) {
    if (!out || !cap) return;
    snprintf(out, cap,
             "enabled=%u state=%d attached=%u stage=%u pos=%u,%u iova=%x updates=%u skips=%u ctl=%x fsr=%x fps10=%u low10=%u gap_ms=%u sub_hz=%u dup_hz=%u jank=%u miss=%u pdup=%u vb10=%u sys_mw=%d bat_mw=%d usb_mw=%d",
             gHudEnabled ? 1u : 0u, int(gHudState), gHudAttached ? 1u : 0u,
             gHudStage, gHudX, gHudY, gHudIova[gHudFront], gHudUpdates, gHudSkips, gHudLastCtl, gHudFaultFsr,
             gHudLastFps10, gHudLastLow10, gHudLastMaxGapUs / 1000u, gHudLastSubHz, gHudLastDupHz, gHudLastJank,
             gHudLastMiss, gHudLastPrimaryDup,
             gHudLastVb10, gHudLastSysMw, gHudLastBatMw, gHudLastUsbMw);
}
