// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <sys/param.h>
#include <sys/proc.h>
#include <sys/vnode.h>
#include <sys/vnode_internal.h>
#include <sys/uio.h>
#include <sys/fcntl.h>
#include <sys/errno.h>
#include <sys/kauth.h>
#include <sys/codesign.h>
#include <sys/systm.h>
#include <pexpert/pexpert.h>
#include "MarbleRootHidePolicy27.h"

extern void IOLog(const char *, ...);

/* 24B119 (iOS 27.2) UI failure paths and cellular idle state. Every offset and
 * byte string below was re-derived from the 24B119 SystemOS cryptex
 * dyld_shared_cache_arm64e (UUID 555BFDAA-D930-31AC-A915-D472C273C527); see
 * profiles/runtime/device/fixups.json for per-site image, symbol and
 * subcache qualification. No 22H384 offset is reused: identical instruction
 * encodings appear in different subcache files at different offsets. The
 * validated-page fixup path checks every original instruction before applying
 * these entries. */
const char *native_marble_cellular_text_fixup(unsigned index);
const char *native_marble_cellular_text_fixup(unsigned index)
{
    static const char *const entries[] = {
        /* 24C101 dasd 3C578924-CB19-3233-8FD0-F4F13B17CF4E.
         * APRSRecommendationEngine selects ML even when Trial has supplied
         * no model. In the two ML logging blocks, test the recommender
         * (+32) and its model (+24). On nil, evaluate the built-in heuristic
         * (d2d38) and refresh the cached list from it (d2e7c). The latter
         * uses the original retain/store/release sequence. With a model,
         * continue at d2d14 / d2ef4. Keep Trial and feature gates intact. */
        "dasd,d2cd8,953640f9e00315aa01008052c7e7029460010034,881240f9e80200b4080d40f9a80200b40b000014",
        "dasd,d2e30,743640f9e00314aa0100805271e70294a0050034,681240f9480200b4080d40f9080200b42d000014",
#ifdef MARBLE_CACHE_24C101
        /* 24C101 EmailDaemon, -[EDUbiquitousConversationManager performInitialSync].
         * Load EDConversationRemoteKVSStorage (classref +0xa48) instead of
         * EDConversationMultipleRemoteStorage (+0xa28). The latter also starts
         * the CloudKit mirror, whose container setup aborts on this board. */
        "dyld_shared_cache_arm64e.30,1c84f74,001545f9,002545f9",
        /* WirelessRadioManagerd D3D04428-918F-333F-B03C-1CE52510C438.
         * AppleBaseband is absent on marble. Its controller constructor throws
         * before the caller can handle NULL. Take the daemon's own unavailable
         * path at +0x18c58, leaving the other radio clients running. */
        "WirelessRadioManagerd,18c50,a9900594,000080d2",
#else
        /* 24B119 EmailDaemon. The CloudKit mirror aborts maild during
         * conversation flag import when the sandbox denies its SecTask
         * query. Select Mail's own EDConversationRemoteKVSStorage at the
         * EDConversationRemoteStorage construction site. Both stores use
         * initWithDelegate: and the same conversation change protocol. */
        "dyld_shared_cache_arm64e.30,333cf0,48e22f9000c543f922c8e595,48e22f9000d543f922c8e595",
#endif
        // The kernel table holds 32 entries, including offline policy.
#ifndef MARBLE_CACHE_24C101
        /* 24B119 PowerlogCore stores persistent monotonic dates beyond
         * INT32_MAX. Keep bucketNSDate, bucketTimeStampForDate and their
         * callers in signed 64-bit seconds. The 32-bit conversions saturate
         * hourly AppRunTime/UsageTime buckets at 2038 while UI queries use
         * doubles. These page fixups preserve the existing date origin and
         * records. */
        "dyld_shared_cache_arm64e.36,27660fc,1800781e9c3657950803621e0039691e1b00781e,1800789e9c3657950803629e0039691e1b00789e",
        "dyld_shared_cache_arm64e.36,276625c,b5021b0b,b5021b8b",
        "dyld_shared_cache_arm64e.36,2766300,6003621e7fa05295ee355795f80300aa20b347f9a002621e,6003629e7fa05295ee355795f80300aa20b347f9a002629e",
        "dyld_shared_cache_arm64e.36,27663e4,a802621e,a802629e",
        "dyld_shared_cache_arm64e.36,276647c,6003621e,6003629e",
        "dyld_shared_cache_arm64e.36,2766f9c,0800781e080dd31a087d131b0001621e,0800789e080dd39a087d139b0001629e",
        "dyld_shared_cache_arm64e.36,276542c,ea02621e0803621e,ea02629e0803629e",
        "dyld_shared_cache_arm64e.36,2768160,0900621e,0900629e",
#else
        /* D83 24C101 PowerlogCore 64-bit timestamp fixups (dyld_shared_cache_arm64e.34).
         * Same eight sites as 24B119 so bucketNSDate, bucketTimeStampForDate,
         * writeProportionateAggregateEntry and writeAggregateEntry stay in
         * signed 64-bit seconds on 24C101 instead of saturating at INT32_MAX. */
        "dyld_shared_cache_arm64e.34,6ac60fc,1800781ea4c248940803621e0039691e1b00781e,1800789ea4c248940803629e0039691e1b00789e",
        "dyld_shared_cache_arm64e.34,6ac625c,b5021b0b,b5021b8b",
        "dyld_shared_cache_arm64e.34,6ac6300,6003621e6b354594d6eb4894f80300aa203f45f9a002621e,6003629e6b354594d6eb4894f80300aa203f45f9a002629e",
        "dyld_shared_cache_arm64e.34,6ac63e4,a802621e,a802629e",
        "dyld_shared_cache_arm64e.34,6ac647c,6003621e,6003629e",
        "dyld_shared_cache_arm64e.34,6ac6f9c,0800781e080dd31a087d131b0001621e,0800789e080dd39a087d139b0001629e",
        "dyld_shared_cache_arm64e.34,6ac542c,ea02621e0803621e,ea02629e0803629e",
        "dyld_shared_cache_arm64e.34,6b0ddbc,0900621e,0900629e",
#endif
#ifndef MARBLE_CACHE_24C101
        /* 24B119 LCSCaptureApplicationMonitor metadata changes: its own bundle ID is
         * already inserted. The else-branch retains the optional container
         * dictionary's allKeys and hands it to _updateTCCMonitorForBundle-
         * Identifiers:. When the container is absent the getter yields nil;
         * skip the matched retain/update/release window, borrowing the +0
         * value and landing on the same continuation as the tbnz skip. */
        "dyld_shared_cache_arm64e.59,76ae0e4,c7be1894f80300aae00316aae20318aac75b1894f6be1894,c00000b4f80300aae00316aae20318aac75b18941f2003d5",
#endif
    };
    unsigned count = sizeof(entries) / sizeof(entries[0]);
    if (index < count) return entries[index];
#ifndef MARBLE_CACHE_24C101
    // These seven offline responses suppress the system call list, refresh
    // and SpringBoard state. A live modem uses the original 24B119 code.
    static const char *const offline[] = {
        /* TUCallCenter currentCallCount / currentCalls. */
        "dyld_shared_cache_arm64e.07,6999300,7f2303d5f44fbea9fd7b01a9,7f2303d5000080d2ff0f5fd6",
        "dyld_shared_cache_arm64e.07,69c7bc0,7f2303d5f44fbea9fd7b01a9,7f2303d5000080d2ff0f5fd6",
        /* TUCallServicesInterface currentCalls / initial state / refresh. */
        "dyld_shared_cache_arm64e.07,698d7d4,7f2303d5f44fbea9fd7b01a9,7f2303d5000080d2ff0f5fd6",
        "dyld_shared_cache_arm64e.07,6993734,7f2303d5ffc300d1,7f2303d5ff0f5fd6",
        "dyld_shared_cache_arm64e.07,69b062c,7f2303d5ff4302d1,7f2303d5ff0f5fd6",
        /* SBTelephonyManager inCall / inCallUsingSpeakerOrReceiver. */
        "dyld_shared_cache_arm64e.36,6da0468,7f2303d5f657bda9f44f01a9,7f2303d5000080d2ff0f5fd6",
        "dyld_shared_cache_arm64e.36,6d9c590,7f2303d5f657bda9f44f01a9,7f2303d5000080d2ff0f5fd6",
    };
    unsigned modem = 0;
    PE_parse_boot_argn("marble-modem", &modem, sizeof(modem));
    if (modem != 1) {
        const unsigned extra = sizeof(offline) / sizeof(offline[0]);
        if (index - count < extra) return offline[index - count];
        count += extra;
    }
#endif
    unsigned audio = 0, haptics = 0;
    PE_parse_boot_argn("marble-audio", &audio, sizeof(audio));
    PE_parse_boot_argn("marble-haptics", &haptics, sizeof(haptics));
    /* 24B119 carries one private 24 MHz double per audio module. CoreAudio's
     * copy feeds AudioGetHostClockFrequency and every [x*,#0x2f8] host-time
     * reader; AudioDSPGraph::Graph::configure turns its copy into DSP queue
     * periods; AURemoteIO::PerformIO and getHALThreadPriority derive IO frames
     * and the real-time thread period from theirs. All three become the
     * board's 19.2 MHz counter so HAL timestamps and DSP queue periods share
     * the same clock. Calendar time is independent. */
    if (audio >= 2 || haptics >= 2) {
        static const char *const clock_entries[] = {
#ifdef MARBLE_CACHE_24C101
            // D83 24C101: keep both seconds -> ticks and ticks -> seconds
            // on the hardware clock. AudioToolbox 0x1b2d2d4dc multiplies
            // mHostTime by the reciprocal before dispatching scheduled events.
            "dyld_shared_cache_arm64e.13,29560d0,1292f2809f5e663e,96362f6147f66b3e",
            "dyld_shared_cache_arm64e.13,2955f80,0000000060e37641,00000000804f7241",
            "dyld_shared_cache_arm64e.38,75e2ec0,1292f2809f5e663e,96362f6147f66b3e",
            "dyld_shared_cache_arm64e.38,71849a8,1292f2809f5e663e,96362f6147f66b3e",
            "dyld_shared_cache_arm64e.07,7176ed8,1292f2809f5e663e,96362f6147f66b3e",
            "dyld_shared_cache_arm64e.07,7176ad8,0000000060e37641,00000000804f7241",
            "dyld_shared_cache_arm64e.17,1ca0028,1292f2809f5e663e,96362f6147f66b3e",
            "dyld_shared_cache_arm64e.17,1ca0030,0000000060e37641,00000000804f7241",
            "dyld_shared_cache_arm64e.38,18b49e8,1292f2809f5e663e,96362f6147f66b3e",
            "dyld_shared_cache_arm64e.38,71847e8,0000000060e37641,00000000804f7241",
            "dyld_shared_cache_arm64e.28,7bb72e8,0000000060e37641,00000000804f7241",
            "dyld_shared_cache_arm64e.38,18b4528,0000000060e37641,00000000804f7241",
#else
            "dyld_shared_cache_arm64e.38,415e2f8,0000000060e37641,00000000804f7241",
            "dyld_shared_cache_arm64e.28,70f02e8,0000000060e37641,00000000804f7241",
            "dyld_shared_cache_arm64e.36,67d3fe8,0000000060e37641,00000000804f7241",
#endif
        };
#ifdef MARBLE_CACHE_24C101
        _Static_assert((sizeof(entries)+sizeof(clock_entries))/sizeof(char *)<=32,
                       "Marble policy exceeds CS_TEXT_FIXUP_MAX");
#else
        _Static_assert((sizeof(entries)+sizeof(offline)+sizeof(clock_entries))/sizeof(char *)<=32,
                       "Marble policy exceeds CS_TEXT_FIXUP_MAX");
#endif
        unsigned slot = index - count;
        if (slot < sizeof(clock_entries) / sizeof(clock_entries[0])) return clock_entries[slot];
    }
    return NULL;
}

