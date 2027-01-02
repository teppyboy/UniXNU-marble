/* SPDX-License-Identifier: GPL-2.0-only */
/* Standalone on-device VideoToolbox probe: decodes four embedded 64x64 H.264
 * frames (solid red, x264 baseline, SPS/PPS repeated per access unit) through
 * VTDecompressionSession and reports whether the hardware decoder path is
 * used. No arguments required; --no-hardware or VT_PROBE_FORCE_SOFTWARE=1
 * forces software decode for comparison. Non-persistent, no file writes. */
#import <Foundation/Foundation.h>
#import <VideoToolbox/VideoToolbox.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <dispatch/dispatch.h>

/* Generated with:
 *   ffmpeg -f lavfi -i color=c=red:s=64x64:d=1:r=4 -vf format=yuv420p \
 *     -c:v libx264 -profile:v baseline -g 1 -keyint_min 1 -bf 0 \
 *     -x264-params "repeat-headers=1:scenecut=0" \
 *     -bsf:v filter_units=remove_types=6 -frames:v 4 -f h264 sample.h264
 */
static const uint8_t kSample[] = {
    0x00, 0x00, 0x00, 0x01, 0x67, 0x42, 0xc0, 0x0a, 0xdc, 0x42, 0x6c, 0x04,
    0x40, 0x00, 0x00, 0x03, 0x00, 0x40, 0x00, 0x00, 0x03, 0x02, 0x03, 0xc4,
    0x89, 0xe0, 0x00, 0x00, 0x00, 0x01, 0x68, 0xce, 0x0f, 0x2c, 0x80, 0x00,
    0x00, 0x01, 0x65, 0x88, 0x84, 0x04, 0xbc, 0x46, 0x28, 0x00, 0x0a, 0x8b,
    0xc7, 0x00, 0x01, 0x28, 0xd8, 0xe0, 0x00, 0x2f, 0xad, 0x27, 0x27, 0x27,
    0x5d, 0x75, 0xd7, 0x5d, 0x75, 0xd7, 0x5d, 0x75, 0xd7, 0x80, 0x00, 0x00,
    0x00, 0x01, 0x67, 0x42, 0xc0, 0x0a, 0xdc, 0x42, 0x6c, 0x04, 0x40, 0x00,
    0x00, 0x03, 0x00, 0x40, 0x00, 0x00, 0x03, 0x02, 0x03, 0xc4, 0x89, 0xe0,
    0x00, 0x00, 0x00, 0x01, 0x68, 0xce, 0x0f, 0x2c, 0x80, 0x00, 0x00, 0x01,
    0x65, 0x88, 0x82, 0x01, 0x7f, 0x11, 0x8a, 0x00, 0x03, 0x28, 0xb1, 0xc0,
    0x00, 0x4e, 0x86, 0x38, 0x00, 0x0d, 0x83, 0x49, 0xc9, 0xc9, 0xd7, 0x5d,
    0x75, 0xd7, 0x5d, 0x75, 0xd7, 0x5d, 0x75, 0xe0, 0x00, 0x00, 0x00, 0x01,
    0x67, 0x42, 0xc0, 0x0a, 0xdc, 0x42, 0x6c, 0x04, 0x40, 0x00, 0x00, 0x03,
    0x00, 0x40, 0x00, 0x00, 0x03, 0x02, 0x03, 0xc4, 0x89, 0xe0, 0x00, 0x00,
    0x00, 0x01, 0x68, 0xce, 0x0f, 0x2c, 0x80, 0x00, 0x00, 0x01, 0x65, 0x88,
    0x84, 0x05, 0xfc, 0x46, 0x28, 0x00, 0x0c, 0xa2, 0xc7, 0x00, 0x01, 0x3a,
    0x18, 0xe0, 0x00, 0x36, 0x0d, 0x27, 0x27, 0x27, 0x5d, 0x75, 0xd7, 0x5d,
    0x75, 0xd7, 0x5d, 0x75, 0xd7, 0x80, 0x00, 0x00, 0x00, 0x01, 0x67, 0x42,
    0xc0, 0x0a, 0xdc, 0x42, 0x6c, 0x04, 0x40, 0x00, 0x00, 0x03, 0x00, 0x40,
    0x00, 0x00, 0x03, 0x02, 0x03, 0xc4, 0x89, 0xe0, 0x00, 0x00, 0x00, 0x01,
    0x68, 0xce, 0x0f, 0x2c, 0x80, 0x00, 0x00, 0x01, 0x65, 0x88, 0x82, 0x01,
    0x7f, 0x11, 0x8a, 0x00, 0x03, 0x28, 0xb1, 0xc0, 0x00, 0x4e, 0x86, 0x38,
    0x00, 0x0d, 0x83, 0x49, 0xc9, 0xc9, 0xd7, 0x5d, 0x75, 0xd7, 0x5d, 0x75,
    0xd7, 0x5d, 0x75, 0xe0,
};
static const size_t kSampleSize = sizeof(kSample);
static const int kExpectedWidth = 64;
static const int kExpectedHeight = 64;

