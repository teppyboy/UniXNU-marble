// SPDX-License-Identifier: MIT
// Single-surface composition for the board display backend.
#import <Foundation/Foundation.h>
#include <TargetConditionals.h>
#include <dispatch/dispatch.h>
#include <errno.h>
#include <fcntl.h>
#include <mach-o/dyld.h>
#include <mach-o/loader.h>
#include <objc/message.h>
#include <objc/runtime.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static bool signature(Method method, char result, unsigned count, const char *arguments)
{
    if (!method || method_getNumberOfArguments(method) != count + 2) return false;
    char *type = method_copyReturnType(method);
    bool valid = type && type[strspn(type, "rnNoORV")] == result;
    free(type);
    for (unsigned i = 0; valid && i < count; ++i) {
        type = method_copyArgumentType(method, i + 2);
        valid = type && type[strspn(type, "rnNoORV")] == arguments[i];
        free(type);
    }
    return valid;
}

// QuartzCore iOS 27.3.1 (24C101): enable CAEnableFramebufferCompression in
// backboardd so CA::OGL::MetalContext::get_surface skips AGX hardware
// tile-store rotation (bit 0x400 / setRotation:) and landscape apps render via
// standard GPU shader rotation (matching iOS 18.7.11 22H384 behavior).
static bool hwRotDisabled;
static void installDisableHardwareSurfaceRotation(const struct mach_header *header, intptr_t slide)
{
    if (__atomic_load_n(&hwRotDisabled, __ATOMIC_ACQUIRE)) return;
    if (!header || header->magic != MH_MAGIC_64) return;
    if (strcmp(getprogname(), "backboardd") != 0) return;
    static const uint8_t kQuartzCoreUUID[16] = {
        0xf4, 0x90, 0xad, 0x80, 0x44, 0x16, 0x30, 0xa1,
        0xb0, 0x81, 0xd7, 0xcd, 0x13, 0x86, 0xac, 0x61
    };
    const struct mach_header_64 *mh = (const struct mach_header_64 *)header;
    const uint8_t *cmd = (const uint8_t *)(mh + 1);
    bool matched = false;
    for (uint32_t i = 0; i < mh->ncmds; ++i) {
        const struct load_command *lc = (const struct load_command *)cmd;
        if (lc->cmd == LC_UUID && lc->cmdsize >= sizeof(struct uuid_command)) {
            const struct uuid_command *uc = (const struct uuid_command *)lc;
            if (memcmp(uc->uuid, kQuartzCoreUUID, 16) == 0) matched = true;
            break;
        }
        if (lc->cmdsize == 0) break;
        cmd += lc->cmdsize;
    }
    if (!matched) return;
    const uint32_t *helper = (const uint32_t *)((uintptr_t)0x18438890cULL + (uintptr_t)slide);
    const uint32_t *callSite = (const uint32_t *)((uintptr_t)0x18438a5dcULL + (uintptr_t)slide);
    // The two 24C101 caches share a UUID and text addresses. Match both
    // ADRPs before selecting the cache-specific page containing the globals.
    uintptr_t page;
    if (helper[0] == 0x90335e48u && helper[6] == 0x90335e49u)
        page = 0x1eaf50000ULL; // N104
    else if (helper[0] == 0x903364a8u && helper[6] == 0x903364a9u)
        page = 0x1eb01c000ULL; // D83
    else return;
    page += (uintptr_t)slide;
    if (helper[1] != 0xf943ed08u ||
        helper[7] != 0x395f8129u || helper[8] != 0x0a280128u ||
        *callSite != 0x97fff8ccu) return;
    volatile uint8_t *fbcFlag = (volatile uint8_t *)(page + 0x7e0);
    volatile int64_t *fbcOnce = (volatile int64_t *)(page + 0x7d8);
    __atomic_store_n(fbcFlag, (uint8_t)1u, __ATOMIC_RELEASE);
    __atomic_store_n(fbcOnce, (int64_t)-1LL, __ATOMIC_RELEASE);
    __atomic_store_n(&hwRotDisabled, true, __ATOMIC_RELEASE);
}

#ifdef MARBLE_DISPLAY_RADIUS
// 24C101 also derives corners from SBHDisplayCornerMetricsForScreenType.
// Its four CGFloat results are used independently of the product ADT.
typedef struct { double a, b, c, d; } MarbleCorners;
typedef struct { double x, y; } MarblePoint;
typedef struct { double width, height; } MarbleSize;
typedef struct { double x, y, width, height; } MarbleRect;
static IMP screenRadius, unscaledRadius, screenExclusionArea, displayInfoExclusionArea;
static IMP origSensorRegionSize, origMinimumScreenEdgeInset, origLayerSetPosition;
static SEL isEmbedded;
enum {
    ScreenRadius = 1, ScreenExclusion = 2, InfoExclusion = 4,
    ApertureBlur = 8, ApertureMetrics = 16,
    DisplayHooks = ScreenRadius | ScreenExclusion | InfoExclusion,
    SpringBoardHooks = DisplayHooks | ApertureBlur | ApertureMetrics,
};
static unsigned installedRadii;
static unsigned installedDisplayZoom;
static IMP origDisplayZoomModeSize, origCurrentDisplayZoomMode;

