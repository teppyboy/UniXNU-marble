// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <IOKit/IOLib.h>
#include <IOKit/IOService.h>
#include <IOKit/IOPlatformExpert.h>
#include <IOKit/IODeviceMemory.h>
#include "display/SurfaceRegion.h"
#include "OriginalLegacyFramebufferABI.h"
#include <IOKit/IODeviceTreeSupport.h>
#include <IOKit/IOUserClient.h>
#include <libkern/c++/OSMetaClass.h>
#include <libkern/c++/OSArray.h>
#include <libkern/c++/OSData.h>
#include <libkern/c++/OSString.h>
#include <mach/kmod.h>
#include <pexpert/pexpert.h>
#include <kern/thread.h>
#include "MarbleInputLatency.h"
#include "MarbleDisplayFeatures.h"
#include "MarbleRefreshPolicy.h"
#include "AppleBootSplash.h"
#if __has_feature(ptrauth_calls)
#include <ptrauth.h>
#endif

extern "C" kern_return_t OSKextLoadKextWithIdentifier(const char *);
extern "C" kmod_info_t g_kernel_kmod_info;
extern "C" void native_marble_display_init(void) __asm__("__GLOBAL__sub_I_NativeLegacyDisplay.cpp");
extern "C" IOService *native_legacy_display_allocate(void);
extern "C" void native_marble_charging_start(void);
extern "C" void native_marble_backlight_start(void);
extern "C" void native_marble_hid_start(void);
extern "C" void native_marble_hud_start(void);
extern "C" void native_marble_vrr_start(void);
extern "C" void native_marble_vrr_display_power(bool) __attribute__((weak_import));
extern "C" void native_marble_gpu_start(void);
extern "C" int native_marble_gpu_wait(void);
extern "C" IOService *native_gop_presenter_create(void);
extern "C" void native_gop_presenter_set_source(IOService *, IOService *);
extern "C" bool native_gop_gpu_offer(IOService *, void *, IOMemoryDescriptor *, uint64_t,
                                     uint32_t, uint32_t, uint32_t);
extern "C" bool native_gop_gpu_offer_token(IOService *, void *, uint64_t, IOMemoryDescriptor *, uint64_t,
                                           uint32_t, uint32_t, uint32_t);
extern "C" void marble_gop_static_init(void) __asm__("__GLOBAL__sub_I_NativeGOPPresenter.cpp");
static IOService *gpuPresenter;
extern "C" void native_keyevents_start(void);
extern "C" void native_marble_touch_report(char *, unsigned);
extern "C" void native_gop_scanout_restore(void);
extern "C" void native_legacy_direct_snapshot(void);
extern "C" uint64_t native_legacy_surface_width(OSObject *), native_legacy_surface_height(OSObject *);
extern "C" uint64_t native_legacy_surface_stride(OSObject *), native_legacy_surface_allocation(OSObject *);
extern "C" uint32_t native_legacy_surface_format(OSObject *), native_legacy_surface_planes(OSObject *);
extern "C" IOReturn native_marble_panel_set_refresh(uint32_t);
extern "C" bool native_legacy_set_refresh_properties(void *);
extern "C" char native_root_block_panic_text[];
extern "C" {
extern volatile uint32_t marble_vrr_diag[8];
extern volatile uint32_t marble_vrr_publish[4];
extern volatile uint32_t marble_panel_mode_state[12];
extern volatile uint64_t marble_scanout_state[17];
extern volatile uint32_t marble_scanout_snapshot_state[4];
extern volatile uint32_t marble_display_snapshot_diag[8];
void marble_vrr_report(char *, unsigned) __attribute__((weak_import));
}
static unsigned displayRefreshHz;
static unsigned displayMaxRefreshHz;
static MarbleRefreshPublication displayPublication;
static volatile bool splashStarted, splashStop, splashActive;
static uint32_t splashWidth, splashHeight, splashRowBytes;
static uintptr_t splashFb;
static void appleSplashWorker(void *, wait_result_t);

extern "C" unsigned native_legacy_refresh_hz(void) { return __atomic_load_n(&displayRefreshHz, __ATOMIC_RELAXED); }
// NativeLegacyDisplay::getRefreshAttributes() reads this for the interval it
// publishes in IOMFBDisplayRefresh. It must track the live panel rate so a VRR
// switch updates the compositor's pacing.
extern "C" unsigned native_marble_get_max_refresh_hz(void) { return __atomic_load_n(&displayRefreshHz, __ATOMIC_RELAXED); }
extern "C" void native_marble_set_current_refresh_hz(unsigned hz) {
    if (marble_refresh_hz_valid(hz))
        __atomic_store_n(&displayRefreshHz, hz, __ATOMIC_RELEASE);
}

