// SPDX-License-Identifier: BSD-2-Clause-Patent
// Standalone on-device haptics probe: exercises CoreHaptics, AudioToolbox
// system vibration and UIKit impact feedback, then reports PASS/FAIL/SKIP.
#import <Foundation/Foundation.h>
#import <AudioToolbox/AudioToolbox.h>
#if __has_include(<CoreHaptics/CoreHaptics.h>)
#import <CoreHaptics/CoreHaptics.h>
#define MARBLE_HAVE_COREHAPTICS 1
#else
#define MARBLE_HAVE_COREHAPTICS 0
#endif
#if __has_include(<UIKit/UIKit.h>)
#import <UIKit/UIKit.h>
#define MARBLE_HAVE_UIKIT 1
#else
#define MARBLE_HAVE_UIKIT 0
#endif

static unsigned gPass, gFail, gSkip;

static void report(const char *name, int result, NSString *detail) {
    const char *state = result > 0 ? "PASS" : result < 0 ? "FAIL" : "SKIP";
    if (result > 0) ++gPass;
    else if (result < 0) ++gFail;
    else ++gSkip;
    NSString *text = detail ? detail : @"";
    text = [text stringByReplacingOccurrencesOfString:@"\n" withString:@" "];
    printf("HAPTICS_PROBE %s %s %s\n", name, state, text.UTF8String);
    fflush(stdout);
}

static NSString *describeError(NSError *error) {
    if (!error) return @"none";
    return [NSString stringWithFormat:@"domain=%@ code=%ld %@",
        error.domain ?: @"?", (long)error.code, error.localizedDescription ?: @""];
}

static void probeCoreHaptics(void) {
#if MARBLE_HAVE_COREHAPTICS
    @try {
        id<CHHapticDeviceCapability> capability = [CHHapticEngine capabilitiesForHardware];
        if (!capability) {
            report("corehaptics_capability", 0, @"capabilitiesForHardware returned nil");
            return;
        }
        if (!capability.supportsHaptics) {
            report("corehaptics_capability", 0, @"supportsHaptics=NO");
            return;
        }
        report("corehaptics_capability", 1, @"supportsHaptics=YES");

        NSError *error = nil;
        CHHapticEngine *engine = [[CHHapticEngine alloc] initAndReturnError:&error];
        if (!engine) {
            report("corehaptics_engine", -1, describeError(error));
            return;
        }
        engine.playsHapticsOnly = YES;
        error = nil;
        if (![engine startAndReturnError:&error]) {
            report("corehaptics_engine", -1, describeError(error));
            return;
        }
        report("corehaptics_engine", 1, @"started");

        error = nil;
        CHHapticEventParameter *intensity =
            [[CHHapticEventParameter alloc] initWithParameterID:CHHapticEventParameterIDHapticIntensity value:0.35];
        CHHapticEventParameter *sharpness =
            [[CHHapticEventParameter alloc] initWithParameterID:CHHapticEventParameterIDHapticSharpness value:0.5];
        NSArray<CHHapticEventParameter *> *parameters = @[intensity, sharpness];
        CHHapticEvent *transient = [[CHHapticEvent alloc] initWithEventType:CHHapticEventTypeHapticTransient
            parameters:parameters relativeTime:0];
        CHHapticEvent *continuous = [[CHHapticEvent alloc] initWithEventType:CHHapticEventTypeHapticContinuous
            parameters:parameters relativeTime:0.05 duration:0.15];
        CHHapticPattern *pattern = [[CHHapticPattern alloc] initWithEvents:@[transient, continuous]
            parameters:@[] error:&error];
        if (!pattern) {
            report("corehaptics_pattern", -1, describeError(error));
            [engine stopWithCompletionHandler:nil];
            return;
        }
        error = nil;
        id<CHHapticPatternPlayer> player = [engine createPlayerWithPattern:pattern error:&error];
        if (!player) {
            report("corehaptics_player", -1, describeError(error));
            [engine stopWithCompletionHandler:nil];
            return;
        }
        error = nil;
        BOOL started = [player startAtTime:CHHapticTimeImmediate error:&error];
        if (!started) {
            report("corehaptics_play", -1, describeError(error));
            [engine stopWithCompletionHandler:nil];
            return;
        }
        report("corehaptics_play", 1, @"transient+continuous 200ms started");
        [NSThread sleepForTimeInterval:0.4];
        [player stopAtTime:CHHapticTimeImmediate error:nil];
        [engine stopWithCompletionHandler:nil];
    } @catch (NSException *exception) {
        report("corehaptics_engine", -1, [NSString stringWithFormat:@"exception %@: %@",
            exception.name ?: @"?", exception.reason ?: @""]);
    }
#else
    report("corehaptics_engine", 0, @"CoreHaptics framework unavailable at build time");
#endif
}

static void probeSystemVibrate(void) {
    // AudioServicesPlaySystemSound returns void; success means the call did not
    // raise and the process survived it.
    @try {
        AudioServicesPlaySystemSound(kSystemSoundID_Vibrate);
        report("audioservices_vibrate", 1, @"kSystemSoundID_Vibrate invoked");
    } @catch (NSException *exception) {
        report("audioservices_vibrate", -1, [NSString stringWithFormat:@"exception %@: %@",
            exception.name ?: @"?", exception.reason ?: @""]);
    }
}

static void probeUIKitImpact(void) {
#if MARBLE_HAVE_UIKIT
    @try {
        UIImpactFeedbackGenerator *generator =
            [[UIImpactFeedbackGenerator alloc] initWithStyle:UIImpactFeedbackStyleMedium];
        if (!generator) {
            report("uikit_impact", 0, @"generator unavailable");
            return;
        }
        [generator prepare];
        [generator impactOccurred];
        [NSThread sleepForTimeInterval:0.1];
        report("uikit_impact", 1, @"UIImpactFeedbackStyleMedium impactOccurred");
    } @catch (NSException *exception) {
        report("uikit_impact", -1, [NSString stringWithFormat:@"exception %@: %@",
            exception.name ?: @"?", exception.reason ?: @""]);
    }
#else
    report("uikit_impact", 0, @"UIKit unavailable at build time");
#endif
}

int main(void) {
    @autoreleasepool {
        probeCoreHaptics();
        probeSystemVibrate();
        probeUIKitImpact();
        printf("HAPTICS_PROBE_SUMMARY pass=%u fail=%u skip=%u\n", gPass, gFail, gSkip);
        fflush(stdout);
        return gFail == 0 ? 0 : 1;
    }
}
