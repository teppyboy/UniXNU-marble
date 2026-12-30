// SPDX-License-Identifier: MIT
// Physical display idle policy from the marble iOS 27 v62 integration.
#import <Foundation/Foundation.h>
#include <dispatch/dispatch.h>
#include <objc/runtime.h>
#include <objc/message.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOKitKeys.h>
#include <dlfcn.h>
#include <notify.h>
#include "MarbleDisplayEvents.h"
#include <stdlib.h>
#include <string.h>
#include <sys/sysctl.h>

static IMP originalIdleUpdate;
static IMP originalIdleReset;
static id applicationActiveObserver;

static bool matchesIdleReasonMethod(Method method, char result)
{
    if (!method || method_getNumberOfArguments(method) != 3) return false;
    char type[16] = {};
    method_getReturnType(method, type, sizeof(type));
    if (type[0] != result && !(result == 'B' && type[0] == 'c')) return false;
    method_getArgumentType(method, 2, type, sizeof(type));
    return type[0] == '@' && type[1] != '?';
}

static bool isCellularServiceDisabled(void)
{
    char args[4096] = {};
    size_t size = sizeof(args) - 1;
    if (sysctlbyname("kern.bootargs", args, &size, NULL, 0)) return false;
    static const char key[] = "sheng-disable-jobs=";
    char *state = NULL;
    for (char *arg = strtok_r(args, " ", &state); arg; arg = strtok_r(NULL, " ", &state)) {
        if (strncmp(arg, key, sizeof(key)-1)) continue;
        char *jobs = NULL;
        for (char *job = strtok_r(arg+sizeof(key)-1, ",", &jobs); job; job = strtok_r(NULL, ",", &jobs))
            if (!strcmp(job, "com.apple.CommCenter")) return true;
    }
    return false;
}

static bool isSyntheticCellularRefresh(NSString *reason)
{
    return [reason isEqualToString:@"TelephonyManager:UpdateSB"];
}

static BOOL updateIdleTimer(id self, SEL command, NSString *reason)
{
    // With CommCenter disabled there is no cellular state transition to apply.
    if (isSyntheticCellularRefresh(reason)) return NO;
    return ((BOOL (*)(id, SEL, NSString *))originalIdleUpdate)(self, command, reason);
}

static void resetIdleTimer(id self, SEL command, NSString *reason)
{
    // The same notification independently resets the active idle timer.
    if (isSyntheticCellularRefresh(reason)) return;
    ((void (*)(id, SEL, NSString *))originalIdleReset)(self, command, reason);
}

static void migrateSeedIdleFlags(void)
{
    const CFStringRef app = CFSTR("com.apple.springboard");
    Boolean valid = false;
    CFIndex version = CFPreferencesGetAppIntegerValue(CFSTR("MarbleNativeIdlePolicyVersion"), app, &valid);
    if (valid && version >= 2) return;
    const CFStringRef seedFlags[] = {CFSTR("SBDisableAutoDim"), CFSTR("SBDontDimOrLockOnAC"), CFSTR("SBDisableIdleSleep")};
    for (unsigned index = 0; index < sizeof(seedFlags) / sizeof(seedFlags[0]); ++index) {
        CFPropertyListRef value = CFPreferencesCopyValue(seedFlags[index], app,
            kCFPreferencesCurrentUser, kCFPreferencesAnyHost);
        if (value == kCFBooleanTrue) {
            CFPreferencesSetValue(seedFlags[index], NULL, app,
                kCFPreferencesCurrentUser, kCFPreferencesAnyHost);
        }
        if (value) CFRelease(value);
    }
    const int epoch = 2;
    CFNumberRef marker = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &epoch);
    if (marker) {
        CFPreferencesSetValue(CFSTR("MarbleNativeIdlePolicyVersion"), marker, app,
            kCFPreferencesCurrentUser, kCFPreferencesAnyHost);
        CFRelease(marker);
    }
    CFPreferencesSynchronize(app, kCFPreferencesCurrentUser, kCFPreferencesAnyHost);
}

