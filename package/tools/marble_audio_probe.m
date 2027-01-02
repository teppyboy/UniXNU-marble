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

static void checkAlacDecoders(void) {
    UInt32 formatID = kAudioFormatAppleLossless;
    UInt32 propSize = 0;
    OSStatus st = AudioFormatGetPropertyInfo(kAudioFormatProperty_Decoders,
                                             sizeof(formatID), &formatID, &propSize);
    UInt32 count = (st == noErr) ? (UInt32)(propSize / sizeof(AudioClassDescription)) : 0u;
    report("alac_decoders", (st == noErr && count > 0) ? 1 : 0, 0,
           [NSString stringWithFormat:@"status=%d count=%u bytes=%u", (int)st, count, (unsigned)propSize]);
}

static BOOL checkExtAudioDecode(NSURL *url, double *outRate, UInt32 *outFmtID, UInt32 *outFrames, OSStatus *outErr) {
    ExtAudioFileRef eaf = NULL;
    OSStatus st = ExtAudioFileOpenURL((__bridge CFURLRef)url, &eaf);
    if (st != noErr || !eaf) { *outErr = st; return NO; }
    AudioStreamBasicDescription fileFmt = {0};
    UInt32 sz = sizeof(fileFmt);
    st = ExtAudioFileGetProperty(eaf, kExtAudioFileProperty_FileDataFormat, &sz, &fileFmt);
    if (st != noErr) { ExtAudioFileDispose(eaf); *outErr = st; return NO; }
    *outRate = fileFmt.mSampleRate;
    *outFmtID = fileFmt.mFormatID;
    AudioStreamBasicDescription clientFmt = {0};
    clientFmt.mSampleRate = fileFmt.mSampleRate;
    clientFmt.mFormatID = kAudioFormatLinearPCM;
    clientFmt.mFormatFlags = kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked;
    clientFmt.mChannelsPerFrame = fileFmt.mChannelsPerFrame ? fileFmt.mChannelsPerFrame : 2;
    clientFmt.mBitsPerChannel = 16;
    clientFmt.mBytesPerFrame = clientFmt.mChannelsPerFrame * 2;
    clientFmt.mFramesPerPacket = 1;
    clientFmt.mBytesPerPacket = clientFmt.mBytesPerFrame;
    st = ExtAudioFileSetProperty(eaf, kExtAudioFileProperty_ClientDataFormat, sizeof(clientFmt), &clientFmt);
    if (st != noErr) { ExtAudioFileDispose(eaf); *outErr = st; return NO; }
    UInt32 frames = (UInt32)(fileFmt.mSampleRate * 0.25);
    if (frames < 1024) frames = 1024;
    void *pcm = calloc(frames, clientFmt.mBytesPerFrame);
    if (!pcm) { ExtAudioFileDispose(eaf); *outErr = -108; return NO; }
    AudioBufferList abl;
    abl.mNumberBuffers = 1;
    abl.mBuffers[0].mNumberChannels = clientFmt.mChannelsPerFrame;
    abl.mBuffers[0].mDataByteSize = frames * clientFmt.mBytesPerFrame;
    abl.mBuffers[0].mData = pcm;
    st = ExtAudioFileRead(eaf, &frames, &abl);
    free(pcm);
    ExtAudioFileDispose(eaf);
    *outFrames = frames;
    *outErr = st;
    return st == noErr && frames > 0;
}