int native_marble_ui_dyld_policy(proc_t, int, user_addr_t, int);

static bool appsync_executable(const char *path)
{
    unsigned enabled = 0;
    PE_parse_boot_argn("appsync", &enabled, sizeof(enabled));
    return enabled == 1 &&
        (!strcmp(path, "/usr/libexec/installd") ||
         !strcmp(path, "/private/var/ngpu/appsync/libexec/installd") ||
         !strcmp(path, "/System/Library/CoreServices/SpringBoard.app/SpringBoard") ||
         !strcmp(path, "/System/Library/PrivateFrameworks/MobileInstallation.framework/XPCServices/com.apple.MobileInstallationHelperService.xpc/com.apple.MobileInstallationHelperService"));
}

static bool power_thread_profile(const char *path)
{
    unsigned enabled = 0;
    return !strcmp(path, "/usr/libexec/powerexperienced") &&
        PE_parse_boot_argn("marble-power", &enabled, sizeof(enabled)) && enabled;
}

static bool phone_ui_executable(const char *path)
{
    if (power_thread_profile(path)) return true;
    if (!strcmp(path, "/usr/libexec/driverkitd") ||
        !strcmp(path, "/usr/libexec/audiomxd")) return true;
    // backboardd requires single-surface composition before loading the Metal addon.
    if (!strcmp(path, "/usr/libexec/backboardd")) return true;
    if (!strncmp(path, "/Applications/", sizeof("/Applications/") - 1) ||
        !strncmp(path, "/private/var/staged_system_apps/", sizeof("/private/var/staged_system_apps/") - 1) ||
        !strncmp(path, "/System/Library/CoreServices/", sizeof("/System/Library/CoreServices/") - 1) ||
        !strncmp(path, "/System/Library/Frameworks/", sizeof("/System/Library/Frameworks/") - 1) ||
        !strncmp(path, "/System/Library/PrivateFrameworks/", sizeof("/System/Library/PrivateFrameworks/") - 1) ||
        !strncmp(path, "/System/Library/ExtensionKit/Extensions/", sizeof("/System/Library/ExtensionKit/Extensions/") - 1)) {
        static const char *bundles[] = {".app/", ".appex/", ".xpc/"};
        for (unsigned i = 0; i < sizeof(bundles) / sizeof(bundles[0]); ++i) {
            const char *bundle = path;
            while ((bundle = strnstr(bundle, bundles[i], MAXPATHLEN))) {
                const char *executable = bundle + strlen(bundles[i]);
                if (executable[0] && !strchr(executable, '/')) return true;
                bundle = executable;
            }
        }
    }
    return !strcmp(path, "/Applications/Spotlight.app/Spotlight") ||
           !strcmp(path, "/Applications/InputUI.app/InputUI") ||
           !strcmp(path, "/Applications/Preferences.app/Preferences") ||
           !strcmp(path, "/System/Library/CoreServices/SpringBoard.app/SpringBoard") ||
           !strcmp(path, "/Applications/PosterBoard.app/PosterBoard") ||
           !strcmp(path, "/Applications/Photos.app/Photos") ||
           !strcmp(path, "/private/var/staged_system_apps/Photos.app/Photos") ||
           !strcmp(path, "/Applications/MobileSlideShow.app/MobileSlideShow");
}