// 24B119 uses the main display's lock-screen manager for a recognized tap.
// Its tap handler performs the display-state check and starts the normal fade.
@protocol MarbleLockScreenManager
+ (id)sharedInstanceForMainDisplayIfExists;
- (void)_wakeScreenForTapToWake;
@end

// Both tap and lift must rearm the Cover Sheet idle timer. A direct
// programmatic backlight transition leaves SBDashBoardScreenOff asserted.
BOOL marbleWakeLockScreen(void)
{
    Class cls = objc_lookUpClass("SBLockScreenManager");
    if (![cls respondsToSelector:@selector(sharedInstanceForMainDisplayIfExists)]) return NO;
    id manager = [(Class<MarbleLockScreenManager>)cls sharedInstanceForMainDisplayIfExists];
    if (![manager respondsToSelector:@selector(_wakeScreenForTapToWake)]) return NO;
    [(id<MarbleLockScreenManager>)manager _wakeScreenForTapToWake];
    return YES;
}

@protocol MarbleSpringBoardApplication
+ (id)sharedApplication;
- (void)_simulateLockButtonPress;
@end

static IONotificationPortRef sideButtonPort;
static io_iterator_t sideButtonMatches;
static io_object_t sideButtonInterest;

static void sideButtonMessage(void *context, io_service_t service, natural_t message, void *argument)
{
    (void)context;
    (void)service;
    (void)argument;
    if (message == kMarbleDisplayWakeMessage) {
        marbleWakeLockScreen();
    } else if (message == kMarbleDisplayLockMessage) {
        Class cls = objc_lookUpClass("SpringBoard");
        if (![cls respondsToSelector:@selector(sharedApplication)]) return;
        id app = [(Class<MarbleSpringBoardApplication>)cls sharedApplication];
        if ([app respondsToSelector:@selector(_simulateLockButtonPress)])
            [(id<MarbleSpringBoardApplication>)app _simulateLockButtonPress];
    }
}

static void sideButtonMatched(void *context, io_iterator_t services)
{
    (void)context;
    io_service_t service;
    while ((service = IOIteratorNext(services))) {
        io_object_t interest = IO_OBJECT_NULL;
        if (IOServiceAddInterestNotification(sideButtonPort, service, kIOGeneralInterest,
                sideButtonMessage, NULL, &interest) == KERN_SUCCESS) {
            if (sideButtonInterest) IOObjectRelease(sideButtonInterest);
            sideButtonInterest = interest;
        }
        IOObjectRelease(service);
    }
}

static void observeSideButton(void)
{
    if (sideButtonPort) return;
    sideButtonPort = IONotificationPortCreate(kIOMainPortDefault);
    if (!sideButtonPort) return;
    IONotificationPortSetDispatchQueue(sideButtonPort, dispatch_get_main_queue());
    if (IOServiceAddMatchingNotification(sideButtonPort, kIOFirstMatchNotification,
            IOServiceNameMatching(kMarbleSideButtonServiceName), sideButtonMatched,
            NULL, &sideButtonMatches) != KERN_SUCCESS) {
        IONotificationPortDestroy(sideButtonPort);
        sideButtonPort = NULL;
        return;
    }
    // Drain already published services to arm subsequent matching notifications.
    sideButtonMatched(NULL, sideButtonMatches);
}

static void setBacklightNumberProperty(CFStringRef key, int32_t value)
{
    typedef kern_return_t (*SetPropFn)(io_registry_entry_t, CFStringRef, CFTypeRef);
    static SetPropFn setPropFn;
    static bool lookedUp;
    if (!lookedUp) {
        lookedUp = true;
        setPropFn = (SetPropFn)dlsym(RTLD_DEFAULT, "IORegistryEntrySetCFProperty");
    }
    if (!setPropFn) return;
    io_service_t backlight = IOServiceGetMatchingService(kIOMainPortDefault,
        IOServiceNameMatching("AppleARMBacklight"));
    if (backlight == IO_OBJECT_NULL) return;
    CFNumberRef num = CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt32Type, &value);
    if (num) {
        setPropFn(backlight, key, num);
        CFRelease(num);
    }
    IOObjectRelease(backlight);
}