// marble 1080x2400 panel metrics mapped onto the 393x852 @ 3x logical canvas:
//   - physical punch-hole spans y ~ 8.5..25.5 pt (center ~ 17.0 pt)
//   - outer panel radius = 70 px -> 25.5 pt
//   - edge inset 4.0 pt encloses the hole cleanly with 21.5 pt concentric corners
//   - 284x110 px (94.67x36.67 pt) matches 24C101's short Dynamic Island and
//     selects STUIStatusBarVisualProvider_DynamicSplitMediumSmallIsland
//   - rounded_corner_content_padding = 47 px -> 17.10 pt (17.0 pt)
#define MARBLE_APERTURE_EDGE_INSET 4.0
#define MARBLE_APERTURE_HEIGHT (110.0 / 3.0)
#define MARBLE_APERTURE_IDLE_WIDTH (284.0 / 3.0)
#if TARGET_OS_IPHONE
#include "MarbleIdleAperture.inc"
#endif

static bool structReturnMatches(Method method, const char *expected)
{
    if (!signature(method, '{', 0, "")) return false;
    char *type = method_copyReturnType(method);
    const char *fields = type ? strchr(type, '=') : NULL;
    bool matches = fields && !strcmp(fields, expected);
    free(type);
    return matches;
}

static bool mainScreenIsZoomed(void)
{
    Class screenClass = objc_lookUpClass("UIScreen");
    if (!screenClass) return false;
    Method mainSel = class_getClassMethod(screenClass, sel_registerName("mainScreen"));
    if (!signature(mainSel, '@', 0, "")) return false;
    id screen = ((id (*)(id, SEL))objc_msgSend)((id)screenClass, sel_registerName("mainScreen"));
    if (!screen) return false;
    Method boundsMethod = class_getInstanceMethod(object_getClass(screen), sel_registerName("bounds"));
    if (!structReturnMatches(boundsMethod, "={CGPoint=dd}{CGSize=dd}}")) return false;
    MarbleRect b = ((MarbleRect (*)(id, SEL))objc_msgSend)(screen, sel_registerName("bounds"));
    double shortSide = (b.width > 0.0 && b.height > 0.0) ? (b.width < b.height ? b.width : b.height) : b.width;
    return shortSide > 0.0 && shortSide < 360.0;
}

static id makeMarbleExclusionShape(double width)
{
    Class shapeClass = objc_lookUpClass("UISDisplaySingleRectShape");
    Method initRect = shapeClass ? class_getInstanceMethod(shapeClass, sel_registerName("initWithRect:")) : NULL;
    if (!shapeClass || !initRect) return nil;
    if (width <= 0.0) width = 393.0;
    MarbleRect hole = {
        (width - MARBLE_APERTURE_IDLE_WIDTH) * 0.5,
        MARBLE_APERTURE_EDGE_INSET,
        MARBLE_APERTURE_IDLE_WIDTH,
        MARBLE_APERTURE_HEIGHT
    };
    id obj = ((id (*)(id, SEL))objc_msgSend)((id)shapeClass, sel_registerName("alloc"));
    obj = ((id (*)(id, SEL, MarbleRect))objc_msgSend)(obj, sel_registerName("initWithRect:"), hole);
    return obj ? [obj autorelease] : nil;
}

static double deviceRadius(id screen, SEL selector)
{
    if (((BOOL (*)(id, SEL))objc_msgSend)(screen, isEmbedded))
        return MARBLE_DISPLAY_RADIUS;
    IMP original = selector == sel_registerName("_displayCornerRadius") ? screenRadius : unscaledRadius;
    return ((double (*)(id, SEL))original)(screen, selector);
}

static id deviceExclusionArea(id screen, SEL selector)
{
    if (((BOOL (*)(id, SEL))objc_msgSend)(screen, isEmbedded)) {
        double width = 393.0;
        Method boundsMethod = class_getInstanceMethod(object_getClass(screen), sel_registerName("bounds"));
        if (structReturnMatches(boundsMethod, "={CGPoint=dd}{CGSize=dd}}")) {
            MarbleRect b = ((MarbleRect (*)(id, SEL))objc_msgSend)(screen, sel_registerName("bounds"));
            double shortSide = (b.width > 0.0 && b.height > 0.0) ? (b.width < b.height ? b.width : b.height) : b.width;
            if (shortSide > 0.0 && shortSide < 360.0)
                return ((id (*)(id, SEL))screenExclusionArea)(screen, selector);
        }
        Method refBounds = class_getInstanceMethod(object_getClass(screen), sel_registerName("_referenceBounds"));
        if (!structReturnMatches(refBounds, "={CGPoint=dd}{CGSize=dd}}"))
            refBounds = boundsMethod;
        if (structReturnMatches(refBounds, "={CGPoint=dd}{CGSize=dd}}")) {
            MarbleRect b = ((MarbleRect (*)(id, SEL))objc_msgSend)(screen, method_getName(refBounds));
            double shortSide = (b.width > 0.0 && b.height > 0.0) ? (b.width < b.height ? b.width : b.height) : b.width;
            if (shortSide > 0.0 && shortSide < 360.0)
                return ((id (*)(id, SEL))screenExclusionArea)(screen, selector);
            if (shortSide > 0.0) width = shortSide;
        }
        id shape = makeMarbleExclusionShape(width);
        if (shape) return shape;
    }
    return ((id (*)(id, SEL))screenExclusionArea)(screen, selector);
}