static int gPass, gFail, gSkip;

static void report(const char *name, int ok, const char *fmt, ...)
{
    char detail[256];
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(detail, sizeof(detail), fmt, ap);
    va_end(ap);
    const char *state = ok > 0 ? "PASS" : ok < 0 ? "SKIP" : "FAIL";
    if (ok > 0) gPass++;
    else if (ok < 0) gSkip++;
    else gFail++;
    printf("VT_PROBE %s %s %s\n", name, state, detail);
    fflush(stdout);
}

typedef struct {
    dispatch_semaphore_t sem;
    OSStatus status;
    CVImageBufferRef image;
} DecodeResult;

static void decodeCallback(void *refcon, void *sourceFrameRefCon, OSStatus status,
                           VTDecodeInfoFlags infoFlags, CVImageBufferRef imageBuffer,
                           CMTime pts, CMTime duration)
{
    (void)sourceFrameRefCon;
    (void)infoFlags;
    (void)pts;
    (void)duration;
    DecodeResult *result = (DecodeResult *)refcon;
    result->status = status;
    if (imageBuffer) result->image = CVPixelBufferRetain(imageBuffer);
    dispatch_semaphore_signal(result->sem);
}

typedef struct {
    const uint8_t *data;
    size_t size;
    uint8_t type;
} Nal;

static size_t parseNals(const uint8_t *buf, size_t size, Nal *out, size_t maxOut)
{
    size_t count = 0, pos = 0;
    while (pos + 3 <= size) {
        size_t sc = size;
        for (size_t i = pos; i + 3 <= size; i++) {
            if (buf[i] == 0 && buf[i + 1] == 0 && buf[i + 2] == 1) { sc = i; break; }
        }
        if (sc == size) break;
        size_t start = sc + 3;
        size_t next = size;
        for (size_t i = start; i + 3 <= size; i++) {
            if (buf[i] == 0 && buf[i + 1] == 0 && buf[i + 2] == 1) { next = i; break; }
        }
        size_t end = next;
        while (end > start && buf[end - 1] == 0) end--;
        if (end > start && count < maxOut) {
            out[count].data = buf + start;
            out[count].size = end - start;
            out[count].type = buf[start] & 0x1f;
            count++;
        }
        pos = next;
    }
    return count;
}

static uint64_t bufferChecksum(CVPixelBufferRef image, size_t *nonzeroOut)
{
    if (!image) return 0;
    if (CVPixelBufferLockBaseAddress(image, kCVPixelBufferLock_ReadOnly) != kCVReturnSuccess) return 0;
    uint8_t *base = (uint8_t *)CVPixelBufferGetBaseAddress(image);
    const size_t height = CVPixelBufferGetHeight(image);
    const size_t stride = CVPixelBufferGetBytesPerRow(image);
    uint64_t sum = 0;
    size_t nonzero = 0;
    if (base) {
        for (size_t y = 0; y < height; y++) {
            const uint8_t *row = base + y * stride;
            for (size_t x = 0; x < stride; x++) {
                sum += row[x];
                if (row[x]) nonzero++;
            }
        }
    }
    CVPixelBufferUnlockBaseAddress(image, kCVPixelBufferLock_ReadOnly);
    if (nonzeroOut) *nonzeroOut = nonzero;
    return sum;
}

static OSStatus makeSampleBuffer(CMVideoFormatDescriptionRef format, const uint8_t *nal,
                                 size_t nalSize, CMSampleBufferRef *out)
{
    const size_t packetSize = 4 + nalSize;
    uint8_t *packet = (uint8_t *)malloc(packetSize);
    if (!packet) return -1;
    packet[0] = (uint8_t)((nalSize >> 24) & 0xff);
    packet[1] = (uint8_t)((nalSize >> 16) & 0xff);
    packet[2] = (uint8_t)((nalSize >> 8) & 0xff);
    packet[3] = (uint8_t)(nalSize & 0xff);
    memcpy(packet + 4, nal, nalSize);

    CMBlockBufferRef block = NULL;
    OSStatus status = CMBlockBufferCreateWithMemoryBlock(kCFAllocatorDefault, NULL, packetSize,
        kCFAllocatorDefault, NULL, 0, packetSize, 0, &block);
    if (status == noErr)
        status = CMBlockBufferReplaceDataBytes(packet, block, 0, packetSize);
    free(packet);
    if (status != noErr) {
        if (block) CFRelease(block);
        return status;
    }
    CMFormatDescriptionRef fmt = format;
    size_t sizes[1] = {packetSize};
    CMSampleBufferRef sample = NULL;
    status = CMSampleBufferCreateReady(kCFAllocatorDefault, block, fmt, 1, 0, NULL, 1, sizes, &sample);
    CFRelease(block);
    if (status == noErr) *out = sample;
    return status;
}