@protocol MarbleAXSettings
+ (id)sharedInstance;
- (BOOL)shouldLimitDisplayRefreshRate;
- (void)registerUpdateBlock:(void (^)(void))block forRetrieveSelector:(SEL)selector withListener:(id)listener;
@end

static id getAXSettingsInstance(void)
{
    Class cls = objc_lookUpClass("AXSettings");
    if (!cls) {
        dlopen("/System/Library/PrivateFrameworks/AccessibilityUtilities.framework/AccessibilityUtilities", RTLD_LAZY);
        cls = objc_lookUpClass("AXSettings");
    }
    if (!cls || ![cls respondsToSelector:@selector(sharedInstance)]) return nil;
    return [(Class<MarbleAXSettings>)cls sharedInstance];
}

static bool readLimitFrameRatePref(void)
{
    id ax = getAXSettingsInstance();
    if (ax && [ax respondsToSelector:@selector(shouldLimitDisplayRefreshRate)]) {
        return [(id<MarbleAXSettings>)ax shouldLimitDisplayRefreshRate] != NO;
    }
    Boolean valid = false;
    static const CFStringRef kDomains[] = {
        CFSTR("com.apple.Accessibility"),
        CFSTR("com.apple.accessibility"),
    };
    static const CFStringRef kKeys[] = {
        CFSTR("LimitDisplayRefreshRate"),
        CFSTR("LimitFrameRate"),
        CFSTR("LimitFrameRateEnabled"),
        CFSTR("Prefers60Hz"),
    };
    for (unsigned d = 0; d < 2; ++d) {
        CFPreferencesAppSynchronize(kDomains[d]);
        for (unsigned k = 0; k < sizeof(kKeys) / sizeof(kKeys[0]); ++k) {
            Boolean on = CFPreferencesGetAppBooleanValue(kKeys[k], kDomains[d], &valid);
            if (valid) return on != false;
        }
    }
    return false;
}

static void syncPowerAndRefreshCaps(void)
{
    static int lastLpm = -1;
    static int lastLim = -1;
    static int reportedPerseus = 0;
    if (!reportedPerseus) {
        reportedPerseus = 1;
        typedef Boolean (*MgBoolFn)(CFStringRef);
        MgBoolFn mgBool = (MgBoolFn)dlsym(RTLD_DEFAULT, "MGGetBoolAnswer");
        if (mgBool) {
            setBacklightNumberProperty(CFSTR("MarbleSupportsPerseus"),
                mgBool(CFSTR("SupportsPerseus")) ? 1 : 0);
        }
    }
    int lpm = [NSProcessInfo processInfo].lowPowerModeEnabled ? 1 : 0;
    int lim = readLimitFrameRatePref() ? 1 : 0;
    if (lpm != lastLpm) {
        lastLpm = lpm;
        setBacklightNumberProperty(CFSTR("MarbleLowPowerMode"), lpm);
    }
    if (lim != lastLim) {
        lastLim = lim;
        setBacklightNumberProperty(CFSTR("MarbleLimitFrameRate"), lim);
    }
}

static void darwinCapChanged(CFNotificationCenterRef center, void *observer,
    CFStringRef name, const void *object, CFDictionaryRef userInfo)
{
    (void)center; (void)observer; (void)name; (void)object; (void)userInfo;
    dispatch_async(dispatch_get_main_queue(), ^{ syncPowerAndRefreshCaps(); });
}

static NSObject *axLimitListener;

