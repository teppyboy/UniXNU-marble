// SPDX-License-Identifier: MIT
#import <Foundation/Foundation.h>
#include <assert.h>
#include <math.h>
typedef struct { double tl, tr, bl, br; } TestRadii;
typedef CGPoint TestPoint;
typedef CGSize TestSize;
typedef CGRect TestRect;
typedef struct { double top, leading, bottom, trailing; } TestInsets;
@interface UISDisplaySingleRectShape : NSObject
@property(nonatomic) TestRect rect;
- (instancetype)initWithRect:(TestRect)rect;
@end
@implementation UISDisplaySingleRectShape
- (instancetype)initWithRect:(TestRect)rect {
    if ((self = [super init])) _rect = rect;
    return self;
}
@end
@interface TestDisplayConfig : NSObject
@property(nonatomic) BOOL mainDisplay;
@property(nonatomic) TestRect bounds;
@end
@implementation TestDisplayConfig
- (BOOL)isMainDisplay { return _mainDisplay; }
@end
@interface _UIDisplayInfoProvider : NSObject
@property(nonatomic, retain) TestDisplayConfig *displayConfiguration;
@end
@implementation _UIDisplayInfoProvider
- (id)exclusionArea { return [[[UISDisplaySingleRectShape alloc] initWithRect:(TestRect){{134, 11}, {125, 37}}] autorelease]; }
@end
@interface UIScreen : NSObject
@property(nonatomic) double sceneRadius;
@property(nonatomic) BOOL embedded;
@property(nonatomic) double scale;
+ (instancetype)mainScreen;
@end
static UIScreen *gTestMainScreen;
@implementation UIScreen
+ (instancetype)mainScreen { return gTestMainScreen; }
- (void)_setSceneProvidedDisplayCornerRadius:(double)radius { _sceneRadius = radius; }
- (BOOL)_isEmbeddedScreen { return _embedded; }
- (double)_displayCornerRadius { return 55; }
- (double)_displayCornerRadiusIgnoringZoom { return 56; }
- (double)_traitCollectionDisplayCornerRadius { return 57; }
- (TestRect)_referenceBounds { return (TestRect){{0, 0}, {393, 852}}; }
- (id)_exclusionArea { return [[[UISDisplaySingleRectShape alloc] initWithRect:(TestRect){{134, 11}, {125, 37}}] autorelease]; }
@end
@interface SBSAPlatformMetricsContext : NSObject
@property(nonatomic) double displayCornerRadius;
@property(nonatomic) double displayCornerRadiusIgnoringZoom;
@end
@implementation SBSAPlatformMetricsContext
@end
@interface TestModifierBase : NSObject
@end
@implementation TestModifierBase
- (double)displayCornerRadius { return 55; }
@end
@interface SBSwitcherModifier : TestModifierBase
@end
@implementation SBSwitcherModifier
@end
@interface SBWindowingModifier : NSObject
@end
@implementation SBWindowingModifier
- (double)displayCornerRadius { return 54; }
- (TestRadii)switcherInterfaceOrientedDisplayCornerRadii { return (TestRadii){55,0,14,56}; }
@end
@interface SBFluidSwitcherViewController : NSObject
@end
@implementation SBFluidSwitcherViewController
- (TestRadii)displayCornerRadii { return (TestRadii){55,55,55,55}; }
@end
@interface SBDeviceApplicationSceneViewController : NSObject
@end
@implementation SBDeviceApplicationSceneViewController
- (TestRadii)_displayCornerRadii { return (TestRadii){55,55,55,55}; }
@end
@interface SBSystemApertureSettings : NSObject
@end
@implementation SBSystemApertureSettings
- (BOOL)backgroundBlurEnabled { return YES; }
@end
@interface SBSystemApertureViewController : NSObject
@property(nonatomic) BOOL blurViewConfigured;
@end
@implementation SBSystemApertureViewController
- (void)_configureVariableBlur { self.blurViewConfigured = YES; }
@end
@interface SBUISystemApertureLayoutMetrics : NSObject
@end
@implementation SBUISystemApertureLayoutMetrics
- (TestSize)sensorRegionSize { return (TestSize){125.0, 36.6667}; }
- (double)_minimumScreenEdgeInset { return 11.3333; }
@end
@interface TestStatusBar : NSObject
@property(nonatomic) TestRect bounds;
@property(nonatomic) long orientation;
@end
@implementation TestStatusBar
@end
@interface TestStatusBarConstraint : NSObject
@property(nonatomic, retain) id firstItem;
@property(nonatomic, retain) id secondItem;
@property(nonatomic) long firstAttribute;
@property(nonatomic) long secondAttribute;
@property(nonatomic) double constant;
@end
@implementation TestStatusBarConstraint
@end
@interface TestStatusBarView : NSObject
@property(nonatomic, retain) NSArray *constraints;
@end
@implementation TestStatusBarView
@end
@interface TestStatusBarGuide : NSObject
@property(nonatomic, retain) TestStatusBarView *owningView;
@end
@implementation TestStatusBarGuide
@end
@interface TestStatusBarRegion : NSObject
@property(nonatomic, copy) NSString *identifier;
@property(nonatomic, retain) TestStatusBarGuide *layoutGuide;
@end
@implementation TestStatusBarRegion
@end
@interface STUIStatusBarVisualProvider_DynamicSplit : NSObject
@property(nonatomic, retain) TestStatusBar *statusBar;
@property(nonatomic, retain) NSArray *regionsToReturn;
- (id)setupInContainerView:(id)containerView;
@end
@implementation STUIStatusBarVisualProvider_DynamicSplit
+ (double)height { return 53.6667; }
- (TestInsets)additionalEdgeInsetAdjustments { return (TestInsets){9, 8, 7, 6}; }
- (id)setupInContainerView:(id)containerView { (void)containerView; return _regionsToReturn; }
@end
@interface STUIStatusBarVisualProvider_DynamicSplitSmallIsland : STUIStatusBarVisualProvider_DynamicSplit
@end
@implementation STUIStatusBarVisualProvider_DynamicSplitSmallIsland
- (TestInsets)additionalEdgeInsetAdjustments { return (TestInsets){-0.3333, 0, 0, 0.6667}; }
@end
@interface STUIStatusBarVisualProvider_DynamicSplitMediumSmallIsland : STUIStatusBarVisualProvider_DynamicSplit
@end
@implementation STUIStatusBarVisualProvider_DynamicSplitMediumSmallIsland
- (TestInsets)additionalEdgeInsetAdjustments { return (TestInsets){-0.3333, 0, 0, 0.3333}; }
@end
@interface DBSDisplayZoomMode : NSObject
@property(nonatomic) unsigned long displayZoomOption;
- (TestSize)size;
@end
@implementation DBSDisplayZoomMode
- (TestSize)size { return (TestSize){960.0, 2079.0}; }
@end
@interface DBSDisplayZoomConfigurationController : NSObject
@property(nonatomic) BOOL setterCalled;
- (NSDictionary *)displayZoomModes;
- (DBSDisplayZoomMode *)currentDisplayZoomMode;
- (void)setDisplayZoomMode:(id)mode withRelaunchURL:(id)url transitionWithScreenshot:(BOOL)transition;
- (void)setDisplayZoomMode:(id)mode withRelaunchURL:(id)url;
@end
@implementation DBSDisplayZoomConfigurationController
- (NSDictionary *)displayZoomModes {
    DBSDisplayZoomMode *std = [[DBSDisplayZoomMode new] autorelease];
    std.displayZoomOption = 0;
    DBSDisplayZoomMode *zoomed = [[DBSDisplayZoomMode new] autorelease];
    zoomed.displayZoomOption = 1;
    return @{@"default": std, @"zoomed": zoomed};
}
- (DBSDisplayZoomMode *)currentDisplayZoomMode { return nil; }
- (void)setDisplayZoomMode:(id)mode withRelaunchURL:(id)url transitionWithScreenshot:(BOOL)transition {
    (void)mode; (void)url; (void)transition; _setterCalled = YES;
}
- (void)setDisplayZoomMode:(id)mode withRelaunchURL:(id)url {
    (void)mode; (void)url; _setterCalled = YES;
}
@end
@interface TestCornerRadiusConfiguration : NSObject
@property(nonatomic, readonly) double topLeft, bottomLeft, bottomRight, topRight;
@end
@implementation TestCornerRadiusConfiguration
- (id)initWithTopLeft:(double)tl bottomLeft:(double)bl bottomRight:(double)br topRight:(double)tr {
    if ((self = [super init])) {
        _topLeft = tl; _bottomLeft = bl; _bottomRight = br; _topRight = tr;
    }
    return self;
}
@end
@interface TestScene : NSObject
@property(nonatomic, retain) TestCornerRadiusConfiguration *cornerRadiusConfiguration;
@property(nonatomic, retain) TestDisplayConfig *displayConfiguration;
@end
@implementation TestScene
@end
@interface UIMutableApplicationSceneSettings : TestScene
@end
@implementation UIMutableApplicationSceneSettings
@end
@interface SBSceneSettingsUpdater : TestScene
@end
@implementation SBSceneSettingsUpdater
@end
@interface UITraitCollection : NSObject
@property(nonatomic) double storedRadius;
@end
@implementation UITraitCollection
+ (instancetype)traitCollectionWithDisplayCornerRadius:(double)radius {
    UITraitCollection *traits = [[[self alloc] init] autorelease];
    traits.storedRadius = radius;
    return traits;
}
- (double)displayCornerRadius { return _storedRadius; }
@end
@interface _UISheetPresentationMetrics : NSObject
@end
@implementation _UISheetPresentationMetrics
- (TestRadii)minimumEdgeAttachedCornerRadii { return (TestRadii){55, 0, 14, 40}; }
@end
@interface UISheetPresentationController : NSObject
@end
@implementation UISheetPresentationController
- (double)_cornerRadiusForPresentationAndDismissal { return 54; }
- (double)preferredCornerRadius { return 44; }
@end
@interface _UIWindowSceneActivationAnimator : NSObject
@end
@implementation _UIWindowSceneActivationAnimator
- (TestRadii)expectedCornerRadii { return (TestRadii){54, 50, 0, 14}; }
@end
@interface UIKBInputBackdropView : NSObject
@end
@implementation UIKBInputBackdropView
- (double)preferredCornerRadiusForState:(long long)state { return state == 1 ? 27 : 22; }
@end
typedef struct CACornerRadii { CGSize tl, bl, br, tr; } TestMask;
@interface UIKBBackdropView : NSObject
@property(nonatomic) TestMask mask;
@end
@implementation UIKBBackdropView
- (void)updateCornersWithCornerRadii:(TestMask)radii { _mask = radii; }
@end