static id displayInfoExclusion(id provider, SEL selector)
{
    SEL configSel = sel_registerName("displayConfiguration");
    if (class_getInstanceMethod(object_getClass(provider), configSel)) {
        id config = ((id (*)(id, SEL))objc_msgSend)(provider, configSel);
        if (config) {
            SEL mainSel = sel_registerName("isMainDisplay");
            Method isMain = class_getInstanceMethod(object_getClass(config), mainSel);
            if (signature(isMain, 'B', 0, "") && ((BOOL (*)(id, SEL))objc_msgSend)(config, mainSel)) {
                double width = 393.0;
                Method boundsMethod = class_getInstanceMethod(object_getClass(config), sel_registerName("bounds"));
                if (structReturnMatches(boundsMethod, "={CGPoint=dd}{CGSize=dd}}")) {
                    MarbleRect b = ((MarbleRect (*)(id, SEL))objc_msgSend)(config, sel_registerName("bounds"));
                    double shortSide = (b.width > 0.0 && b.height > 0.0) ? (b.width < b.height ? b.width : b.height) : b.width;
                    if (shortSide > 0.0 && shortSide < 360.0)
                        return ((id (*)(id, SEL))displayInfoExclusionArea)(provider, selector);
                    if (shortSide > 0.0) width = shortSide;
                }
                id shape = makeMarbleExclusionShape(width);
                if (shape) return shape;
            }
        }
    }
    return ((id (*)(id, SEL))displayInfoExclusionArea)(provider, selector);
}

// Inspired by UniXNU-nuwa f1a132d, scripts/NuwaUICompat.m. On 24C101
// the scalar switcher getters live on modifiers, independently of the
// controller's four-corner value. Only patch display metrics, never a
// layer's cornerRadius or an app's explicit trait overrides.
static double panelCorner(double value)
{
    // Flat edges, smaller transition radii and unspecified values survive.
    return value > MARBLE_DISPLAY_RADIUS && value < __DBL_MAX__ ? MARBLE_DISPLAY_RADIUS : value;
}

#include "MarbleSceneCorners.inc"

