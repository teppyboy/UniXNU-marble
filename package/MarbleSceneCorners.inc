// SPDX-License-Identifier: MIT
// 24C101 sends a BSCornerRadiusConfiguration over scene settings. Normalize
// the copy at the scene boundary, before UIKit snapshots it for transitions.
// Never mutate the shared configuration, CALayer or individual control styles.
@protocol MarbleSceneCorners
- (double)topLeft;
- (double)bottomLeft;
- (double)bottomRight;
- (double)topRight;
- (id)initWithTopLeft:(double)tl bottomLeft:(double)bl bottomRight:(double)br topRight:(double)tr;
@end

static id sceneDisplay(id scene, SEL sel)
{
    if (!scene || !signature(class_getInstanceMethod(object_getClass(scene), sel), '@', 0, "")) return nil;
    return ((id (*)(id, SEL))objc_msgSend)(scene, sel);
}

static id sceneCorners(id value, id display)
{
    if (!value) return nil;
    SEL main = sel_registerName("isMainDisplay");
    if (display && signature(class_getInstanceMethod(object_getClass(display), main), 'B', 0, "") &&
        !((BOOL (*)(id, SEL))objc_msgSend)(display, main)) return value;
    Class cls = objc_lookUpClass("BSCornerRadiusConfiguration");
    if (!cls || ![value isKindOfClass:cls]) return value;
    id<MarbleSceneCorners> old = value;
    double tl = old.topLeft, bl = old.bottomLeft, br = old.bottomRight, tr = old.topRight;
    if (tl == panelCorner(tl) && bl == panelCorner(bl) &&
        br == panelCorner(br) && tr == panelCorner(tr)) return value;
    id copy = [(id<MarbleSceneCorners>)[cls alloc] initWithTopLeft:panelCorner(tl)
        bottomLeft:panelCorner(bl) bottomRight:panelCorner(br) topRight:panelCorner(tr)];
    return [copy autorelease] ?: value;
}

static void installSceneCorners(bool springBoard)
{
    static struct {
        const char *owner, *display;
        bool installed;
    } paths[] = {
        {"UIMutableApplicationSceneSettings", "displayConfiguration", false},
        {"SBSceneSettingsUpdater", "displayConfiguration", false},
        {"SBSingleSceneController", "targetDisplayConfiguration", false},
    };
    Class cls = objc_lookUpClass("BSCornerRadiusConfiguration");
    if (!cls) return;
    static bool checked;
    if (!checked) {
        SEL init = @selector(initWithTopLeft:bottomLeft:bottomRight:topRight:);
        if (!signature(class_getInstanceMethod(cls, init), '@', 4, "dddd")) return;
        SEL edges[] = {@selector(topLeft), @selector(bottomLeft), @selector(bottomRight), @selector(topRight)};
        for (unsigned i = 0; i < 4; ++i)
            if (!signature(class_getInstanceMethod(cls, edges[i]), 'd', 0, "")) return;
        checked = true;
    }
    SEL setter = sel_registerName("setCornerRadiusConfiguration:");
    for (unsigned i = 0; i < sizeof(paths)/sizeof(paths[0]); ++i) {
        if (paths[i].installed || (i && !springBoard)) continue;
        Class owner = objc_lookUpClass(paths[i].owner);
        Method method = owner ? class_getInstanceMethod(owner, setter) : NULL;
        if (!signature(method, 'v', 1, "@")) continue;
        IMP original = method_getImplementation(method);
        SEL display = sel_registerName(paths[i].display);
        paths[i].installed = true;
        IMP hook = imp_implementationWithBlock(^(id obj, id config) {
            id adjusted = config ? sceneCorners(config, sceneDisplay(obj, display)) : nil;
            ((void (*)(id, SEL, id))original)(obj, setter, adjusted);
        });
        if (hook) class_replaceMethod(owner, setter, hook, method_getTypeEncoding(method));
        else paths[i].installed = false;
    }
}