static bool launch_services_executable(const char *path)
{
    return !strcmp(path, "/usr/libexec/lsd");
}

int native_marble_ui_dyld_policy(proc_t process, int call, user_addr_t argument, int error)
{
    if (error || call != 0x5a) return error;
    vnode_t executable = proc_getexecutablevnode(process);
    if (!executable) return error;
    char path[MAXPATHLEN];
    int length = sizeof(path);
    int path_error = vn_getpath(executable, path, &length);
    vnode_put(executable);
    if (path_error) return error;
    const char *base = strrchr(path, '/');
    base = base ? base + 1 : path;
    bool platform = csproc_get_platform_binary(process) ? true : false;
    bool ui_target = platform && (phone_ui_executable(path) || appsync_executable(path) ||
                                  launch_services_executable(path));
    bool roothide_target = native_marble_roothide_should_inject(path, base) ? true : false;
    if (!ui_target && !roothide_target) return error;
    struct {uint64_t input; user_addr_t output;} request;
    uint64_t flags = 0;
    if (copyin(argument, &request, sizeof(request)) || copyin(request.output, &flags, sizeof(flags))) return error;
    uint64_t previous = flags;
    // Apple dyld's ALLOW_PATH_VARS permits the board's signed runtime library in DYLD_INSERT_LIBRARIES.
    // The original AMFI result and code-signature/library validation remain in force.
    flags |= 1u << 1;
    error = copyout(&flags, request.output, sizeof(flags));
    IOLog("MarbleUI dyld path=%s flags=%llx->%llx error=%d roothide=%d\n",
          path, previous, flags, error, roothide_target ? 1 : 0);
    return error;
}