static void installCornerMetrics(bool springBoard)
{
    installSceneCorners(springBoard);
    installDisplayCornerInputs();
    installKeyboardCorners();
    static struct {
        const char *className, *getter;
        bool four, installed;
    } targets[] = {
        {"UIScreen", "_traitCollectionDisplayCornerRadius", false, false},
        {"UITraitCollection", "displayCornerRadius", false, false},
        {"_UIWindowSceneActivationAnimator", "expectedCornerRadii", true, false},
        {"_UIWindowSceneActivationPrewarmActionResponse", "sceneCornerRadii", true, false},
        {"UISheetPresentationController", "_cornerRadiusForPresentationAndDismissal", false, false},
        {"_UISheetPresentationControllerConfiguration", "_cornerRadiusForPresentationAndDismissal", false, false},
        {"_UISheetPresentationMetrics", "cornerRadius", false, false},
        {"_UISheetPresentationMetrics", "minimumEdgeAttachedCornerRadii", true, false},
        {"_UISheetPresentationMetrics", "minimumMaximumDetentEdgeAttachedCornerRadii", true, false},
        {"_UISheetPresentationMetrics", "minimumFloatingCornerRadii", true, false},
        {"_UISheetPresentationMetrics", "minimumMaximumDetentFloatingCornerRadii", true, false},
        {"SBSAPlatformMetricsContext", "displayCornerRadius", false, false},
        {"SBSAPlatformMetricsContext", "displayCornerRadiusIgnoringZoom", false, false},
        {"SBSwitcherModifier", "displayCornerRadius", false, false},
        {"SBWindowingModifier", "displayCornerRadius", false, false},
        {"SBUISystemApertureLayoutMetrics", "displayCornerRadiusIgnoringZoom", false, false},
        {"SBReachabilityBackgroundView", "_displayCornerRadius", false, false},
        {"SBPIPPegasusContainerAdapter", "_displayCornerRadius", false, false},
        {"SBWindowingModifier", "switcherInterfaceOrientedDisplayCornerRadii", true, false},
        {"SBFluidSwitcherViewController", "displayCornerRadii", true, false},
        {"SBDeviceApplicationSceneViewController", "_displayCornerRadii", true, false},
    };
    const unsigned count = sizeof(targets) / sizeof(targets[0]);
    for (unsigned i = 0; i < count; ++i) {
        if (targets[i].installed || (!springBoard && targets[i].className[0] == 'S')) continue;
        Class cls = objc_lookUpClass(targets[i].className);
        if (!cls) continue;
        SEL getter = sel_registerName(targets[i].getter);
        Method method = class_getInstanceMethod(cls, getter);
        const bool embeddedOnly = i == 0;
        if (embeddedOnly && (!isEmbedded || !class_getInstanceMethod(cls, isEmbedded))) continue;
        if (targets[i].four ? !structReturnMatches(method, "=dddd}") :
                              !signature(method, 'd', 0, "")) continue;
        IMP original = method_getImplementation(method);
        // Reserve the entry before block creation can load another image.
        targets[i].installed = true;
        IMP replacement;
        if (targets[i].four) {
            replacement = imp_implementationWithBlock(^MarbleCorners(id obj) {
                MarbleCorners c = ((MarbleCorners (*)(id, SEL))original)(obj, getter);
                return (MarbleCorners){panelCorner(c.a), panelCorner(c.b),
                                       panelCorner(c.c), panelCorner(c.d)};
            });
        } else {
            replacement = imp_implementationWithBlock(^double(id obj) {
                double value = ((double (*)(id, SEL))original)(obj, getter);
                if (embeddedOnly && !((BOOL (*)(id, SEL))objc_msgSend)(obj, isEmbedded))
                    return value;
                return panelCorner(value);
            });
        }
        // A getter may be inherited. Never replace the superclass method.
        if (replacement) class_replaceMethod(cls, getter, replacement, method_getTypeEncoding(method));
        else targets[i].installed = false;
    }
}

// Keep SBSystemApertureViewController._configureVariableBlur intact so
// variableBlurView exists and blurFrame animations settle immediately.
// Disable the full-width backdrop through SBSystemApertureSettings instead.
static BOOL disableApertureBackgroundBlur(id object, SEL selector)
{
    (void)object;
    (void)selector;
    return NO;
}

static MarbleSize marbleSensorRegionSize(id object, SEL selector)
{
    if (mainScreenIsZoomed() && origSensorRegionSize)
        return ((MarbleSize (*)(id, SEL))origSensorRegionSize)(object, selector);
    return (MarbleSize){MARBLE_APERTURE_IDLE_WIDTH, MARBLE_APERTURE_HEIGHT};
}

static double marbleMinimumScreenEdgeInset(id object, SEL selector)
{
    if (mainScreenIsZoomed() && origMinimumScreenEdgeInset)
        return ((double (*)(id, SEL))origMinimumScreenEdgeInset)(object, selector);
    return MARBLE_APERTURE_EDGE_INSET;
}

static void installAperturePolicy(void)
{
    if (!(installedRadii & ApertureBlur)) {
        Class settings = objc_lookUpClass("SBSystemApertureSettings");
        Method blur = settings ? class_getInstanceMethod(settings, sel_registerName("backgroundBlurEnabled")) : NULL;
        if (signature(blur, 'B', 0, "")) {
            method_setImplementation(blur, (IMP)disableApertureBackgroundBlur);
            installedRadii |= ApertureBlur;
        }
    }
    if (!(installedRadii & ApertureMetrics)) {
        Class metrics = objc_lookUpClass("SBUISystemApertureLayoutMetrics");
        Method size = metrics ? class_getInstanceMethod(metrics, sel_registerName("sensorRegionSize")) : NULL;
        Method inset = metrics ? class_getInstanceMethod(metrics, sel_registerName("_minimumScreenEdgeInset")) : NULL;
        if (structReturnMatches(size, "=dd}") && signature(inset, 'd', 0, "")) {
            if (method_getImplementation(size) != (IMP)marbleSensorRegionSize)
                origSensorRegionSize = method_getImplementation(size);
            if (method_getImplementation(inset) != (IMP)marbleMinimumScreenEdgeInset)
                origMinimumScreenEdgeInset = method_getImplementation(inset);
            method_setImplementation(size, (IMP)marbleSensorRegionSize);
            method_setImplementation(inset, (IMP)marbleMinimumScreenEdgeInset);
            installedRadii |= ApertureMetrics;
        }
    }
}

static void marbleLayerSetPosition(id layer, SEL selector, MarblePoint pos)
{
    // Ignore an incomplete transform rather than moving the model layer to
    // the origin while its presentation layer is still animating.
    if (!__builtin_isfinite(pos.x) || !__builtin_isfinite(pos.y)) return;
    ((void (*)(id, SEL, MarblePoint))origLayerSetPosition)(layer, selector, pos);
}