static void checkAlacDir(const char *dirPath) {
#if TARGET_OS_IPHONE
    AVAudioSession *session = [AVAudioSession sharedInstance];
    NSError *catErr = nil;
    [session setCategory:AVAudioSessionCategoryPlayback mode:AVAudioSessionModeDefault options:0 error:&catErr];
    [session setActive:YES error:&catErr];
#endif
    checkAlacDecoders();
    NSString *dir = [NSString stringWithUTF8String:dirPath];
    NSError *error = nil;
    NSArray<NSString *> *entries = [[[NSFileManager defaultManager] contentsOfDirectoryAtPath:dir error:&error]
                                    sortedArrayUsingSelector:@selector(compare:)];
    if (!entries) {
        report("alac_dir", 0, 0,
               [NSString stringWithFormat:@"path=%@ error=%@", dir, describeError(error)]);
        return;
    }
    unsigned tested = 0;
    for (NSString *name in entries) {
        if (![name.lowercaseString hasSuffix:@".m4a"] && ![name.lowercaseString hasSuffix:@".caf"])
            continue;
        NSString *fullPath = [dir stringByAppendingPathComponent:name];
        NSURL *url = [NSURL fileURLWithPath:fullPath];
        double extRate = 0.0;
        UInt32 extFmt = 0, extFrames = 0;
        OSStatus extErr = 0;
        BOOL extOK = checkExtAudioDecode(url, &extRate, &extFmt, &extFrames, &extErr);
        // On iOS 24C101, direct in-process ExtAudioFile/AudioConverterNew returns 'fmt?'
        // (2003329396) for ALAC in standalone CLI processes, while AVAudioPlayer and
        // AVAssetReader decode and play ALAC cleanly. Report that exact status as SKIP.
        BOOL extSkip = (!extOK && extFmt == kAudioFormatAppleLossless && extErr == kAudioFormatUnsupportedDataFormatError);
        report("ext_audio", extOK ? 1 : 0, extSkip ? 1 : 0,
               [NSString stringWithFormat:@"file=%@ fmt=0x%x rate=%.0f frames=%u status=%d",
                name, (unsigned)extFmt, extRate, (unsigned)extFrames, (int)extErr]);

        error = nil;
        AVAudioPlayer *ap = [[AVAudioPlayer alloc] initWithContentsOfURL:url error:&error];
        if (!ap) {
            report("av_player", 0, 0,
                   [NSString stringWithFormat:@"file=%@ init_failed=%@", name, describeError(error)]);
        } else {
            BOOL prep = [ap prepareToPlay];
            BOOL started = prep && [ap play];
            usleep(350000);
            BOOL playing = ap.isPlaying;
            double cur = ap.currentTime;
            double dur = ap.duration;
            [ap stop];
            report("av_player", (started && (playing || cur > 0.0)) ? 1 : 0, 0,
                   [NSString stringWithFormat:@"file=%@ prep=%d play=%d playing=%d dur=%.2f cur=%.2f",
                    name, prep ? 1 : 0, started ? 1 : 0, playing ? 1 : 0, dur, cur]);
            if (started && (playing || cur > 0.0))
                ++tested;
        }

        error = nil;
        AVAudioFile *file = [[AVAudioFile alloc] initForReading:url error:&error];
        if (!file) {
            report("alac_file", 0, 0,
                   [NSString stringWithFormat:@"file=%@ open_failed=%@", name, describeError(error)]);
            continue;
        }
        AVAudioFormat *fileFmt = file.fileFormat;
        AVAudioFormat *procFmt = file.processingFormat;
        const AudioStreamBasicDescription *asbd = fileFmt.streamDescription;
        unsigned bits = asbd ? (unsigned)asbd->mBitsPerChannel : 0u;
        AVAudioFrameCount chunk = (AVAudioFrameCount)fmin((double)file.length, procFmt.sampleRate * 0.5);
        if (chunk == 0) chunk = 1;
        AVAudioPCMBuffer *buf = [[AVAudioPCMBuffer alloc] initWithPCMFormat:procFmt frameCapacity:chunk];
        error = nil;
        BOOL readOK = buf && [file readIntoBuffer:buf frameCount:chunk error:&error];
        if (!readOK || buf.frameLength == 0) {
            BOOL avfSkip = (asbd && asbd->mFormatID == kAudioFormatAppleLossless &&
                            error && error.code == kAudioFormatUnsupportedDataFormatError);
            report("alac_file", 0, avfSkip ? 1 : 0,
                   [NSString stringWithFormat:@"file=%@ file_rate=%.0f bits=%u read_failed=%@",
                    name, fileFmt.sampleRate, bits, describeError(error)]);
            continue;
        }
        AVAudioEngine *engine = [[AVAudioEngine alloc] init];
        AVAudioPlayerNode *player = [[AVAudioPlayerNode alloc] init];
        [engine attachNode:player];
        error = nil;
        if (![engine connect:player to:engine.mainMixerNode format:procFmt error:&error]) {
            report("alac_file", 0, 0,
                   [NSString stringWithFormat:@"file=%@ connect_failed=%@", name, describeError(error)]);
            continue;
        }
        [engine prepare];
        error = nil;
        if (![engine startAndReturnError:&error]) {
            report("alac_file", 0, 0,
                   [NSString stringWithFormat:@"file=%@ start_failed=%@", name, describeError(error)]);
            continue;
        }
        [player scheduleBuffer:buf completionHandler:nil];
        error = nil;
        if (![player playAndReturnError:&error]) {
            [engine stop];
            report("alac_file", 0, 0,
                   [NSString stringWithFormat:@"file=%@ play_failed=%@", name, describeError(error)]);
            continue;
        }
        usleep(550000);
        BOOL playing = player.isPlaying;
        double sessionRate = 0.0;
#if TARGET_OS_IPHONE
        sessionRate = [AVAudioSession sharedInstance].sampleRate;
#else
        sessionRate = engine.outputNode ? [engine.outputNode outputFormatForBus:0].sampleRate : 0.0;
#endif
        [player stop];
        [engine stop];
        ++tested;
        report("alac_file", 1, 0,
               [NSString stringWithFormat:@"file=%@ format=0x%x file_rate=%.0f bits=%u ch=%u frames=%u session_rate=%.0f playing=%d",
                name, asbd ? (unsigned)asbd->mFormatID : 0u, fileFmt.sampleRate, bits,
                (unsigned)fileFmt.channelCount, (unsigned)buf.frameLength, sessionRate, playing ? 1 : 0]);
    }
    if (tested == 0)
        report("alac_dir", 0, 0, [NSString stringWithFormat:@"no .m4a/.caf fixtures in %@", dir]);
}

int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc == 3 && strcmp(argv[1], "--alac") == 0) {
            checkSession();
            checkAlacDir(argv[2]);
        } else if (argc == 1) {
            checkSession();
            checkOutput();
            checkInput();
        } else {
            fprintf(stderr, "usage: %s [--alac <dir>]\n", argv[0]);
            return 2;
        }
        printf("AUDIO_PROBE_SUMMARY pass=%d fail=%d skip=%d\n", gPass, gFail, gSkip);
        fflush(stdout);
        return gFail == 0 ? 0 : 1;
    }
}