static bool marble_ui_dylib_exists(const char *env_entry)
{
    static const char prefix[] = "DYLD_INSERT_LIBRARIES=";
    if (!env_entry || strncmp(env_entry, prefix, sizeof(prefix) - 1)) return false;
    const char *path = env_entry + sizeof(prefix) - 1;
    if (!path[0] || strchr(path, ':')) return false;
    vnode_t node = NULLVP;
    if (vnode_lookup(path, 0, &node, vfs_context_current())) return false;
    bool regular = vnode_vtype(node) == VREG;
    vnode_put(node);
    return regular;
}

#define MARBLE_RH_JBRAND_PATH "/private/var/db/marble/jbrand"
#define MARBLE_RH_PRIMARY_PREFIX "/private/var/containers/Bundle/Application/"
#define MARBLE_RH_HOOK_PATH "/System/Library/Extensions/NativeAdrenoMetal.bundle/MarbleRootHideHook.dylib"

static bool marble_rh_regular_file(const char *path)
{
    vnode_t node = NULLVP;
    if (!path || vnode_lookup(path, 0, &node, vfs_context_current())) return false;
    bool regular = vnode_vtype(node) == VREG;
    vnode_put(node);
    return regular;
}

static bool marble_rh_read_jbrand(uint64_t *brand_out)
{
    vnode_t vp = NULLVP;
    vfs_context_t ctx = vfs_context_kernel();
    if (vnode_open(MARBLE_RH_JBRAND_PATH, FREAD | O_NOFOLLOW, 0, 0, &vp, ctx) != 0)
        return false;
    struct vnode_attr va;
    VATTR_INIT(&va);
    VATTR_WANTED(&va, va_data_size);
    int error = vnode_getattr(vp, &va, ctx);
    if (error || vnode_vtype(vp) != VREG || va.va_data_size < 16 || va.va_data_size > 32) {
        vnode_close(vp, FREAD, ctx);
        return false;
    }
    char buffer[33];
    size_t size = (size_t)va.va_data_size;
    int resid = 0;
    error = vn_rdwr(UIO_READ, vp, (caddr_t)buffer, (int)size, 0, UIO_SYSSPACE, IO_NOAUTH,
                    vfs_context_ucred(ctx), &resid, vfs_context_proc(ctx));
    vnode_close(vp, FREAD, ctx);
    if (error || resid != 0) return false;
    uint64_t brand = 0;
    if (!marble_roothide_parse_jbrand(buffer, size, &brand)) return false;
    *brand_out = brand;
    return true;
}