static void installLayerPositionGuard(void)
{
    if (origLayerSetPosition) return;
    Class layer = objc_lookUpClass("CALayer");
    Method m = layer ? class_getInstanceMethod(layer, sel_registerName("setPosition:")) : NULL;
    if (!m || !signature(m, 'v', 1, "{")) return;
    IMP current = method_getImplementation(m);
    if (current == (IMP)marbleLayerSetPosition) return;
    origLayerSetPosition = current;
    method_setImplementation(m, (IMP)marbleLayerSetPosition);
}

// Temporary single display mode: 1179x2556 @ 3x (393x852 pt).
static MarbleSize marbleDisplayZoomModeSize(id object, SEL selector)
{
    (void)object;
    (void)selector;
    return (MarbleSize){1179.0, 2556.0};
}

static id marbleCurrentDisplayZoomMode(id object, SEL selector)
{
    SEL modesSel = sel_registerName("displayZoomModes");
    Method modesMethod = class_getInstanceMethod(object_getClass(object), modesSel);
    if (signature(modesMethod, '@', 0, "")) {
        id modesObj = ((id (*)(id, SEL))objc_msgSend)(object, modesSel);
        if ([modesObj isKindOfClass:[NSDictionary class]]) {
            NSDictionary *modes = (NSDictionary *)modesObj;
            SEL optSel = sel_registerName("displayZoomOption");
            for (id key in modes) {
                id mode = modes[key];
                Method optMethod = mode ? class_getInstanceMethod(object_getClass(mode), optSel) : NULL;
                if (signature(optMethod, 'Q', 0, "") || signature(optMethod, 'q', 0, "")) {
                    unsigned long opt = ((unsigned long (*)(id, SEL))objc_msgSend)(mode, optSel);
                    if (opt == 0) return mode;
                }
            }
        }
    }
    return origCurrentDisplayZoomMode
        ? ((id (*)(id, SEL))origCurrentDisplayZoomMode)(object, selector)
        : nil;
}

static void marbleIgnoreSetDisplayZoomMode3(id object, SEL selector, id mode, id url, BOOL transition)
{
    (void)object;
    (void)selector;
    (void)mode;
    (void)url;
    (void)transition;
}

static void marbleIgnoreSetDisplayZoomMode2(id object, SEL selector, id mode, id url)
{
    (void)object;
    (void)selector;
    (void)mode;
    (void)url;
}

static void installDisplayZoomModes(void)
{
    if (installedDisplayZoom == 15) return;
    if (!(installedDisplayZoom & 1)) {
        Class modeCls = objc_lookUpClass("DBSDisplayZoomMode");
        Method m = modeCls ? class_getInstanceMethod(modeCls, sel_registerName("size")) : NULL;
        if (structReturnMatches(m, "=dd}")) {
            IMP cur = method_getImplementation(m);
            if (cur != (IMP)marbleDisplayZoomModeSize) origDisplayZoomModeSize = cur;
            method_setImplementation(m, (IMP)marbleDisplayZoomModeSize);
            installedDisplayZoom |= 1;
        }
    }
    Class ctrlCls = objc_lookUpClass("DBSDisplayZoomConfigurationController");
    if (!ctrlCls) return;
    if (!(installedDisplayZoom & 2)) {
        Method m = class_getInstanceMethod(ctrlCls, sel_registerName("currentDisplayZoomMode"));
        if (signature(m, '@', 0, "")) {
            IMP cur = method_getImplementation(m);
            if (cur != (IMP)marbleCurrentDisplayZoomMode) origCurrentDisplayZoomMode = cur;
            method_setImplementation(m, (IMP)marbleCurrentDisplayZoomMode);
            installedDisplayZoom |= 2;
        }
    }
    if (!(installedDisplayZoom & 4)) {
        Method m = class_getInstanceMethod(ctrlCls, sel_registerName("setDisplayZoomMode:withRelaunchURL:transitionWithScreenshot:"));
        if (signature(m, 'v', 3, "@@B")) {
            method_setImplementation(m, (IMP)marbleIgnoreSetDisplayZoomMode3);
            installedDisplayZoom |= 4;
        }
    }
    if (!(installedDisplayZoom & 8)) {
        Method m = class_getInstanceMethod(ctrlCls, sel_registerName("setDisplayZoomMode:withRelaunchURL:"));
        if (signature(m, 'v', 2, "@@")) {
            method_setImplementation(m, (IMP)marbleIgnoreSetDisplayZoomMode2);
            installedDisplayZoom |= 8;
        }
    }
}

static unsigned installedStatusBarSpacing;
static IMP origDynamicSplitSetupInContainer;

static bool isHorizontalConstraintAttr(long attr)
{
    // NSLayoutAttributeLeft=1, Right=2, Leading=5, Trailing=6, CenterX=9
    return attr == 1 || attr == 2 || attr == 5 || attr == 6 || attr == 9;
}

