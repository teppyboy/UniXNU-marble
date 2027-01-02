// SPDX-License-Identifier: BSD-2-Clause-Patent
// marble on-device audio probe: AVAudioSession activation, brief low-volume
// 440 Hz output through the default route, and a brief non-persistent mic tap.
// No arguments, self-contained, completes in well under 10 seconds.
#import <Foundation/Foundation.h>
#import <AVFoundation/AVFoundation.h>
#import <AudioToolbox/AudioToolbox.h>
#import <CoreAudio/CoreAudioTypes.h>
#import <TargetConditionals.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

static int gPass, gFail, gSkip;

static void report(const char *name, int pass, int skip, NSString *detail) {
    const char *state = skip ? "SKIP" : (pass ? "PASS" : "FAIL");
    if (skip) ++gSkip;
    else if (pass) ++gPass;
    else ++gFail;
    printf("AUDIO_PROBE %s %s %s\n", name, state, detail.UTF8String ?: "");
    fflush(stdout);
}

static NSString *describeError(NSError *error) {
    if (!error) return @"none";
    return [NSString stringWithFormat:@"domain=%@ code=%ld desc=%@",
            error.domain ?: @"?", (long)error.code, error.localizedDescription ?: @"?"];
}

static void checkSession(void) {
#if TARGET_OS_IPHONE
    AVAudioSession *session = [AVAudioSession sharedInstance];
    NSError *error = nil;
    BOOL categoryOK = [session setCategory:AVAudioSessionCategoryPlayAndRecord
                                      mode:AVAudioSessionModeDefault
                                   options:0
                                     error:&error];
    if (!categoryOK) {
        report("session_category", 0, 0,
               [NSString stringWithFormat:@"setCategory failed: %@", describeError(error)]);
        return;
    }
    error = nil;
    BOOL active = [session setActive:YES error:&error];
    NSString *category = session.category ?: @"?";
    NSString *mode = session.mode ?: @"?";
    double sampleRate = session.sampleRate;
    BOOL inputAvailable = session.inputAvailable;
    NSMutableArray<NSString *> *outputs = [NSMutableArray array];
    for (AVAudioSessionPortDescription *port in session.currentRoute.outputs)
        [outputs addObject:port.portType ?: @"?"];
    NSMutableArray<NSString *> *inputs = [NSMutableArray array];
    for (AVAudioSessionPortDescription *port in session.currentRoute.inputs)
        [inputs addObject:port.portType ?: @"?"];
    NSString *detail = [NSString stringWithFormat:
        @"active=%d category=%@ mode=%@ rate=%.0f inputAvailable=%d out=[%@] in=[%@] error=%@",
        active ? 1 : 0, category, mode, sampleRate, inputAvailable ? 1 : 0,
        [outputs componentsJoinedByString:@","],
        [inputs componentsJoinedByString:@","],
        describeError(error)];
    report("session", active ? 1 : 0, 0, detail);
#else
    report("session", 0, 1, @"AVAudioSession is unavailable on this host");
#endif
}

static void checkOutput(void) {
    AVAudioEngine *engine = [[AVAudioEngine alloc] init];
    AVAudioPlayerNode *player = [[AVAudioPlayerNode alloc] init];
    const double sampleRate = 44100.0;
    const AVAudioFrameCount frames = (AVAudioFrameCount)(sampleRate * 0.3);
    AVAudioFormat *format = [[AVAudioFormat alloc] initStandardFormatWithSampleRate:sampleRate
                                                                            channels:2];
    NSError *error = nil;
    [engine attachNode:player];
    if (![engine connect:player to:engine.mainMixerNode format:format error:&error]) {
        report("output", 0, 0,
               [NSString stringWithFormat:@"connect failed: %@", describeError(error)]);
        return;
    }
    [engine prepare];

    AVAudioPCMBuffer *buffer = [[AVAudioPCMBuffer alloc] initWithPCMFormat:format
                                                             frameCapacity:frames];
    if (!buffer || !buffer.floatChannelData) {
        report("output", 0, 0, @"failed to allocate PCM buffer");
        return;
    }
    buffer.frameLength = frames;
    const double amplitude = 0.05;
    const double frequency = 440.0;
    const double twoPiF = 2.0 * M_PI * frequency;
    for (AVAudioChannelCount ch = 0; ch < format.channelCount; ++ch) {
        float *samples = buffer.floatChannelData[ch];
        for (AVAudioFrameCount i = 0; i < frames; ++i)
            samples[i] = (float)(amplitude * sin(twoPiF * (double)i / sampleRate));
    }

    error = nil;
    BOOL started = [engine startAndReturnError:&error];
    if (!started) {
        report("output", 0, 0,
               [NSString stringWithFormat:@"engine start failed: %@", describeError(error)]);
        return;
    }
    player.volume = 1.0f;
    [player scheduleBuffer:buffer completionHandler:nil];
    error = nil;
    if (![player playAndReturnError:&error]) {
        [engine stop];
        report("output", 0, 0,
               [NSString stringWithFormat:@"player play failed: %@", describeError(error)]);
        return;
    }
    usleep(350000);
    BOOL playing = player.isPlaying;
    [player stop];
    [engine stop];
    report("output", 1, 0,
           [NSString stringWithFormat:@"engine=started playing=%d dur=300ms freq=440 amp=0.05 rate=%.0f ch=%u",
            playing ? 1 : 0, sampleRate, (unsigned)format.channelCount]);
}