static bool marble_rh_environment_ready(const char *jbroot)
{
    if (!native_marble_roothide_marker_path_valid(jbroot)) return false;
    char marker[96];
    int n = snprintf(marker, sizeof(marker), "%s/.marble-roothide", jbroot);
    if (n <= 0 || (size_t)n >= sizeof(marker)) return false;
    return marble_rh_regular_file(marker) && marble_rh_regular_file(MARBLE_RH_HOOK_PATH);
}

/* Resolve /private/var/db/marble/jbrand into the primary jbroot container.
 * Caches the validated brand after the first successful Data mount lookup and
 * re-resolves whenever the marker or hook dylib disappears. Fails closed. */
static const char *marble_rh_jbroot_path(void)
{
    static uint64_t cached_brand = 0;
    static char cached_path[64];
    if (!native_marble_roothide_enabled()) return NULL;
    if (cached_brand != 0) {
        if (marble_rh_environment_ready(cached_path)) return cached_path;
        cached_brand = 0;
        cached_path[0] = '\0';
    }
    uint64_t brand = 0;
    if (!marble_rh_read_jbrand(&brand)) return NULL;
    char name[MARBLE_JBROOT_NAME_LEN + 1];
    if (marble_roothide_format_jbroot(brand, name, sizeof(name)) != MARBLE_JBROOT_NAME_LEN)
        return NULL;
    char path[64];
    int n = snprintf(path, sizeof(path), "%s%s", MARBLE_RH_PRIMARY_PREFIX, name);
    if (n <= 0 || (size_t)n >= sizeof(path)) return NULL;
    if (!marble_rh_environment_ready(path)) return NULL;
    memcpy(cached_path, path, (size_t)n + 1);
    cached_brand = brand;
    return cached_path;
}

static const char *marble_rh_merge_hook_env(const char *env)
{
    static const char prefix[] = "DYLD_INSERT_LIBRARIES=";
    static const char hook[] = MARBLE_RH_HOOK_PATH;
    static char buffer[512];
    if (env && strncmp(env, prefix, sizeof(prefix) - 1) != 0) return env;
    if (!marble_rh_regular_file(hook)) return env;
    const char *existing = env ? env + sizeof(prefix) - 1 : "";
    if (existing[0] && strnstr(existing, hook, strlen(existing))) return env;
    int n;
    if (existing[0])
        n = snprintf(buffer, sizeof(buffer), "%s%s:%s", prefix, existing, hook);
    else
        n = snprintf(buffer, sizeof(buffer), "%s%s", prefix, hook);
    if (n <= 0 || (size_t)n >= sizeof(buffer)) return env;
    return buffer;
}