#define MARBLE_DISPLAY_RADIUS 25.5
// macOS already loads BaseBoard. Keep the fixture independent of its ABI.
#import <objc/runtime.h>
static Class testLookup(const char *name) {
    return objc_lookUpClass(!strcmp(name, "BSCornerRadiusConfiguration") ?
                            "TestCornerRadiusConfiguration" : name);
}
#define objc_lookUpClass testLookup
#include "MarblePhoneUI.m"
#undef objc_lookUpClass
static double lateRadius(id obj, SEL selector) {
    (void)obj; (void)selector;
    return 54;
}

int main(void) {
    @autoreleasepool {
        // A UI library can load before the SpringBoard categories.
        assert([[SBSwitcherModifier new] displayCornerRadius] == 55);
        UITraitCollection *traits = [UITraitCollection traitCollectionWithDisplayCornerRadius:56];
        assert(traits.storedRadius == 25.5);
        traits.storedRadius = 60;
        assert(traits.displayCornerRadius == 25.5);
        traits.storedRadius = __DBL_MAX__;
        assert(traits.displayCornerRadius == __DBL_MAX__);
        TestCornerRadiusConfiguration *source = [[TestCornerRadiusConfiguration alloc]
            initWithTopLeft:55 bottomLeft:0 bottomRight:12 topRight:42];
        TestScene *app = [UIMutableApplicationSceneSettings new];
        app.displayConfiguration = [TestDisplayConfig new];
        app.cornerRadiusConfiguration = source;
        assert(app.cornerRadiusConfiguration == source);
        app.displayConfiguration.mainDisplay = YES;
        app.cornerRadiusConfiguration = source;
        TestCornerRadiusConfiguration *limited = app.cornerRadiusConfiguration;
        assert(limited.topLeft == 25.5 && limited.bottomLeft == 0 &&
               limited.bottomRight == 12 && limited.topRight == 25.5);
        assert(source.topLeft == 55 && source.topRight == 42);
        app.cornerRadiusConfiguration = limited;
        assert(app.cornerRadiusConfiguration == limited);
        app.cornerRadiusConfiguration = nil;
        assert(!app.cornerRadiusConfiguration);
        TestScene *sender = [SBSceneSettingsUpdater new];
        sender.cornerRadiusConfiguration = source;
        assert(sender.cornerRadiusConfiguration == source);
        TestRadii sheet = [[_UISheetPresentationMetrics new] minimumEdgeAttachedCornerRadii];
        assert(sheet.tl == 25.5 && sheet.tr == 0 && sheet.bl == 14 && sheet.br == 25.5);
        UISheetPresentationController *controller = [UISheetPresentationController new];
        assert([controller _cornerRadiusForPresentationAndDismissal] == 25.5);
        assert(controller.preferredCornerRadius == 44);
        TestRadii activation = [[_UIWindowSceneActivationAnimator new] expectedCornerRadii];
        assert(activation.tl == 25.5 && activation.tr == 25.5 && activation.bl == 0 && activation.br == 14);
        UIKBInputBackdropView *input = [UIKBInputBackdropView new];
        assert([input preferredCornerRadiusForState:1] == 25.5 && [input preferredCornerRadiusForState:0] == 22);
        UIKBBackdropView *backdrop = [UIKBBackdropView new];
        [backdrop updateCornersWithCornerRadii:(TestMask){{55,18},{0,0},{10,60},{42,44}}];
        TestMask mask = backdrop.mask;
        assert(mask.tl.width == 25.5 && mask.tl.height == 18 && !mask.bl.width && !mask.bl.height);
        assert(mask.br.width == 10 && mask.br.height == 25.5 && mask.tr.width == 25.5 && mask.tr.height == 25.5);
        puts("PASS: app scene, traits, transitions, sheets and keyboard masks");
        setprogname("SpringBoard");
        UIScreen *screen = [UIScreen new];
        gTestMainScreen = screen;
        screen.scale = 2.0;
        installedRadii &= ScreenRadius;
        installDisplayRadii();
        assert([screen _displayCornerRadius] == 55 && [screen _displayCornerRadiusIgnoringZoom] == 56);
        assert([screen _traitCollectionDisplayCornerRadius] == 57);
        TestRect extHole = [[screen _exclusionArea] rect];
        assert(extHole.origin.x == 134 && extHole.origin.y == 11 && extHole.size.width == 125 && extHole.size.height == 37);
        sender.cornerRadiusConfiguration = source;
        assert(sender.cornerRadiusConfiguration.topLeft == 25.5);
        [screen _setSceneProvidedDisplayCornerRadius:55];
        assert(screen.sceneRadius == 55);
        screen.embedded = YES;
        [screen _setSceneProvidedDisplayCornerRadius:55];
        assert(screen.sceneRadius == 25.5);
        assert([screen _displayCornerRadius] == 25.5 && [screen _displayCornerRadiusIgnoringZoom] == 25.5);
        double expectedW = 284.0 / 3.0, expectedH = 110.0 / 3.0, expectedX = (393.0 - expectedW) * 0.5;
        TestRect hole = [[screen _exclusionArea] rect];
        assert(fabs(hole.origin.x - expectedX) < 1e-6 && fabs(hole.origin.y - 4.0) < 1e-6);
        assert(fabs(hole.size.width - expectedW) < 1e-6 && fabs(hole.size.height - expectedH) < 1e-6);
        _UIDisplayInfoProvider *info = [_UIDisplayInfoProvider new];
        TestDisplayConfig *cfg = [TestDisplayConfig new];
        cfg.bounds = (TestRect){{0, 0}, {393, 852}};
        info.displayConfiguration = cfg;
        TestRect extInfoHole = [[info exclusionArea] rect];
        assert(extInfoHole.size.width == 125);
        cfg.mainDisplay = YES;
        TestRect infoHole = [[info exclusionArea] rect];
        assert(fabs(infoHole.origin.x - expectedX) < 1e-6 && fabs(infoHole.size.width - expectedW) < 1e-6);
        TestRadii a = [[SBFluidSwitcherViewController new] displayCornerRadii];
        TestRadii b = [[SBDeviceApplicationSceneViewController new] _displayCornerRadii];
        assert(a.tl == 25.5 && a.tr == 25.5 && a.bl == 25.5 && a.br == 25.5);
        assert(!memcmp(&a, &b, sizeof(a)));
        assert(installedRadii == SpringBoardHooks);
        assert([screen _traitCollectionDisplayCornerRadius] == 25.5);
        SBSAPlatformMetricsContext *context = [SBSAPlatformMetricsContext new];
        context.displayCornerRadius = 55;
        context.displayCornerRadiusIgnoringZoom = 56;
        installDisplayRadii();
        assert(context.displayCornerRadius == 25.5 && context.displayCornerRadiusIgnoringZoom == 25.5);
        context.displayCornerRadius = 0;
        context.displayCornerRadiusIgnoringZoom = 13;
        assert(context.displayCornerRadius == 0 && context.displayCornerRadiusIgnoringZoom == 13);
        assert([[TestModifierBase new] displayCornerRadius] == 55);
        assert([[SBSwitcherModifier new] displayCornerRadius] == 25.5);
        SBWindowingModifier *modifier = [SBWindowingModifier new];
        assert(modifier.displayCornerRadius == 25.5);
        TestRadii oriented = modifier.switcherInterfaceOrientedDisplayCornerRadii;
        assert(oriented.tl == 25.5 && oriented.tr == 0 && oriented.bl == 14 && oriented.br == 25.5);
        Class late = objc_allocateClassPair([NSObject class], "SBReachabilityBackgroundView", 0);
        SEL getter = sel_registerName("_displayCornerRadius");
        assert(late && class_addMethod(late, getter, (IMP)lateRadius, "d@:"));
        objc_registerClassPair(late);
        installDisplayRadii();
        id view = [late new];
        assert(((double (*)(id, SEL))objc_msgSend)(view, getter) == 25.5);
        puts("PASS: late-loaded classes, traits, metrics and per-corner limits");
        assert(installedStatusBarSpacing == 1);
        TestStatusBarView *sbView = [TestStatusBarView new];
        TestStatusBarGuide *leadGuide = [TestStatusBarGuide new];
        leadGuide.owningView = sbView;
        TestStatusBarGuide *trailGuide = [TestStatusBarGuide new];
        trailGuide.owningView = sbView;
        TestStatusBarGuide *islandGuide = [TestStatusBarGuide new];
        islandGuide.owningView = sbView;
        TestStatusBarConstraint *cLead = [TestStatusBarConstraint new];
        cLead.firstItem = leadGuide; cLead.secondItem = sbView; cLead.firstAttribute = 5; cLead.secondAttribute = 5; cLead.constant = 10.0;
        TestStatusBarConstraint *cLeadVert = [TestStatusBarConstraint new];
        cLeadVert.firstItem = leadGuide; cLeadVert.secondItem = sbView; cLeadVert.firstAttribute = 3; cLeadVert.secondAttribute = 3; cLeadVert.constant = 12.0;
        TestStatusBarConstraint *cTrail = [TestStatusBarConstraint new];
        cTrail.firstItem = trailGuide; cTrail.secondItem = sbView; cTrail.firstAttribute = 6; cTrail.secondAttribute = 6; cTrail.constant = -8.0;
        TestStatusBarConstraint *cTrailRev = [TestStatusBarConstraint new];
        cTrailRev.firstItem = sbView; cTrailRev.secondItem = trailGuide; cTrailRev.firstAttribute = 2; cTrailRev.secondAttribute = 2; cTrailRev.constant = 6.0;
        TestStatusBarConstraint *cIsland = [TestStatusBarConstraint new];
        cIsland.firstItem = islandGuide; cIsland.secondItem = sbView; cIsland.firstAttribute = 9; cIsland.secondAttribute = 9; cIsland.constant = 0.0;
        sbView.constraints = @[cLead, cLeadVert, cTrail, cTrailRev, cIsland];
        TestStatusBarRegion *rLead = [TestStatusBarRegion new];
        rLead.identifier = @"leading"; rLead.layoutGuide = leadGuide;
        TestStatusBarRegion *rTrail = [TestStatusBarRegion new];
        rTrail.identifier = @"trailing"; rTrail.layoutGuide = trailGuide;
        TestStatusBarRegion *rIsland = [TestStatusBarRegion new];
        rIsland.identifier = @"systemAperture"; rIsland.layoutGuide = islandGuide;
        STUIStatusBarVisualProvider_DynamicSplit *dyn = [STUIStatusBarVisualProvider_DynamicSplit new];
        dyn.regionsToReturn = @[rLead, rTrail, rIsland];
        [dyn setupInContainerView:sbView];
        assert(fabs(cLead.constant - (10.0 - 41.5)) < 1e-6);
        assert(fabs(cLeadVert.constant - 12.0) < 1e-6);
        assert(fabs(cTrail.constant - (-8.0 + 19.3)) < 1e-6);
        assert(fabs(cTrailRev.constant - (6.0 - 19.3)) < 1e-6);
        assert(fabs(cIsland.constant) < 1e-6);
        [dyn setupInContainerView:sbView];
        assert(fabs(cLead.constant - (10.0 - 41.5)) < 1e-6);
        assert(fabs(cTrail.constant - (-8.0 + 19.3)) < 1e-6);
        puts("PASS: DynamicSplit status bar horizontal spacing and dedupe");
        assert(installedDisplayZoom == 15);
        DBSDisplayZoomMode *zm = [DBSDisplayZoomMode new];
        for (unsigned long opt = 0; opt <= 3; ++opt) {
            zm.displayZoomOption = opt;
            TestSize s = [zm size];
            assert(s.width == 1179.0 && s.height == 2556.0);
        }
        DBSDisplayZoomConfigurationController *zoomCtrl = [DBSDisplayZoomConfigurationController new];
        assert([[zoomCtrl currentDisplayZoomMode] displayZoomOption] == 0);
        [zoomCtrl setDisplayZoomMode:zm withRelaunchURL:nil transitionWithScreenshot:YES];
        [zoomCtrl setDisplayZoomMode:zm withRelaunchURL:nil];
        assert(!zoomCtrl.setterCalled);
        SBSystemApertureViewController *island = [SBSystemApertureViewController new];
        [island _configureVariableBlur];
        assert(island.blurViewConfigured);
        assert(![[SBSystemApertureSettings new] backgroundBlurEnabled]);
        SBUISystemApertureLayoutMetrics *metrics = [SBUISystemApertureLayoutMetrics new];
        TestSize s = [metrics sensorRegionSize];
        assert(fabs(s.width - expectedW) < 1e-6 && fabs(s.height - expectedH) < 1e-6);
        assert([metrics _minimumScreenEdgeInset] == 4.0);
        puts("PASS: preserve variable blur view and disable backdrop via settings");
        puts("PASS: short island (284x110 px), displayInfo exclusionArea, and 3x DisplayZoom mode");
        puts("PASS: embedded display, external display, switcher and launch radii");
    }
}