int main(int argc, char **argv)
{
    @autoreleasepool {
        bool forceSoftware = false;
        for (int i = 1; i < argc; i++) {
            if (strcmp(argv[i], "--no-hardware") == 0) forceSoftware = true;
        }
        const char *env = getenv("VT_PROBE_FORCE_SOFTWARE");
        if (env && strcmp(env, "1") == 0) forceSoftware = true;

        Nal nals[32];
        const size_t nalCount = parseNals(kSample, kSampleSize, nals, 32);
        const uint8_t *sps = NULL, *pps = NULL;
        size_t spsSize = 0, ppsSize = 0;
        Nal slices[16];
        size_t sliceCount = 0;
        for (size_t i = 0; i < nalCount; i++) {
            if (nals[i].type == 7 && !sps) { sps = nals[i].data; spsSize = nals[i].size; }
            else if (nals[i].type == 8 && !pps) { pps = nals[i].data; ppsSize = nals[i].size; }
            else if ((nals[i].type == 1 || nals[i].type == 5) && sliceCount < 16) {
                slices[sliceCount++] = nals[i];
            }
        }
        if (!sps || !pps || sliceCount == 0) {
            report("parse_sample", 0, "nals=%zu sps=%zu pps=%zu slices=%zu",
                   nalCount, spsSize, ppsSize, sliceCount);
            printf("VT_PROBE_SUMMARY pass=%d fail=%d skip=%d\n", gPass, gFail, gSkip);
            return 1;
        }
        report("parse_sample", 1, "nals=%zu sps=%zu pps=%zu slices=%zu",
               nalCount, spsSize, ppsSize, sliceCount);

        CMVideoFormatDescriptionRef format = NULL;
        const uint8_t *params[2] = {sps, pps};
        const size_t paramSizes[2] = {spsSize, ppsSize};
        OSStatus status = CMVideoFormatDescriptionCreateFromH264ParameterSets(
            kCFAllocatorDefault, 2, params, paramSizes, 4, &format);
        if (status != noErr || !format) {
            report("format_description", 0, "status=%d", (int)status);
            printf("VT_PROBE_SUMMARY pass=%d fail=%d skip=%d\n", gPass, gFail, gSkip);
            return 1;
        }
        const CMVideoDimensions dims = CMVideoFormatDescriptionGetDimensions(format);
        report("format_description", dims.width == kExpectedWidth && dims.height == kExpectedHeight,
               "status=%d dims=%dx%d codec=avc1", (int)status, (int)dims.width, (int)dims.height);

        const bool hwSupported = VTIsHardwareDecodeSupported(kCMVideoCodecType_H264) ? true : false;
        if (forceSoftware) report("hw_decode_supported", -1, "supported=%d forced_software=1", hwSupported ? 1 : 0);
        else report("hw_decode_supported", hwSupported ? 1 : 0, "supported=%d forced_software=0", hwSupported ? 1 : 0);

        const void *specKeys[] = { kVTVideoDecoderSpecification_EnableHardwareAcceleratedVideoDecoder };
        const void *specValues[] = { forceSoftware ? kCFBooleanFalse : kCFBooleanTrue };
        CFDictionaryRef decoderSpec = CFDictionaryCreate(kCFAllocatorDefault, specKeys, specValues, 1,
            &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
        const void *destKeys[] = {
            kCVPixelBufferPixelFormatTypeKey,
            kCVPixelBufferWidthKey,
            kCVPixelBufferHeightKey,
            kCVPixelBufferIOSurfacePropertiesKey,
        };
        int width = kExpectedWidth, height = kExpectedHeight;
        CFNumberRef widthRef = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &width);
        CFNumberRef heightRef = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &height);
        int pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange;
        CFNumberRef formatRef = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &pixelFormat);
        CFDictionaryRef emptyIOSurface = CFDictionaryCreate(kCFAllocatorDefault, NULL, NULL, 0,
            &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
        const void *destValues[] = { formatRef, widthRef, heightRef, emptyIOSurface };
        CFDictionaryRef destAttrs = CFDictionaryCreate(kCFAllocatorDefault, destKeys, destValues, 4,
            &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks);
        CFRelease(emptyIOSurface);
        CFRelease(formatRef);
        CFRelease(widthRef);
        CFRelease(heightRef);

        DecodeResult result;
        result.sem = dispatch_semaphore_create(0);
        result.status = noErr;
        result.image = NULL;
        VTDecompressionOutputCallbackRecord callback = { decodeCallback, &result };
        VTDecompressionSessionRef session = NULL;
        status = VTDecompressionSessionCreate(kCFAllocatorDefault, format, decoderSpec, destAttrs,
                                              &callback, &session);
        CFRelease(decoderSpec);
        CFRelease(destAttrs);
        if (status != noErr || !session) {
            report("session_create", 0, "status=%d hardware_requested=%d", (int)status, forceSoftware ? 0 : 1);
            CFRelease(format);
            printf("VT_PROBE_SUMMARY pass=%d fail=%d skip=%d\n", gPass, gFail, gSkip);
            return 1;
        }
        report("session_create", 1, "status=%d hardware_requested=%d", (int)status, forceSoftware ? 0 : 1);

        CFTypeRef usingHw = NULL;
        OSStatus propStatus = VTSessionCopyProperty(session,
            kVTDecompressionPropertyKey_UsingHardwareAcceleratedVideoDecoder, kCFAllocatorDefault, &usingHw);
        if (propStatus == noErr && usingHw && CFGetTypeID(usingHw) == CFBooleanGetTypeID()) {
            const bool isHw = CFBooleanGetValue((CFBooleanRef)usingHw);
            const int expect = forceSoftware ? 0 : 1;
            report("decoder_using_hw", isHw == (expect != 0) ? 1 : 0, "using_hw=%d expected=%d", isHw ? 1 : 0, expect);
            CFRelease(usingHw);
        } else {
            report("decoder_using_hw", -1, "property_unavailable status=%d", (int)propStatus);
        }

        unsigned decoded = 0, correctDims = 0, iosurfaceFrames = 0;
        OSStatus firstError = noErr;
        uint64_t firstChecksum = 0;
        size_t firstNonzero = 0;
        int firstW = 0, firstH = 0;
        for (size_t i = 0; i < sliceCount; i++) {
            CMSampleBufferRef sample = NULL;
            status = makeSampleBuffer(format, slices[i].data, slices[i].size, &sample);
            if (status != noErr || !sample) {
                if (firstError == noErr) firstError = status;
                continue;
            }
            VTDecodeInfoFlags infoFlags = 0;
            status = VTDecompressionSessionDecodeFrame(session, sample,
                (VTDecodeFrameFlags)0, NULL, &infoFlags);
            CFRelease(sample);
            if (status != noErr) {
                if (firstError == noErr) firstError = status;
                continue;
            }
            long waited = dispatch_semaphore_wait(result.sem, dispatch_time(DISPATCH_TIME_NOW, 5 * NSEC_PER_SEC));
            if (waited != 0 || result.status != noErr || !result.image) {
                if (firstError == noErr) firstError = result.status != noErr ? result.status : -2;
                if (result.image) { CVPixelBufferRelease(result.image); result.image = NULL; }
                continue;
            }
            decoded++;
            const int w = (int)CVPixelBufferGetWidth(result.image);
            const int h = (int)CVPixelBufferGetHeight(result.image);
            if (w == kExpectedWidth && h == kExpectedHeight) correctDims++;
            if (i == 0) {
                firstW = w;
                firstH = h;
                firstChecksum = bufferChecksum(result.image, &firstNonzero);
            }
            if (CVPixelBufferGetIOSurface(result.image) != NULL) iosurfaceFrames++;
            CVPixelBufferRelease(result.image);
            result.image = NULL;
        }

        report("decode_frames", decoded == sliceCount && firstError == noErr ? 1 : 0,
               "decoded=%u/%zu error=%d", decoded, sliceCount, (int)firstError);
        report("frame_dimensions", decoded > 0 && correctDims == decoded ? 1 : 0,
               "matching=%u/%u first=%dx%d expected=%dx%d", correctDims, decoded, firstW, firstH,
               kExpectedWidth, kExpectedHeight);
        report("pixel_data", firstChecksum != 0 && firstNonzero > 0 ? 1 : 0,
               "first_checksum=0x%llx nonzero_bytes=%zu", (unsigned long long)firstChecksum, firstNonzero);
        if (iosurfaceFrames > 0)
            report("iosurface", 1, "frames_with_iosurface=%u/%u", iosurfaceFrames, decoded);
        else
            report("iosurface", -1, "frames_with_iosurface=0/%u", decoded);

        VTDecompressionSessionInvalidate(session);
        CFRelease(session);
        CFRelease(format);
        printf("VT_PROBE_SUMMARY pass=%d fail=%d skip=%d\n", gPass, gFail, gSkip);
        return gFail == 0 ? 0 : 1;
    }
}