const char *native_marble_ui_environment(vnode_t executable);
const char *native_marble_ui_environment(vnode_t executable)
{
    char path[MAXPATHLEN];
    int length = sizeof(path);
    if (!executable || vn_getpath(executable, path, &length)) return NULL;
    const char *env = NULL;
    // On 24B119 locationd retargets live queues while its motion, Wi-Fi and
    // client services make synchronous calls. Use LocationSupport's separate
    // service queues from process start, before the first CLClient request.
    if (!strcmp(path, "/usr/libexec/locationd"))
        env = "FEATUREFLAGS_DISABLED=CoreLocation/CLAutoCohort";
    // Use WiFiKit's CoreWiFi monitor for the primary Settings list. It
    // updates the display name and power state together on the main actor.
    else if (!strcmp(path, "/Applications/Preferences.app/Preferences"))
        env = "FEATUREFLAGS_ENABLED=WiFiKit/WiFiUIStatus";
    else if (launch_services_executable(path)) {
        static const char entry[] = "DYLD_INSERT_LIBRARIES=/System/Library/Extensions/NativeAdrenoMetal.bundle/MarbleSystemContent.dylib";
        env = marble_ui_dylib_exists(entry) ? entry : NULL;
    } else if (power_thread_profile(path)) {
        static const char entry[] = "DYLD_INSERT_LIBRARIES=/System/Library/Extensions/NativeAdrenoMetal.bundle/MarblePowerThreads.dylib";
        env = marble_ui_dylib_exists(entry) ? entry : NULL;
    } else if (!strcmp(path, "/usr/libexec/audiomxd")) {
        unsigned wired = 0;
        if (!(PE_parse_boot_argn("marble-power", &wired, sizeof(wired)) && wired)) {
            static const char entry[] = "DYLD_INSERT_LIBRARIES=/System/Library/Extensions/NativeAdrenoMetal.bundle/MarbleAudioRetry.dylib";
            env = marble_ui_dylib_exists(entry) ? entry : NULL;
        }
    } else if (!strcmp(path, "/usr/libexec/driverkitd")) {
        static const char entry[] = "DYLD_INSERT_LIBRARIES=/System/Library/Extensions/NativeAdrenoMetal.bundle/MarbleExecutablePath.dylib";
        env = marble_ui_dylib_exists(entry) ? entry : NULL;
    } else {
        bool layout = phone_ui_executable(path), appsync = appsync_executable(path);
        static const char phone_ui[] = "DYLD_INSERT_LIBRARIES=/System/Library/Extensions/NativeAdrenoMetal.bundle/MarblePhoneUI.dylib";
        if (layout && !marble_ui_dylib_exists(phone_ui)) layout = false;
        if (layout || appsync) {
            IOLog("MarbleUI environment path=%s\n", path);
            if (appsync) {
                env = layout ? "DYLD_INSERT_LIBRARIES=/System/Library/Extensions/NativeAdrenoMetal.bundle/MarblePhoneUI.dylib:/usr/lib/UniXNUAppSync.dylib" :
                    "DYLD_INSERT_LIBRARIES=/usr/lib/UniXNUAppSync.dylib";
            } else {
                env = phone_ui;
            }
        }
    }
    const char *base = strrchr(path, '/');
    base = base ? base + 1 : path;
    if (!native_marble_roothide_should_inject(path, base)) return env;
    if (!marble_rh_jbroot_path()) return env;
    return marble_rh_merge_hook_env(env);
}

/* Stable jbroot environment entry for marked RootHide inject targets. */
const char *native_marble_roothide_environment(vnode_t executable);
const char *native_marble_roothide_environment(vnode_t executable)
{
    if (!executable) return NULL;
    char path[MAXPATHLEN];
    int length = sizeof(path);
    if (vn_getpath(executable, path, &length)) return NULL;
    const char *base = strrchr(path, '/');
    base = base ? base + 1 : path;
    if (!native_marble_roothide_should_inject(path, base)) return NULL;
    const char *jbroot = marble_rh_jbroot_path();
    if (!jbroot) return NULL;
    static char env[128];
    int n = snprintf(env, sizeof(env), "__MARBLE_JBROOT=%s", jbroot);
    if (n <= 0 || (size_t)n >= sizeof(env)) return NULL;
    return env;
}