static void shiftGuideHorizontally(id guide, id owner, double dx, const void *tag)
{
    if (!guide || !owner || dx == 0.0) return;
    SEL constraintsSel = sel_registerName("constraints");
    SEL firstItemSel = sel_registerName("firstItem");
    SEL secondItemSel = sel_registerName("secondItem");
    SEL firstAttrSel = sel_registerName("firstAttribute");
    SEL secondAttrSel = sel_registerName("secondAttribute");
    SEL constantSel = sel_registerName("constant");
    SEL setConstantSel = sel_registerName("setConstant:");
    if (!signature(class_getInstanceMethod(object_getClass(owner), constraintsSel), '@', 0, "")) return;
    id list = ((id (*)(id, SEL))objc_msgSend)(owner, constraintsSel);
    if (![list isKindOfClass:[NSArray class]]) return;
    for (id c in (NSArray *)list) {
        if (objc_getAssociatedObject(c, tag)) continue;
        Class cc = object_getClass(c);
        if (!signature(class_getInstanceMethod(cc, firstItemSel), '@', 0, "") ||
            !signature(class_getInstanceMethod(cc, secondItemSel), '@', 0, "") ||
            !signature(class_getInstanceMethod(cc, firstAttrSel), 'q', 0, "") ||
            !signature(class_getInstanceMethod(cc, secondAttrSel), 'q', 0, "") ||
            !signature(class_getInstanceMethod(cc, constantSel), 'd', 0, "") ||
            !signature(class_getInstanceMethod(cc, setConstantSel), 'v', 1, "d")) continue;
        id first = ((id (*)(id, SEL))objc_msgSend)(c, firstItemSel);
        id second = ((id (*)(id, SEL))objc_msgSend)(c, secondItemSel);
        if (first == second) continue;
        long a1 = ((long (*)(id, SEL))objc_msgSend)(c, firstAttrSel);
        long a2 = ((long (*)(id, SEL))objc_msgSend)(c, secondAttrSel);
        double delta = 0.0;
        if (first == guide && isHorizontalConstraintAttr(a1)) delta = dx;
        else if (second == guide && isHorizontalConstraintAttr(a2)) delta = -dx;
        else continue;
        double cur = ((double (*)(id, SEL))objc_msgSend)(c, constantSel);
        ((void (*)(id, SEL, double))objc_msgSend)(c, setConstantSel, cur + delta);
        objc_setAssociatedObject(c, tag, @YES, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    }
}

// Shift DynamicSplit leading/trailing layout guides symmetrically outward to
// ~47 px from both panel edges (matching Xiaomi rounded_corner_content_padding
// for marble's 100 px physical OLED corner) without touching Dynamic Island
// or calling setOffsetable:YES (which replaces layoutItem with a 0x0 view).
static id marbleDynamicSplitSetupInContainer(id obj, SEL selector, id containerView)
{
    static const char kShiftedTag = 0;
    id regions = origDynamicSplitSetupInContainer
        ? ((id (*)(id, SEL, id))origDynamicSplitSetupInContainer)(obj, selector, containerView)
        : nil;
    if (!mainScreenIsZoomed() && [regions isKindOfClass:[NSArray class]]) {
        SEL idSel = sel_registerName("identifier");
        SEL guideSel = sel_registerName("layoutGuide");
        SEL owningSel = sel_registerName("owningView");
        for (id region in (NSArray *)regions) {
            Class rc = object_getClass(region);
            if (!signature(class_getInstanceMethod(rc, idSel), '@', 0, "") ||
                !signature(class_getInstanceMethod(rc, guideSel), '@', 0, "")) continue;
            id ident = ((id (*)(id, SEL))objc_msgSend)(region, idSel);
            if (![ident isKindOfClass:[NSString class]]) continue;
            // ios-39 on 1080px: left_margin=43px, right_margin=47px.
            // Shifting -41.5pt (+1.5pt vs -43.0pt) / +19.3pt targets symmetric
            // 47px / 47px (1pt = 1080/393 px).
            double dx = 0.0;
            if ([(NSString *)ident isEqualToString:@"leading"]) dx = -41.5;
            else if ([(NSString *)ident isEqualToString:@"trailing"]) dx = 19.3;
            else continue;
            id guide = ((id (*)(id, SEL))objc_msgSend)(region, guideSel);
            if (!guide) continue;
            id owner = signature(class_getInstanceMethod(object_getClass(guide), owningSel), '@', 0, "")
                ? ((id (*)(id, SEL))objc_msgSend)(guide, owningSel) : nil;
            shiftGuideHorizontally(guide, owner ?: containerView, dx, &kShiftedTag);
        }
    }
    return regions;
}

static void installStatusBarSpacing(void)
{
    if (installedStatusBarSpacing) return;
    Class cls = objc_lookUpClass("STUIStatusBarVisualProvider_DynamicSplit");
    SEL sel = sel_registerName("setupInContainerView:");
    Method m = cls ? class_getInstanceMethod(cls, sel) : NULL;
    if (signature(m, '@', 1, "@")) {
        IMP cur = method_getImplementation(m);
        if (cur != (IMP)marbleDynamicSplitSetupInContainer)
            origDynamicSplitSetupInContainer = cur;
        method_setImplementation(m, (IMP)marbleDynamicSplitSetupInContainer);
        installedStatusBarSpacing = 1;
    }
}

static void installDisplayRadii(void)
{
    installDisplayZoomModes();
    installStatusBarSpacing();
    const bool springBoard = !strcmp(getprogname(), "SpringBoard");
    // Some SpringBoard frameworks arrive after UIKit. Retry missing getters
    // on image load even when the original display hooks are complete.
    if (!isEmbedded) isEmbedded = sel_registerName("_isEmbeddedScreen");
    installCornerMetrics(springBoard);
    if (installedRadii == (springBoard ? SpringBoardHooks : DisplayHooks)) return;
    if (!(installedRadii & ScreenRadius)) {
        Class screen = objc_lookUpClass("UIScreen");
        if (screen) {
            Method scaled = class_getInstanceMethod(screen, sel_registerName("_displayCornerRadius"));
            Method raw = class_getInstanceMethod(screen, sel_registerName("_displayCornerRadiusIgnoringZoom"));
            if (class_getInstanceMethod(screen, isEmbedded) && signature(scaled, 'd', 0, "") &&
                signature(raw, 'd', 0, "")) {
                screenRadius = method_getImplementation(scaled);
                unscaledRadius = method_getImplementation(raw);
                method_setImplementation(scaled, (IMP)deviceRadius);
                method_setImplementation(raw, (IMP)deviceRadius);
                installedRadii |= ScreenRadius;
            }
        }
    }
    if (!(installedRadii & ScreenExclusion)) {
        Class screen = objc_lookUpClass("UIScreen");
        Method excl = screen ? class_getInstanceMethod(screen, sel_registerName("_exclusionArea")) : NULL;
        if (screen && class_getInstanceMethod(screen, isEmbedded) &&
            objc_lookUpClass("UISDisplaySingleRectShape") && signature(excl, '@', 0, "")) {
            if (method_getImplementation(excl) != (IMP)deviceExclusionArea)
                screenExclusionArea = method_getImplementation(excl);
            method_setImplementation(excl, (IMP)deviceExclusionArea);
            installedRadii |= ScreenExclusion;
        }
    }
    if (!(installedRadii & InfoExclusion)) {
        Class info = objc_lookUpClass("_UIDisplayInfoProvider");
        Method excl = info ? class_getInstanceMethod(info, sel_registerName("exclusionArea")) : NULL;
        if (info && objc_lookUpClass("UISDisplaySingleRectShape") && signature(excl, '@', 0, "")) {
            if (method_getImplementation(excl) != (IMP)displayInfoExclusion)
                displayInfoExclusionArea = method_getImplementation(excl);
            method_setImplementation(excl, (IMP)displayInfoExclusion);
            installedRadii |= InfoExclusion;
        }
    }
    if (!springBoard) return;
    installLayerPositionGuard();
    installAperturePolicy();
}
#endif

#include "MarblePosterGallery.inc"

static void imageAdded(const struct mach_header *header, intptr_t slide)
{
    installPosterSectionTitles();
#ifdef MARBLE_DISPLAY_RADIUS
    installDisplayRadii();
#endif
    installDisableHardwareSurfaceRotation(header, slide);
}

static void clearDirContents(NSFileManager *fm, NSString *dir, unsigned long *removed, unsigned long *failed)
{
    BOOL isDir = NO;
    if (![fm fileExistsAtPath:dir isDirectory:&isDir] || !isDir) return;
    NSArray<NSString *> *items = [fm contentsOfDirectoryAtPath:dir error:nil];
    for (NSString *name in items) {
        NSString *path = [dir stringByAppendingPathComponent:name];
        if ([fm removeItemAtPath:path error:nil]) {
            (*removed)++;
        } else {
            (*failed)++;
        }
    }
}

static void purgeStaleIconCacheOnce(void)
{
    const char *prog = getprogname();
    if (!prog) return;
    if (strcmp(prog, "SpringBoard") != 0 &&
        strcmp(prog, "lsd") != 0 &&
        strcmp(prog, "iconservicesagent") != 0) return;
    const char *stampDir = "/private/var/mobile/Library/Caches/org.unixnu.metal";
    const char *stampPath = "/private/var/mobile/Library/Caches/org.unixnu.metal/.iconscache-purged-v123";
    (void)mkdir(stampDir, 0755);
    int fd = open(stampPath, O_WRONLY | O_CREAT | O_EXCL, 0644);
    if (fd < 0) return;
    unsigned long removed = 0;
    unsigned long failed = 0;
    @autoreleasepool {
        NSFileManager *fm = [NSFileManager defaultManager];
        NSArray<NSString *> *dirs = @[
            @"/private/var/containers/Shared/SystemGroup/systemgroup.com.apple.lsd.iconscache/Library/Caches/com.apple.IconsCache",
            @"/private/var/mobile/Library/Caches/com.apple.IconsCache",
            @"/private/var/mobile/Library/Caches/com.apple.SpringBoard/IconCache",
        ];
        for (NSString *dir in dirs) {
            clearDirContents(fm, dir, &removed, &failed);
        }
    }
    char buf[160];
    int n = snprintf(buf, sizeof(buf), "proc=%s removed=%lu failed=%lu\n", prog, removed, failed);
    if (n > 0) (void)write(fd, buf, (size_t)n);
    close(fd);
}

#include "MarbleMotionUI.inc"

#if TARGET_OS_IPHONE
#define MARBLE_DYLD_INTERPOSE(_replacement, _replacee) \
    __attribute__((used)) static struct { const void *replacement; const void *replacee; } \
    _marble_interpose_##_replacee __attribute__((section("__DATA,__interpose"))) = { \
        (const void *)(unsigned long)&_replacement, \
        (const void *)(unsigned long)&_replacee \
    };