static void checkInput(void) {
    AVAudioEngine *engine = [[AVAudioEngine alloc] init];
    AVAudioInputNode *input = engine.inputNode;
    AVAudioFormat *format = [input inputFormatForBus:0];
    if (!format || format.sampleRate <= 0.0 || format.channelCount == 0) {
        report("mic", 0, 0,
               [NSString stringWithFormat:@"invalid input format rate=%.0f ch=%u",
                format ? format.sampleRate : 0.0,
                format ? (unsigned)format.channelCount : 0u]);
        return;
    }

    NSLock *lock = [[NSLock alloc] init];
    __block double sumSquares = 0.0;
    __block float peak = 0.0f;
    __block double sampleCount = 0.0;
    __block NSUInteger bufferCount = 0;

    NSError *tapError = nil;
    BOOL tapOK = [input installTapOnBus:0 bufferSize:1024 format:format error:&tapError block:^(AVAudioPCMBuffer *buf, AVAudioTime *when) {
        (void)when;
        if (!buf || !buf.floatChannelData) return;
        AVAudioFrameCount length = buf.frameLength;
        if (length == 0) return;
        double localSum = 0.0;
        float localPeak = 0.0f;
        double localSamples = 0.0;
        for (AVAudioChannelCount ch = 0; ch < buf.format.channelCount; ++ch) {
            const float *samples = buf.floatChannelData[ch];
            for (AVAudioFrameCount i = 0; i < length; ++i) {
                float v = samples[i];
                float a = fabsf(v);
                if (a > localPeak) localPeak = a;
                localSum += (double)v * (double)v;
            }
            localSamples += (double)length;
        }
        [lock lock];
        sumSquares += localSum;
        sampleCount += localSamples;
        if (localPeak > peak) peak = localPeak;
        ++bufferCount;
        [lock unlock];
    }];
    if (!tapOK) {
        report("mic", 0, 0,
               [NSString stringWithFormat:@"installTap failed: %@", describeError(tapError)]);
        return;
    }

    [engine prepare];
    NSError *error = nil;
    BOOL started = [engine startAndReturnError:&error];
    if (!started) {
        [input removeTapOnBus:0];
        report("mic", 0, 0,
               [NSString stringWithFormat:@"engine start failed: %@", describeError(error)]);
        return;
    }
    usleep(500000);
    [input removeTapOnBus:0];
    [engine stop];

    [lock lock];
    double rms = sampleCount > 0.0 ? sqrt(sumSquares / sampleCount) : 0.0;
    float peakValue = peak;
    NSUInteger buffers = bufferCount;
    double samples = sampleCount;
    [lock unlock];

    BOOL delivered = buffers > 0 && samples > 0.0;
    report("mic", delivered ? 1 : 0, 0,
           [NSString stringWithFormat:@"buffers=%lu samples=%.0f rms=%.6f peak=%.6f rate=%.0f ch=%u",
            (unsigned long)buffers, samples, rms, (double)peakValue,
            format.sampleRate, (unsigned)format.channelCount]);

    BOOL signal = delivered && peakValue > 0.0005f;
    report("mic_silence", signal ? 1 : 0, signal ? 0 : 1,
           [NSString stringWithFormat:@"rms=%.6f peak=%.6f %@",
            rms, (double)peakValue,
            signal ? @"signal_detected" : @"silent_input_expected_in_quiet_room"]);
}

int main(void) {
    @autoreleasepool {
        checkSession();
        checkOutput();
        checkInput();
        printf("AUDIO_PROBE_SUMMARY pass=%d fail=%d skip=%d\n", gPass, gFail, gSkip);
        fflush(stdout);
        return gFail == 0 ? 0 : 1;
    }
}