extern "C" {
volatile uint32_t marble_display_stage, marble_display_registered, marble_display_clients;
static bool consoleReleased;
volatile uint32_t marble_display_features[4];
volatile uint32_t marble_display_transfers, marble_display_retirements, marble_display_frames;
volatile uint32_t marble_display_swap_stage, marble_display_validation, marble_display_rejections;
uint32_t marble_display_rejected_request[24];
extern volatile uint32_t native_legacy_surfaces[14], native_legacy_direct[14];
volatile uint64_t marble_display_mapping, marble_display_bytes, marble_display_copy_ticks;
uint32_t *marble_display_pixels;
uint32_t marble_display_geometry[3];
uint32_t marble_display_snapshot_ready;
uint64_t marble_display_timing[17];
volatile uint32_t marble_display_timing_state, marble_display_timing_error;
char marble_touch_status[256];
volatile uint64_t marble_display_frame[6], marble_display_surface[7];
volatile uint32_t marble_display_pm[3], marble_display_vsync[2];
volatile uint32_t marble_display_refresh[4];
volatile uint32_t marble_display_snapshot_state[4];
volatile int marble_display_client_status, marble_display_transfer_status;
struct MarbleDisplayTrace { uint32_t event, pid, count; uint64_t values[12]; };
MarbleDisplayTrace marble_display_trace[256];
uint32_t marble_display_trace_count;


__attribute__((noreturn)) void native_legacy_backend_guard(unsigned slot, void *object, void *caller)
{
    panic("MarbleDisplay: backend slot %u object %p caller %p", slot, object, caller);
}

bool native_legacy_gop_mapping_observed(IOService *, IOMemoryMap *mapping, uint32_t width, uint32_t height)
{
    __atomic_store_n(&consoleReleased, false, __ATOMIC_RELEASE);
    marble_display_mapping = mapping->getVirtualAddress();
    marble_display_bytes = mapping->getLength();
    PE_Video video = {};
    if (PE_current_console(&video)) return false;
    marble_display_pixels = static_cast<uint32_t *>(IOMallocZero(mapping->getLength()));
    if (!marble_display_pixels) return false;
    marble_display_geometry[0] = width;
    marble_display_geometry[1] = height;
    marble_display_geometry[2] = static_cast<uint32_t>(video.v_rowBytes);
    IOLog("MarbleDisplay: GOP %ux%u physical %llx bytes %llu\n", width, height,
          mapping->getPhysicalAddress(), mapping->getLength());
    bool expected = false;
    if (!marble_display_transfers && !native_legacy_direct[0] &&
        __atomic_compare_exchange_n(&splashStarted, &expected, true, false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) {
        splashFb = marble_display_mapping;
        splashWidth = width;
        splashHeight = height;
        splashRowBytes = static_cast<uint32_t>(video.v_rowBytes);
        __atomic_store_n(&splashStop, false, __ATOMIC_RELEASE);
        __atomic_store_n(&splashActive, true, __ATOMIC_RELEASE);
        thread_t worker = nullptr;
        if (!kernel_thread_start(appleSplashWorker, nullptr, &worker)) {
            thread_deallocate(worker);
        } else {
            __atomic_store_n(&splashActive, false, __ATOMIC_RELEASE);
        }
    }
    return true;
}

extern "C" bool native_gop_scanout_snapshot(void *, uint64_t);
extern "C" bool native_gop_scanout_active(void);

static void appleSplashWorker(void *, wait_result_t)
{
    uint32_t shown = 380u;
    uint64_t startTicks = 0, freq = 19200000ULL;
    __asm__ volatile("isb\n\tmrs %0, cntpct_el0\n\tmrs %1, cntfrq_el0" : "=r"(startTicks), "=r"(freq));
    if (!freq) freq = 19200000ULL;

    auto shouldStop = []() -> bool {
        return __atomic_load_n(&splashStop, __ATOMIC_ACQUIRE) ||
               __atomic_load_n(&consoleReleased, __ATOMIC_ACQUIRE) ||
               marble_display_transfers > 0 ||
               native_legacy_direct[0] > 0 ||
               native_gop_scanout_active() ||
               native_root_block_panic_text[0] != 0;
    };

    if (!shouldStop() && splashFb && splashWidth && splashHeight && splashRowBytes >= splashWidth * 4u) {
        marble_apple_splash_draw_full(reinterpret_cast<volatile uint32_t *>(splashFb),
            splashWidth, splashHeight, splashRowBytes, shown, 1);
    }

    while (!shouldStop()) {
        uint64_t now = 0;
        __asm__ volatile("isb\n\tmrs %0, cntpct_el0" : "=r"(now));
        uint64_t elapsedMs = ((now - startTicks) * 1000ULL) / freq;
        // Smooth ease-out curve from 38% toward 93% over ~18 s; stops immediately on first compositor frame.
        uint32_t target = 380u;
        if (elapsedMs < 18000ULL) {
            uint64_t inv = 18000ULL - elapsedMs;
            uint64_t frac = 1000ULL - (inv * inv) / (18000ULL * 18ULL);
            target = 380u + static_cast<uint32_t>((550ULL * frac) / 1000ULL);
        } else {
            uint64_t extra = (elapsedMs - 18000ULL) / 4000ULL;
            if (extra > 40ULL) extra = 40ULL;
            target = 930u + static_cast<uint32_t>(extra);
        }
        if (target > 970u) target = 970u;
        if (target > shown) {
            shown = target;
            if (shouldStop()) break;
            marble_apple_splash_draw_bar(reinterpret_cast<volatile uint32_t *>(splashFb),
                splashWidth, splashHeight, splashRowBytes, shown, 1);
        }
        IOSleep(33);
    }
    __atomic_store_n(&splashActive, false, __ATOMIC_RELEASE);
    thread_terminate(current_thread());
}
void native_marble_display_snapshot(void)
{
    native_marble_touch_report(marble_touch_status, sizeof(marble_touch_status));
    __atomic_add_fetch(&marble_display_snapshot_state[0], 1u, __ATOMIC_RELAXED);
    if (!marble_display_mapping || !marble_display_pixels) {
        __atomic_store_n(&marble_display_snapshot_state[1], uint32_t(MARBLE_DISPLAY_SNAPSHOT_NONE), __ATOMIC_RELAXED);
        __atomic_store_n(&marble_display_snapshot_state[2], 0u, __ATOMIC_RELAXED);
        return;
    }
    const bool ring = native_gop_scanout_snapshot(marble_display_pixels, marble_display_bytes);
    __atomic_store_n(&marble_display_snapshot_state[1], marble_display_snapshot_path(ring), __ATOMIC_RELAXED);
    __atomic_store_n(&marble_display_snapshot_state[3], __atomic_load_n(&marble_scanout_snapshot_state[0], __ATOMIC_RELAXED), __ATOMIC_RELAXED);
    bool valid = true;
    if (!ring) {
        native_legacy_direct_snapshot();
        // Diag 0 is a completed direct/UBWC writeback frame and 1 is the boot
        // console fallback. Other codes mean the frame was not captured and the
        // boot mapping must not be republished as current pixels.
        const uint32_t diag = __atomic_load_n(&marble_display_snapshot_diag[0], __ATOMIC_RELAXED);
        if (diag == 0u || diag == 1u) {
            const volatile uint32_t *source = reinterpret_cast<const volatile uint32_t *>(marble_display_mapping);
            for (uint64_t i = 0; i < marble_display_bytes / 4; ++i) marble_display_pixels[i] = source[i];
        } else {
            valid = false;
        }
    }
    if (!valid) {
        __atomic_store_n(&marble_display_snapshot_state[2], 0u, __ATOMIC_RELAXED);
        return;
    }
    // RootStage invalidates its cache lines before reading this buffer. Write
    // the rendered pixels back to the point of coherency before acknowledging.
    const uintptr_t start = reinterpret_cast<uintptr_t>(marble_display_pixels);
    const uintptr_t end = start + marble_display_bytes;
    for (uintptr_t line = start & ~uintptr_t(63); line < end; line += 64)
        __asm__ volatile("dc cvac, %0" :: "r"(line) : "memory");
    __asm__ volatile("dsb sy" ::: "memory");
    __atomic_store_n(&marble_display_snapshot_state[2], 1u, __ATOMIC_RELAXED);
    marble_display_snapshot_ready = 1;
}

static void displayTimingWorker(void *, wait_result_t)
{
    // Marble's DT places the two DSI interfaces at MDSS+0x36000/0x37000.
    // A copied or directly scanned frame establishes the display path.
    auto *memory = IODeviceMemory::withRange(0xae00000, 0x38000);
    auto *mapping = memory ? memory->map(kIOMapAnywhere | kIOMapInhibitCache) : nullptr;
    OSSafeReleaseNULL(memory);
    if (!mapping) {
        marble_display_timing_error = kIOReturnNoMemory;
        __atomic_store_n(&marble_display_timing_state, 3U, __ATOMIC_RELEASE);
        thread_terminate(current_thread());
        return;
    }
    static constexpr uint32_t offsets[] = {0x26c, 0, 0xa8, 0xac, 0xb0, 8, 0xc};
    const auto *registers = reinterpret_cast<const volatile uint32_t *>(mapping->getVirtualAddress());
    uint64_t result[17] = {};
    __asm__ volatile("isb\n\tmrs %0, cntpct_el0\n\tmrs %1, cntfrq_el0" : "=r"(result[0]), "=r"(result[1]));
    for (unsigned interface = 0; interface < 2; ++interface)
        for (unsigned index = 0; index < 7; ++index)
            result[2 + interface * 7 + index] = registers[(0x36000 + interface * 0x1000 + offsets[index]) / 4];
    __asm__ volatile("dsb sy\n\tisb\n\tmrs %0, cntpct_el0" : "=r"(result[16]) :: "memory");
    memcpy(marble_display_timing, result, sizeof(result));
    mapping->release();
    __atomic_store_n(&marble_display_timing_state, 2U, __ATOMIC_RELEASE);
    thread_terminate(current_thread());
}

void native_marble_display_timing_request(void)
{
    unsigned authorized = 0;
    if (!PE_parse_boot_argn("marble-display-mmio", &authorized, sizeof(authorized)) || authorized != 1) {
        marble_display_timing_error = kIOReturnNotPermitted;
        __atomic_store_n(&marble_display_timing_state, 3U, __ATOMIC_RELEASE);
        return;
    }
    if (!marble_display_transfers && !native_legacy_direct[0] && !native_gop_scanout_active()) {
        marble_display_timing_error = kIOReturnNotReady;
        __atomic_store_n(&marble_display_timing_state, 3U, __ATOMIC_RELEASE);
        return;
    }
    uint32_t previous = __atomic_load_n(&marble_display_timing_state, __ATOMIC_ACQUIRE);
    if (previous == 1 || !__atomic_compare_exchange_n(&marble_display_timing_state, &previous, 1U,
        false, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) return;
    marble_display_timing_error = 0;
    thread_t worker;
    kern_return_t status = kernel_thread_start(displayTimingWorker, nullptr, &worker);
    if (!status) thread_deallocate(worker);
    else {
        marble_display_timing_error = status;
        __atomic_store_n(&marble_display_timing_state, 3U, __ATOMIC_RELEASE);
    }
}

static IOService *mainPowerDisplay;

static void marblePublishDisplayDiagnostics(IOService *display)
{
    if (!display) return;
    uint32_t vrr[8];
    for (unsigned i = 0; i < 8; ++i) vrr[i] = __atomic_load_n(&marble_vrr_diag[i], __ATOMIC_RELAXED);
    display->setProperty("MarbleVrrDiag", static_cast<void *>(vrr), sizeof(vrr));
    uint32_t pub[4];
    for (unsigned i = 0; i < 4; ++i) pub[i] = __atomic_load_n(&marble_vrr_publish[i], __ATOMIC_RELAXED);
    display->setProperty("MarbleVrrPublish", static_cast<void *>(pub), sizeof(pub));
    uint32_t mode[12];
    for (unsigned i = 0; i < 12; ++i) mode[i] = __atomic_load_n(&marble_panel_mode_state[i], __ATOMIC_RELAXED);
    display->setProperty("MarblePanelModeState", static_cast<void *>(mode), sizeof(mode));
    uint64_t scanout[17];
    for (unsigned i = 0; i < 17; ++i) scanout[i] = __atomic_load_n(&marble_scanout_state[i], __ATOMIC_RELAXED);
    display->setProperty("MarbleScanoutState", static_cast<void *>(scanout), sizeof(scanout));
    uint32_t snap[4];
    for (unsigned i = 0; i < 4; ++i) snap[i] = __atomic_load_n(&marble_display_snapshot_state[i], __ATOMIC_RELAXED);
    display->setProperty("MarbleDisplaySnapshotState", static_cast<void *>(snap), sizeof(snap));
    uint32_t refresh[4];
    for (unsigned i = 0; i < 4; ++i) refresh[i] = __atomic_load_n(&marble_display_refresh[i], __ATOMIC_RELAXED);
    display->setProperty("MarbleDisplayRefresh", static_cast<void *>(refresh), sizeof(refresh));
    if (marble_vrr_report) {
        char text[256] = {};
        marble_vrr_report(text, sizeof(text));
        if (text[0]) display->setProperty("MarbleVrrStatus", text);
    }
}

// Republish IOMFBDisplayRefresh and the display diagnostics after a VRR switch.
extern "C" bool native_marble_publish_refresh(unsigned hz)
{
    if (!marble_refresh_publication_update(&displayPublication, hz)) return false;
    __atomic_store_n(&displayRefreshHz, displayPublication.hz, __ATOMIC_RELEASE);
    __atomic_store_n(&marble_display_refresh[0], displayPublication.hz, __ATOMIC_RELAXED);
    __atomic_store_n(&marble_display_refresh[1], uint32_t(displayPublication.interval_fixed), __ATOMIC_RELAXED);
    __atomic_store_n(&marble_display_refresh[2], uint32_t(displayPublication.interval_fixed >> 32), __ATOMIC_RELAXED);
    IOService *display = __atomic_load_n(&mainPowerDisplay, __ATOMIC_ACQUIRE);
    const bool republished = display && native_legacy_set_refresh_properties(display);
    __atomic_store_n(&marble_display_refresh[3], republished ? 1u : 0u, __ATOMIC_RELAXED);
    __atomic_add_fetch(&marble_vrr_publish[2], 1u, __ATOMIC_RELAXED);
    if (republished) __atomic_add_fetch(&marble_vrr_publish[0], 1u, __ATOMIC_RELAXED);
    else __atomic_add_fetch(&marble_vrr_publish[1], 1u, __ATOMIC_RELAXED);
    __atomic_store_n(&marble_vrr_publish[3], republished ? 1u : 0u, __ATOMIC_RELAXED);
    marblePublishDisplayDiagnostics(display);
    return republished;
}

extern "C" void native_marble_display_backlight_state(bool);
extern "C" void native_marble_cpu_display_power(bool) __attribute__((weak_import));
extern "C" void native_marble_wifi_display_power(bool) __attribute__((weak_import));
extern "C" void marble_battery_display_power(bool) __attribute__((weak_import));
extern "C" void marble_ssc_display_power(int) __attribute__((weak_import));
void native_marble_display_backlight_state(bool on)
{
    if (native_marble_cpu_display_power) native_marble_cpu_display_power(on);
    if (native_marble_wifi_display_power) native_marble_wifi_display_power(on);
    if (marble_battery_display_power) marble_battery_display_power(on);
    if (marble_ssc_display_power) marble_ssc_display_power(on ? 1 : 0);
    if (&native_marble_vrr_display_power) native_marble_vrr_display_power(on);
    // 22H384 PLDisplayAgent registers its legacy power interest on the
    // service returned by IOMobileFramebufferGetMainDisplay.
    if (mainPowerDisplay) mainPowerDisplay->messageClients(on?0xe0014100u:0xe0014101u);
}

void native_legacy_registration_observed(IOService *display)
{
    if (!mainPowerDisplay) mainPowerDisplay=display;
    ++marble_display_registered;
    IOLog("MarbleDisplay: registered %s\n", display->getName());
}

void native_legacy_swap_stage(unsigned stage) { marble_display_swap_stage = stage; }
void native_legacy_client_enter(task_t, uint32_t type)
{
    ++marble_display_clients;
    IOLog("MarbleDisplay: client type %u\n", type);
}
namespace {
// IOUserClient2022 puts a panic stub at slot 168 (legacy externalMethod) and
// dispatches 3-arg externalMethod(selector, args) through slot 186 (+0x5d0).
using FbExternalMethodFn = IOReturn (*)(IOUserClient *, uint32_t, IOExternalMethodArguments *);
constexpr unsigned kFbClientExternalSlot = 186;
constexpr uint16_t kFbClientVptrDiv = 0xcda1;
#if __has_feature(ptrauth_calls)
static const uint16_t kFbClientSlotDiversity[188] = {
    0x3771,0x56b7,0xbaa2,0x3607,0x2e4a,0x3a87,0x89a9,0xfffc,0xfc74,0x5635,0xbe60,0x32e5,
    0x9209,0x4a6a,0xedc5,0x5c68,0x6a10,0x7a2a,0xaf75,0x137e,0x0655,0x43aa,0x12e9,0x4578,
    0x4275,0xff53,0x1814,0x122e,0x13f6,0x1d35,0xacb1,0x7eb0,0x1262,0x82eb,0x164e,0x37a5,
    0xb659,0x6c51,0xa20f,0xb3b6,0x6bcb,0x5a20,0x5062,0x00d7,0x7c85,0x8a26,0x3539,0x688b,
    0x1e60,0x1955,0x0689,0xc256,0xa383,0xf021,0x1f0a,0xb4bb,0x8ffc,0xb5b9,0x8764,0x5d96,
    0x80d9,0x0c9c,0x5d0a,0xcbcc,0x617d,0x848a,0x2312,0x3540,0xc257,0x3025,0x9fc2,0x5038,
    0xc666,0x6cc3,0x550c,0xa19a,0xa51b,0x4577,0x573c,0x1a4e,0x6c3d,0xb049,0xc4b2,0xc90d,
    0x7d59,0x4897,0x3c68,0xb085,0x4529,0x639f,0xccfb,0x55eb,0xe933,0xaec3,0x5ec5,0x5219,
    0xc6b2,0x8a43,0x4a20,0xd9f2,0x981a,0xa27f,0xc4f9,0x6b87,0x60a1,0x7e78,0x36aa,0x86ef,
    0x9be9,0x7318,0x93b7,0x638e,0x61a6,0x9175,0x136b,0xdb58,0x4a31,0x0988,0x5393,0xabe0,
    0x0ad9,0x6c99,0xd52d,0xe213,0x308f,0xd78d,0x3a1d,0xa390,0x240b,0x1b89,0x8d3c,0x2652,
    0x7f14,0x0759,0x63c4,0x800f,0x9cc2,0x02ac,0x785f,0xcc6b,0x82cd,0x808e,0x37ce,0xa4c7,
    0xe8de,0xa343,0x4bc0,0xf8a6,0xac7f,0x7974,0xea1b,0x4b35,0x9eb4,0x595a,0x5b2b,0x699e,
    0x2b52,0xf40e,0x0ddb,0x0f88,0x8700,0x36c3,0x058e,0xf16e,0x3a71,0xda1e,0x10b6,0x8654,
    0xb352,0xa03f,0xbde5,0x5cf5,0x18b8,0xea14,0x3e51,0xbcef,0xfd2b,0xc1ba,0x02d4,0xee4f,
    0x3565,0xb50c,0xbdaa,0xbc5e,0xea23,0x2bcb,0x5d9d,0x8be7,
};
static constexpr unsigned kFbClientSlots = sizeof(kFbClientSlotDiversity) / sizeof(kFbClientSlotDiversity[0]);
static void **gFbClientVtable = nullptr;
static FbExternalMethodFn gOrigFbExternal = nullptr;
static uint32_t gSel69Logged = 0;
static uint32_t gFbWrapLogged = 0;

static IOReturn wrappedFbExternalMethod(IOUserClient *client, uint32_t selector,
                                        IOExternalMethodArguments *args)
{
    IOReturn status = gOrigFbExternal ? gOrigFbExternal(client, selector, args)
                                      : kIOReturnNotAttached;
    if (selector == 69 && status != kIOReturnSuccess && args) {
        // Verified against IOMobileFramebufferUserClient dispatch entry 69:
        // structureInput at +0x30, structureInputSize at +0x38, matrixType at +0x80.
        const auto *raw = reinterpret_cast<const uint8_t *>(args);
        const void *structIn = nullptr;
        uint32_t structSize = 0;
        memcpy(&structIn, raw + 0x30, sizeof(structIn));
        memcpy(&structSize, raw + 0x38, sizeof(structSize));
        if (structIn && structSize == 136) {
            uint32_t matrixType = 0;
            memcpy(&matrixType, static_cast<const uint8_t *>(structIn) + 128, sizeof(matrixType));
            if (matrixType == 2 &&
                (status == kIOReturnUnsupported || status == kIOReturnUnsupportedMode ||
                 status == kIOReturnBadArgument || status == kIOReturnError)) {
                if (__atomic_exchange_n(&gSel69Logged, 1u, __ATOMIC_ACQ_REL) == 0u) {
                    IOLog("MarbleDisplay: sel69 matrixType=2 status=%x -> 0\n", status);
                }
                status = kIOReturnSuccess;
            }
        }
    }
    return status;
}

static void installFbClientWrapper(IOUserClient *client)
{
    if (!client) return;
    const OSMetaClass *meta = client->getMetaClass();
    const char *name = meta ? meta->getClassName() : nullptr;
    if (!name || strcmp(name, "IOMobileFramebufferUserClient") != 0) return;
    void **copy = __atomic_load_n(&gFbClientVtable, __ATOMIC_ACQUIRE);
    if (!copy) {
        void **table = reinterpret_cast<void **>(ptrauth_auth_data(
            *reinterpret_cast<void **>(client),
            ptrauth_key_process_independent_data,
            ptrauth_blend_discriminator(client, kFbClientVptrDiv)));
        copy = static_cast<void **>(IOMalloc(kFbClientSlots * sizeof(void *)));
        if (!copy) return;
        for (unsigned i = 0; i < kFbClientSlots; ++i) {
            void *entry = table[i];
            void *fn = entry ? ptrauth_strip(entry, ptrauth_key_function_pointer) : nullptr;
            if (!entry || ptrauth_sign_unauthenticated(
                    fn, ptrauth_key_function_pointer,
                    ptrauth_blend_discriminator(&table[i], kFbClientSlotDiversity[i])) != entry) {
                IOLog("MarbleDisplay: fb client vtable mismatch at slot %u\n", i);
                IOFree(copy, kFbClientSlots * sizeof(void *));
                return;
            }
            if (i == kFbClientExternalSlot) {
                __atomic_store_n(&gOrigFbExternal,
                    reinterpret_cast<FbExternalMethodFn>(
                        ptrauth_sign_unauthenticated(fn, ptrauth_key_function_pointer, 0)),
                    __ATOMIC_RELEASE);
                fn = ptrauth_strip(reinterpret_cast<void *>(&wrappedFbExternalMethod),
                                   ptrauth_key_function_pointer);
            }
            copy[i] = ptrauth_sign_unauthenticated(
                fn, ptrauth_key_function_pointer,
                ptrauth_blend_discriminator(&copy[i], kFbClientSlotDiversity[i]));
        }
        void **expected = nullptr;
        if (!__atomic_compare_exchange_n(&gFbClientVtable, &expected, copy, false,
                                         __ATOMIC_RELEASE, __ATOMIC_ACQUIRE)) {
            IOFree(copy, kFbClientSlots * sizeof(void *));
            copy = expected;
        }
    }
    *reinterpret_cast<void **>(client) = ptrauth_sign_unauthenticated(
        copy, ptrauth_key_process_independent_data,
        ptrauth_blend_discriminator(client, kFbClientVptrDiv));
    if (__atomic_exchange_n(&gFbWrapLogged, 1u, __ATOMIC_ACQ_REL) == 0u) {
        IOLog("MarbleDisplay: fb client slot %u wrapped\n", kFbClientExternalSlot);
    }
}
#else
static void installFbClientWrapper(IOUserClient *) {}
#endif
} // namespace

void native_legacy_client_observed(IOReturn status, IOUserClient *client)
{
    if (status == kIOReturnSuccess && client) installFbClientWrapper(client);
    marble_display_client_status = status;
    IOLog("MarbleDisplay: client status %x\n", status);
}
void native_legacy_pm_observed(unsigned stage, IOReturn status, unsigned long ordinal)
{
    if (stage == 3) __atomic_store_n(&consoleReleased, false, __ATOMIC_RELEASE);
    marble_display_pm[0] = stage; marble_display_pm[1] = status; marble_display_pm[2] = static_cast<uint32_t>(ordinal);
}
void native_legacy_frame_observed(unsigned kind, uint64_t count, uint64_t minx, uint64_t miny, uint64_t maxx, uint64_t maxy)
{
    ++marble_display_frames;
    const uint64_t values[] = {kind, count, minx, miny, maxx, maxy};
    for (unsigned i = 0; i < 6; ++i) marble_display_frame[i] = values[i];
}
void native_legacy_frame_colors_observed(const uint32_t *colors, const uint64_t *counts, uint64_t other)
{
    IOLog("MarbleDisplay: frame %u color %x pixels %llu other %llu\n",
          marble_display_frames, colors[0], counts[0], other);
}
void native_legacy_swap_validation_observed(bool accepted, unsigned reason, const void *request, const void *surface)
{
    if(accepted)native_marble_input_swap_begin(request);
    marble_display_validation = reason & 255u;
    if (!accepted) {
        ++marble_display_rejections;
        if (request && marble_display_rejections <= 3) {
            const auto *bytes = static_cast<const uint8_t *>(request);
            const unsigned layer = reason >> 16;
            const unsigned delta = layer < 4 ? layer * 16 : 0;
            const unsigned src = kRequestRect0 + delta, dst = kRequestRect1 + delta;
            const unsigned offsets[] = {src,src+4,src+8,src+12,dst,dst+4,dst+8,dst+12,
                kRequestMasks,kRequestMasks+4,kRequestMasks+8,kRequestOptions,kRequestOptions+4,
                kRequestOptions+8,kRequestDims,kRequestDims+4};
            memset(marble_display_rejected_request, 0, sizeof(marble_display_rejected_request));
            marble_display_rejected_request[0] = reason;
            for (unsigned i = 0; i < 16; ++i) memcpy(&marble_display_rejected_request[i+1], bytes+offsets[i], 4);
            if (surface && const_cast<OSObject *>(static_cast<const OSObject *>(surface))->metaCast("IOSurface")) {
                OSObject *object = const_cast<OSObject *>(static_cast<const OSObject *>(surface));
                marble_display_rejected_request[17] = static_cast<uint32_t>(native_legacy_surface_width(object));
                marble_display_rejected_request[18] = static_cast<uint32_t>(native_legacy_surface_height(object));
                marble_display_rejected_request[19] = native_legacy_surface_format(object);
                marble_display_rejected_request[20] = native_legacy_surface_planes(object);
                marble_display_rejected_request[21] = static_cast<uint32_t>(native_legacy_surface_stride(object));
                marble_display_rejected_request[22] = static_cast<uint32_t>(native_legacy_surface_allocation(object));
            }
            IOLog("MarbleDisplay: geometry reason=%u detail=%u layer=%u rect0=%u,%u,%u,%u rect1=%u,%u,%u,%u masks=%x/%x/%x options=%x/%x/%x size=%ux%u format=%08x planes=%u\n",
                reason & 255u, (reason >> 8) & 255u, layer, marble_display_rejected_request[1], marble_display_rejected_request[2], marble_display_rejected_request[3], marble_display_rejected_request[4],
                marble_display_rejected_request[5], marble_display_rejected_request[6], marble_display_rejected_request[7], marble_display_rejected_request[8],
                marble_display_rejected_request[9], marble_display_rejected_request[10], marble_display_rejected_request[11],
                marble_display_rejected_request[12], marble_display_rejected_request[13], marble_display_rejected_request[14],
                marble_display_rejected_request[15], marble_display_rejected_request[16], marble_display_rejected_request[19], marble_display_rejected_request[20]);
        }
    }
}
void native_legacy_surface_rejected(uint64_t width, uint64_t height, uint32_t format, uint32_t planes,
                                    uint64_t stride, uint64_t allocation, uint64_t bytes)
{
    const uint64_t values[] = {width, height, format, planes, stride, allocation, bytes};
    for (unsigned i = 0; i < 7; ++i) marble_display_surface[i] = values[i];
    IOLog("MarbleDisplay: rejected surface %llux%llu format %x stride %llu\n", width, height, format, stride);
}
bool native_legacy_prepare_scanout(void)
{
    // Switching the console takes the screen lock. Transfer ownership once
    // per display power transition, including the first swap after resume.
    if (!__atomic_load_n(&consoleReleased, __ATOMIC_ACQUIRE)) {
        __atomic_store_n(&splashStop, true, __ATOMIC_RELEASE);
        for (unsigned i = 0; i < 40 && __atomic_load_n(&splashActive, __ATOMIC_ACQUIRE); ++i)
            IOSleep(5);
        PE_initialize_console(nullptr, kPEDisableScreen);
        __atomic_store_n(&consoleReleased, true, __ATOMIC_RELEASE);
    }
    return true;
}
extern volatile uint32_t native_ufs_dpu_state;
void native_legacy_transfer_observed(IOReturn status, const void *, uint64_t bytes)
{
    ++marble_display_transfers; marble_display_transfer_status = status;
    if (status || marble_display_transfers == 1)
        IOLog("MarbleDisplay: transfer %u status %x bytes %llu dpu=%x direct=%u fallback=%u\n",
              marble_display_transfers, status, bytes, native_ufs_dpu_state, native_legacy_direct[0], native_legacy_direct[7]);
}
void native_legacy_copy_timing_observed(uint64_t ticks, uint64_t) { marble_display_copy_ticks += ticks; }
void native_legacy_retirement_observed(IOService *) { ++marble_display_retirements; }
bool native_legacy_gpu_offer(void *display, IOMemoryDescriptor *memory, uint64_t stride,
                             uint32_t width, uint32_t height, uint32_t format)
{
    const bool offered = gpuPresenter && native_gop_gpu_offer(gpuPresenter, display, memory, stride, width, height, format);
    if (!offered) native_gop_scanout_restore();
    return offered;
}
volatile int marble_display_fallback_status;
void native_legacy_gpu_fallback_observed(int status) { marble_display_fallback_status = status; }
bool native_legacy_gpu_offer_token(void *display, uint64_t tag, IOMemoryDescriptor *memory, uint64_t stride,
                                  uint32_t width, uint32_t height, uint32_t format)
{
    const bool offered = gpuPresenter && native_gop_gpu_offer_token(gpuPresenter, display, tag,
        memory, stride, width, height, format);
    if (!offered) native_gop_scanout_restore();
    return offered;
}
void native_legacy_vsync_observed(unsigned event, unsigned hz)
{
    marble_display_vsync[0] = event; marble_display_vsync[1] = hz;
}

void native_marble_display_start(void)
{
    marble_display_stage = 1;
    kern_return_t status = OSKextLoadKextWithIdentifier("com.apple.iokit.IOMobileGraphicsFamily");
    if (status) panic("MarbleDisplay: family load %x", status);
    void *handle = OSMetaClass::preModLoad(g_kernel_kmod_info.name);
    if (!handle) panic("MarbleDisplay: class initialization unavailable");
    native_marble_display_init();
    status = OSMetaClass::postModLoad(handle);
    if (status) panic("MarbleDisplay: class registration %x", status);
    status = OSKextLoadKextWithIdentifier("com.apple.iokit.IOSurface");
    if (status) panic("MarbleDisplay: IOSurface load %x", status);
    OSDictionary *matching = IOService::nameMatching("IOCoreSurfaceRoot");
    IOService *surface = matching ? IOService::waitForMatchingService(matching, 5000000000ULL) : nullptr;
    if (!surface) panic("MarbleDisplay: IOSurface root unavailable");
    surface->release(); matching->release();
    PE_Video video = {};
    if (PE_current_console(&video) || !video.v_baseAddr || !video.v_width || !video.v_height ||
        video.v_depth != 32 || video.v_rotate || video.v_rowBytes < video.v_width * 4 ||
        video.v_rowBytes > UINT64_MAX / video.v_height)
        panic("MarbleDisplay: GOP handoff invalid");
    marble_display_stage = 2;
    IOPlatformDevice *nub = new IOPlatformDevice;
    IOService *parent = IOService::getPlatform();
    IODeviceMemory *memory = IODeviceMemory::withRange(video.v_baseAddr, video.v_rowBytes * video.v_height);
    OSArray *ranges = OSArray::withCapacity(2);
    if (!nub || !parent || !memory || !ranges || !nub->init()) panic("MarbleDisplay: provider allocation");
    ranges->setObject(memory);
    marble_add_surface_region(ranges);
    nub->setDeviceMemory(ranges); nub->setName("NativeGOPFramebuffer");
    ranges->release(); memory->release();
    IORegistryEntry *chosen = IORegistryEntry::fromPath("/chosen", gIODTPlane);
    OSData *pitch = chosen ? OSDynamicCast(OSData, chosen->getProperty("dot-pitch")) : nullptr;
    if (pitch && pitch->getLength() == sizeof(uint32_t)) nub->setProperty("dot-pitch", pitch);
    OSData *size = chosen ? OSDynamicCast(OSData, chosen->getProperty("marble-display-size")) : nullptr;
    uint32_t overrideW = 0, overrideH = 0;
    if (PE_parse_boot_argn("marble-canvas-w", &overrideW, sizeof(overrideW)) &&
        PE_parse_boot_argn("marble-canvas-h", &overrideH, sizeof(overrideH)) &&
        overrideW >= 320u && overrideW <= 4096u && overrideH >= 320u && overrideH <= 4096u) {
        uint32_t overrideSize[2] = {overrideW, overrideH};
        nub->setProperty("marble-display-size", overrideSize, sizeof(overrideSize));
        IOLog("MarbleDisplay: canvas override %ux%u\n", overrideW, overrideH);
    } else if (size && size->getLength() == 2 * sizeof(uint32_t)) {
        nub->setProperty("marble-display-size", size);
    }
    OSSafeReleaseNULL(chosen);
    if (!nub->attach(parent) || !nub->start(parent)) panic("MarbleDisplay: provider start");
    nub->registerService(kIOServiceSynchronous);
    IORegistryEntry *armio = IORegistryEntry::fromPath("/arm-io", gIODTPlane);
    const char type[] = "display-subsystem";
    OSData *data = OSData::withBytes(type, sizeof(type));
    if (!armio || !data || !nub->setProperty("device_type", data)) panic("MarbleDisplay: device tree provider");
    nub->setName("gop-display", gIODTPlane);
    if (!nub->attachToParent(armio, gIODTPlane)) panic("MarbleDisplay: device tree attach");
    data->release(); armio->release();
    IOService *display = native_legacy_display_allocate();
    if (!display || !display->init()) panic("MarbleDisplay: display initialization");
    OSString *grant = OSString::withCString("backboardd,SpringBoard,PosterBoard,audiomxd,mediaplaybackd,splashboardd");
    if (!grant || !display->setProperty("NativeSandboxGrantProcess", grant)) panic("MarbleDisplay: access policy");
    grant->release();
    // Report registered sources separately from board features with working providers.
    const MarbleDisplayFeatureState features = marble_display_feature_state(1, 1, 0, 1, 0, 0);
    marble_display_features[0] = features.features;
    marble_display_features[1] = features.sources;
    marble_display_features[2] = features.sensor_state;
    marble_display_features[3] = features.color_pipeline;
    display->setProperty("marble-display-features", features.features, 32);
    display->setProperty("marble-display-feature-sources", features.sources, 32);
    display->setProperty("marble-ambient-light-state", features.sensor_state, 32);
    display->setProperty("marble-color-pipeline", "compositor");
    unsigned requestedHz = 0;
    PE_parse_boot_argn("sheng-vsync", &requestedHz, sizeof(requestedHz));
    // Boot firmware leaves the panel at 60 Hz. Publish a higher cadence
    // only after the panel timing transaction completes.
    displayRefreshHz = requestedHz ? 60 : 0;
    displayMaxRefreshHz = displayRefreshHz;
    if (requestedHz == 90 || requestedHz == 120) {
        const IOReturn mode = native_marble_panel_set_refresh(requestedHz);
        if (mode == kIOReturnSuccess) {
            displayRefreshHz = requestedHz;
            displayMaxRefreshHz = requestedHz;
        }
        IOLog("MarbleDisplay: panel request %u Hz, presentation %u Hz, status %x\n",
              requestedHz, displayRefreshHz, mode);
    }
    if (displayMaxRefreshHz == 120u) {
        // libMobileGestalt's SupportsPerseus reads a 4-byte supports-apt property from
        // IODeviceTree:/arm-io/disp0. It gates both Accessibility's LimitFrameRate toggle
        // and QuartzCore's 120 Hz / APT display paths. Keep disp0 as a plain DT entry
        // without registerService() so no unrelated driver matches on it.
        IORegistryEntry *armioDt = IORegistryEntry::fromPath("/arm-io", gIODTPlane);
        if (armioDt) {
            IORegistryEntry *disp0 = IORegistryEntry::fromPath("/arm-io/disp0", gIODTPlane);
            if (!disp0) {
                disp0 = new IORegistryEntry;
                if (disp0 && disp0->init()) {
                    disp0->setName("disp0", gIODTPlane);
                    if (!disp0->attachToParent(armioDt, gIODTPlane)) {
                        OSSafeReleaseNULL(disp0);
                    }
                } else {
                    OSSafeReleaseNULL(disp0);
                }
            }
            if (disp0) {
                uint32_t apt = 1u;
                disp0->setProperty("supports-apt", &apt, sizeof(apt));
                disp0->release();
                IOLog("MarbleDisplay: published /arm-io/disp0 supports-apt=1\n");
            }
            armioDt->release();
        }
    }
    marble_display_stage = 3;
    SInt32 score = 0;
    if (display->probe(nub, &score) != display || !display->attach(nub)) panic("MarbleDisplay: probe");
    marble_display_stage = 4;
    if (!display->start(nub)) panic("MarbleDisplay: start");
    __atomic_store_n(&marble_display_stage, 5u, __ATOMIC_RELEASE);
    IOLog("MarbleDisplay: display started\n");
    void *module = OSMetaClass::preModLoad(g_kernel_kmod_info.name);
    if (!module) panic("MarbleGPU: presenter registration");
    marble_gop_static_init();
    if (OSMetaClass::postModLoad(module)) panic("MarbleGPU: presenter metaclass");
    IOService *presenter = native_gop_presenter_create();
    IOService *home = IOService::getResourceService();
    if (!presenter || !home || !presenter->init()) panic("MarbleGPU: presenter allocation");
    native_gop_presenter_set_source(presenter, nub);
    if (!presenter->attach(home) || !presenter->start(home)) panic("MarbleGPU: presenter start");
    gpuPresenter = presenter;
    native_marble_gpu_start();
    int gpuStatus = native_marble_gpu_wait();
    if (gpuStatus) panic("MarbleGPU: accelerator startup status=%x", gpuStatus);
    native_marble_backlight_start();
    native_keyevents_start();
    native_marble_charging_start();
    native_marble_hid_start();
    native_marble_hud_start();
    native_marble_vrr_start();
}
}