extern CFTypeRef MGCopyAnswer(CFStringRef, CFDictionaryRef);
extern CFDictionaryRef MGCopyMultipleAnswers(CFArrayRef, CFDictionaryRef);

static CFTypeRef marbleDisplayAnswerForKey(CFStringRef key)
{
    if (!key || CFGetTypeID(key) != CFStringGetTypeID()) return NULL;
    if (CFEqual(key, CFSTR("main-screen-scale"))) {
        float scale = 3.0f;
        return CFNumberCreate(kCFAllocatorDefault, kCFNumberFloat32Type, &scale);
    }
    if (CFEqual(key, CFSTR("artwork-scale-factor"))) {
        int32_t scale = 3;
        return CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt32Type, &scale);
    }
    if (CFEqual(key, CFSTR("main-screen-width"))) {
        int32_t val = 1179;
        return CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt32Type, &val);
    }
    if (CFEqual(key, CFSTR("main-screen-height"))) {
        int32_t val = 2556;
        return CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt32Type, &val);
    }
    if (CFEqual(key, CFSTR("main-screen-pitch"))) {
        int32_t val = 460;
        return CFNumberCreate(kCFAllocatorDefault, kCFNumberSInt32Type, &val);
    }
    return NULL;
}

static CFTypeRef marbleMGCopyAnswer(CFStringRef key, CFDictionaryRef options)
{
    CFTypeRef val = marbleDisplayAnswerForKey(key);
    if (val) return val;
    return MGCopyAnswer(key, options);
}