static void observePowerAndRefreshCaps(void)
{
    static bool installed;
    if (installed) return;
    installed = true;
    [[NSNotificationCenter defaultCenter]
        addObserverForName:NSProcessInfoPowerStateDidChangeNotification
        object:nil queue:[NSOperationQueue mainQueue]
        usingBlock:^(NSNotification *note) {
            (void)note;
            syncPowerAndRefreshCaps();
        }];
    [[NSNotificationCenter defaultCenter]
        addObserverForName:@"UIApplicationDidBecomeActiveNotification"
        object:nil queue:[NSOperationQueue mainQueue]
        usingBlock:^(NSNotification *note) {
            (void)note;
            syncPowerAndRefreshCaps();
        }];
    int lpmToken = 0;
    notify_register_dispatch("com.apple.system.lowpowermode", &lpmToken,
        dispatch_get_main_queue(), ^(int token) {
            (void)token;
            syncPowerAndRefreshCaps();
        });
    id ax = getAXSettingsInstance();
    if (ax && [ax respondsToSelector:@selector(registerUpdateBlock:forRetrieveSelector:withListener:)]) {
        if (!axLimitListener) axLimitListener = [[NSObject alloc] init];
        [(id<MarbleAXSettings>)ax registerUpdateBlock:^{
            dispatch_async(dispatch_get_main_queue(), ^{ syncPowerAndRefreshCaps(); });
        } forRetrieveSelector:@selector(shouldLimitDisplayRefreshRate) withListener:axLimitListener];
    }
    static const CFStringRef kDarwinNames[] = {
        CFSTR("com.apple.accessibility.limitframerate.changed"),
        CFSTR("com.apple.Accessibility.LimitFrameRate.changed"),
        CFSTR("kAXSReduceMotionPreferenceChangedNotification"),
    };
    CFNotificationCenterRef darwin = CFNotificationCenterGetDarwinNotifyCenter();
    if (darwin) {
        for (unsigned i = 0; i < 3; ++i) {
            CFNotificationCenterAddObserver(darwin, NULL, darwinCapChanged,
                kDarwinNames[i], NULL, CFNotificationSuspensionBehaviorDeliverImmediately);
        }
    }
    syncPowerAndRefreshCaps();
}

static void installIdlePolicy(void *context)
{
    (void)context;
    static bool activated;
    if (activated) return;
    activated = true;
    if (applicationActiveObserver) {
        [[NSNotificationCenter defaultCenter] removeObserver:applicationActiveObserver];
        [applicationActiveObserver release];
        applicationActiveObserver = nil;
    }
    observeSideButton();
    observePowerAndRefreshCaps();
    syncPowerAndRefreshCaps();
    migrateSeedIdleFlags();
    if (!isCellularServiceDisabled()) return;
    Class coordinator = objc_lookUpClass("SBIdleTimerGlobalCoordinator");
    if (!coordinator) return;
    Method update = class_getInstanceMethod(coordinator, sel_registerName("_updateIdleTimerForReason:"));
    if (matchesIdleReasonMethod(update, 'B')) {
        originalIdleUpdate = method_getImplementation(update);
        method_setImplementation(update, (IMP)updateIdleTimer);
    }
    Method reset = class_getInstanceMethod(coordinator, sel_registerName("resetIdleTimerForReason:"));
    if (matchesIdleReasonMethod(reset, 'v')) {
        originalIdleReset = method_getImplementation(reset);
        method_setImplementation(reset, (IMP)resetIdleTimer);
    }
}

__attribute__((constructor)) static void initializePhysicalIdlePolicy(void)
{
    if (strcmp(getprogname(), "SpringBoard")) return;
    dispatch_async(dispatch_get_main_queue(), ^{
        // Side-button notifications are independent of the idle-timer hooks.
        // Subscribe before the first lock rather than waiting for UI activity.
        observeSideButton();
        observePowerAndRefreshCaps();
        // Install after the UI is active. Loading this dylib while dyld is
        // preparing SpringBoard must leave its initial lock and display policy intact.
        applicationActiveObserver = [[[NSNotificationCenter defaultCenter]
            addObserverForName:@"UIApplicationDidBecomeActiveNotification"
            object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(NSNotification *note) {
                (void)note;
                dispatch_async_f(dispatch_get_main_queue(), NULL, installIdlePolicy);
            }] retain];
        // The renderer may load the dylib after the first active notification.
        dispatch_after_f(dispatch_time(DISPATCH_TIME_NOW, 100 * NSEC_PER_SEC),
            dispatch_get_main_queue(), NULL, installIdlePolicy);
    });
}