// The keyboard computes its own radius per visual state, then applies a
// separate elliptical mask. Keep both axes and each zero corner independent.
typedef struct { MarbleSize edge[4]; } MarbleKeyboardMask;

static void installKeyboardCorners(void)
{
    static bool stateInstalled, maskInstalled;
    if (!stateInstalled) {
        Class cls = objc_lookUpClass("UIKBInputBackdropView");
        SEL sel = sel_registerName("preferredCornerRadiusForState:");
        Method m = cls ? class_getInstanceMethod(cls, sel) : NULL;
        if (signature(m, 'd', 1, "q")) {
            IMP original = method_getImplementation(m);
            stateInstalled = true;
            IMP hook = imp_implementationWithBlock(^double(id obj, long long state) {
                return panelCorner(((double (*)(id, SEL, long long))original)(obj, sel, state));
            });
            if (hook) class_replaceMethod(cls, sel, hook, method_getTypeEncoding(m));
            else stateInstalled = false;
        }
    }
    if (!maskInstalled) {
        Class cls = objc_lookUpClass("UIKBBackdropView");
        SEL sel = sel_registerName("updateCornersWithCornerRadii:");
        Method m = cls ? class_getInstanceMethod(cls, sel) : NULL;
        if (!signature(m, 'v', 1, "{")) return;
        char *type = method_copyArgumentType(m, 2);
        bool match = type && !strcmp(type, "{CACornerRadii={CGSize=dd}{CGSize=dd}{CGSize=dd}{CGSize=dd}}");
        free(type);
        if (!match) return;
        IMP original = method_getImplementation(m);
        maskInstalled = true;
        IMP hook = imp_implementationWithBlock(^(id obj, MarbleKeyboardMask mask) {
            for (unsigned i = 0; i < 4; ++i) {
                mask.edge[i].width = panelCorner(mask.edge[i].width);
                mask.edge[i].height = panelCorner(mask.edge[i].height);
            }
            ((void (*)(id, SEL, MarbleKeyboardMask))original)(obj, sel, mask);
        });
        if (hook) class_replaceMethod(cls, sel, hook, method_getTypeEncoding(m));
        else maskInstalled = false;
    }
}

// UIKit also reads the stored builtin traits directly when merging collections.
static void installDisplayCornerInputs(void)
{
    static bool screenInstalled, traitInstalled;
    if (!screenInstalled) {
        Class cls = objc_lookUpClass("UIScreen");
        SEL sel = sel_registerName("_setSceneProvidedDisplayCornerRadius:");
        Method m = cls ? class_getInstanceMethod(cls, sel) : NULL;
        if (signature(m, 'v', 1, "d") && class_getInstanceMethod(cls, isEmbedded)) {
            IMP original = method_getImplementation(m);
            screenInstalled = true;
            IMP hook = imp_implementationWithBlock(^(id obj, double radius) {
                if (((BOOL (*)(id, SEL))objc_msgSend)(obj, isEmbedded)) radius = panelCorner(radius);
                ((void (*)(id, SEL, double))original)(obj, sel, radius);
            });
            if (hook) class_replaceMethod(cls, sel, hook, method_getTypeEncoding(m));
            else screenInstalled = false;
        }
    }
    if (!traitInstalled) {
        Class meta = object_getClass(objc_lookUpClass("UITraitCollection"));
        SEL sel = sel_registerName("traitCollectionWithDisplayCornerRadius:");
        Method m = meta ? class_getInstanceMethod(meta, sel) : NULL;
        if (!signature(m, '@', 1, "d")) return;
        IMP original = method_getImplementation(m);
        traitInstalled = true;
        IMP hook = imp_implementationWithBlock(^id(id obj, double radius) {
            return ((id (*)(id, SEL, double))original)(obj, sel, panelCorner(radius));
        });
        if (hook) class_replaceMethod(meta, sel, hook, method_getTypeEncoding(m));
        else traitInstalled = false;
    }
}