static CFDictionaryRef marbleMGCopyMultipleAnswers(CFArrayRef keys, CFDictionaryRef options)
{
    CFDictionaryRef result = MGCopyMultipleAnswers(keys, options);
    if (!keys || !result) return result;
    static const CFStringRef kKeys[5] = {
        CFSTR("main-screen-scale"),
        CFSTR("artwork-scale-factor"),
        CFSTR("main-screen-width"),
        CFSTR("main-screen-height"),
        CFSTR("main-screen-pitch"),
    };
    CFMutableDictionaryRef mutable = NULL;
    for (unsigned i = 0; i < 5; ++i) {
        if (!CFDictionaryContainsKey(result, kKeys[i])) continue;
        CFTypeRef val = marbleDisplayAnswerForKey(kKeys[i]);
        if (!val) continue;
        if (!mutable) mutable = CFDictionaryCreateMutableCopy(kCFAllocatorDefault, 0, result);
        if (mutable) CFDictionarySetValue(mutable, kKeys[i], val);
        CFRelease(val);
    }
    if (!mutable) return result;
    CFRelease(result);
    return mutable;
}

MARBLE_DYLD_INTERPOSE(marbleMGCopyAnswer, MGCopyAnswer)
MARBLE_DYLD_INTERPOSE(marbleMGCopyMultipleAnswers, MGCopyMultipleAnswers)

#endif

__attribute__((constructor)) static void initialize(void)
{
    installMotionUI();
#ifdef MARBLE_DISPLAY_RADIUS
#if TARGET_OS_IPHONE
    installIdleAperture();
#endif
    installDisplayRadii();
#endif
    purgeStaleIconCacheOnce();
    _dyld_register_func_for_add_image(imageAdded);
#if TARGET_OS_IPHONE && defined(MARBLE_DISPLAY_RADIUS)
    // Categories can attach after dyld has announced their image.
    if (objc_lookUpClass("UIScreen"))
        dispatch_async(dispatch_get_main_queue(), ^{ installCornerMetrics(!strcmp(getprogname(), "SpringBoard")); });
#endif
}
