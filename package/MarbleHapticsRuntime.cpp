// SPDX-License-Identifier: BSD-2-Clause-Patent
// Actuator PCM envelope to the HAP520 DIRECT_PLAY carrier. The board voltage
// cap stays 1450 mV. Each segment carries two milliseconds of envelope and the
// carrier period derived from the packet's zero crossings; the worker owns
// every SPMI write and stops on silence, close and underflow.
#include <IOKit/IOLib.h>
#include <IOKit/IOLocks.h>
#include <kern/clock.h>
#include <kern/thread.h>
#include <mach/mach_time.h>
#include <sys/conf.h>
#include <sys/errno.h>
#include <sys/stat.h>
#include <sys/uio.h>
#include <miscfs/devfs/devfs.h>
#include "MarbleHapticsAbi.h"
#include "MarbleHapticsMath.h"

extern "C" {
extern volatile uint32_t marble_haptics_play_count;
int native_marble_haptics_drive(unsigned amplitude, unsigned periodUs);
unsigned native_marble_haptics_period_us(void);
int native_marble_haptics_quiet(void);
int native_marble_haptics_power_down(void);
void native_marble_haptics_runtime(void);
void native_marble_haptics_runtime_stop(void);
// ready, opens, writes, frames, loud frames, queued segments, consumed segments,
// hardware starts, stops, rejected packets, last error, peak PCM, queue high
// water, active, clients, STOPs, late segments, generation, STARTs, amplitude.
// [20] delayed power downs, [21..23] last pulse input/output peaks and
// scheduled duration in microseconds, [24] last sustained amplitude.
volatile uint32_t marble_haptics_runtime_stats[32];
}

namespace {
constexpr unsigned kSegments = 512, kFramesPerSegment = 96;
struct Segment { uint64_t at, end; uint32_t amplitude, generation, periodUs; };
Segment queue[kSegments];
IOLock *lock;
unsigned head, count, generation;
bool online, stopping, opened;
uint64_t ticksPerSecond;
int majorNumber = -1;
void *deviceNode;

uint64_t frameTicks(unsigned frames) { return ticksPerSecond * frames / MARBLE_HAPTICS_RATE; }
void error(int value) { marble_haptics_runtime_stats[10] = uint32_t(value); }
void resetQueue() {
    head = count = 0;
    ++generation;
    marble_haptics_runtime_stats[17] = generation;
    IOLockWakeup(lock, &count, false);
}
int deviceOpen(dev_t, int, int, struct proc *) {
    if (!lock) return ENXIO;
    IOLockLock(lock);
    int result = !online || stopping ? ENXIO : opened ? EBUSY : 0;
    if (!result) {
        opened = true;
        resetQueue();
        ++marble_haptics_runtime_stats[1];
        marble_haptics_runtime_stats[14] = 1;
    }
    IOLockUnlock(lock);
    return result;
}
int deviceClose(dev_t, int, int, struct proc *) {
    IOLockLock(lock);
    opened = false;
    marble_haptics_runtime_stats[14] = 0;
    resetQueue();
    IOLockUnlock(lock);
    return 0;
}
int deviceWrite(dev_t, struct uio *uio, int) {
    const auto bytes = uio_resid(uio);
    if (bytes < int(sizeof(MarbleHapticsPacket)) ||
        bytes > int(sizeof(MarbleHapticsPacket) + MARBLE_HAPTICS_MAX_FRAMES * 2)) return EINVAL;
    auto *buffer = static_cast<uint8_t *>(IOMalloc(size_t(bytes)));
    if (!buffer) return ENOMEM;
    int result = uiomove(reinterpret_cast<char *>(buffer), int(bytes), uio);
    const auto *packet = reinterpret_cast<const MarbleHapticsPacket *>(buffer);
    if (!result && (packet->magic != MARBLE_HAPTICS_MAGIC || packet->version != MARBLE_HAPTICS_VERSION ||
        packet->rate != MARBLE_HAPTICS_RATE || packet->reserved ||
        packet->frames > MARBLE_HAPTICS_MAX_FRAMES ||
        bytes != int(sizeof(*packet) + packet->frames * 2) ||
        packet->flags & ~(MARBLE_HAPTICS_START | MARBLE_HAPTICS_STOP) ||
        (packet->flags && packet->frames))) result = EINVAL;
    if (!result) {
        IOLockLock(lock);
        if (!online || stopping || !opened) result = ENXIO;
        else if (packet->flags) {
            resetQueue();
            if (packet->flags & MARBLE_HAPTICS_STOP) ++marble_haptics_runtime_stats[15];
            if (packet->flags & MARBLE_HAPTICS_START) ++marble_haptics_runtime_stats[18];
        } else {
            const uint64_t now = mach_absolute_time();
            const uint64_t at = packet->host_time ? packet->host_time : now;
            const unsigned needed = (packet->frames + kFramesPerSegment - 1) / kFramesPerSegment;
            if (at > now + ticksPerSecond || (at < now && now-at > ticksPerSecond / 10)) {
                const auto *pcm = reinterpret_cast<const int16_t *>(packet + 1);
                unsigned peak = 0;
                for (unsigned i=0; i<packet->frames; ++i) {
                    const unsigned magnitude = pcm[i]<0 ? -int(pcm[i]) : int(pcm[i]);
                    if (magnitude>peak) peak=magnitude;
                }
                marble_haptics_runtime_stats[25] = peak;
                marble_haptics_runtime_stats[26] = uint32_t(int64_t(at-now)/int64_t(ticksPerSecond/1000));
                // Discard expired silence without failing the HAL write.
                // Never replay a late vibration or drop a queued stop.
                if (peak<128 && at<now && !count && !marble_haptics_runtime_stats[13])
                    ++marble_haptics_runtime_stats[27];
                else result = ERANGE;
            }
            else if (needed > kSegments - count) result = EWOULDBLOCK;
            else {
                const auto *samples = reinterpret_cast<const int16_t *>(packet + 1);
                unsigned packetPeak = 0;
                for (unsigned i = 0; i < packet->frames; ++i) {
                    int sample = samples[i];
                    unsigned magnitude = unsigned(sample < 0 ? -sample : sample);
                    if (magnitude > packetPeak) packetPeak = magnitude;
                    if (sample) ++marble_haptics_runtime_stats[4];
                }
                if (packetPeak > marble_haptics_runtime_stats[11]) marble_haptics_runtime_stats[11] = packetPeak;
                const unsigned periodUs = marble_haptics_estimate_period_us(samples, packet->frames, MARBLE_HAPTICS_RATE);
                ++marble_haptics_runtime_stats[2];
                marble_haptics_runtime_stats[3] += packet->frames;
                // Avoid waking the worker thread or arming 2 ms segment timers for
                // silence when the queue is empty and the actuator is already quiet.
                if (packetPeak < 128 && !count && !marble_haptics_runtime_stats[13]) {
                    /* nothing to schedule */
                } else {
                    for (unsigned offset = 0; offset < packet->frames; offset += kFramesPerSegment) {
                        const unsigned frames = packet->frames - offset < kFramesPerSegment ?
                            packet->frames - offset : kFramesPerSegment;
                        unsigned peak = 0;
                        for (unsigned i = 0; i < frames; ++i) {
                            int sample = samples[offset + i];
                            unsigned magnitude = unsigned(sample < 0 ? -sample : sample);
                            if (magnitude > peak) peak = magnitude;
                        }
                        Segment &segment = queue[(head + count) % kSegments];
                        segment = {at + frameTicks(offset), at + frameTicks(offset + frames),
                            marble_haptics_segment_amplitude(peak), generation, periodUs};
                        ++count;
                    }
                    marble_haptics_runtime_stats[5] += needed;
                    if (count > marble_haptics_runtime_stats[12]) marble_haptics_runtime_stats[12] = count;
                    IOLockWakeup(lock, &count, false);
                }
            }
        }
        IOLockUnlock(lock);
    }
    if (result) { ++marble_haptics_runtime_stats[9]; error(result); }
    IOFree(buffer, size_t(bytes));
    return result;
}
struct cdevsw deviceSwitch = {
    .d_open = deviceOpen, .d_close = deviceClose, .d_read = eno_rdwrt,
    .d_write = deviceWrite, .d_ioctl = eno_ioctl, .d_stop = eno_stop,
    .d_reset = eno_reset, .d_ttys = nullptr, .d_select = eno_select,
    .d_mmap = eno_mmap, .d_strategy = eno_strat,
    .d_reserved_1 = eno_getc, .d_reserved_2 = eno_putc, .d_type = 0
};
}

extern "C" void native_marble_haptics_runtime(void) {
    lock = IOLockAlloc();
    if (!lock) { error(ENOMEM); return; }
    mach_timebase_info_data_t timebase;
    clock_timebase_info(&timebase);
    ticksPerSecond = 1000000000ULL * timebase.denom / timebase.numer;
    majorNumber = cdevsw_add(-1, &deviceSwitch);
    if (majorNumber >= 0)
        deviceNode = devfs_make_node(makedev(majorNumber, 0), DEVFS_CHAR, 0, 0, 0666, "marble-haptics");
    if (!deviceNode) { error(ENXIO); return; }
    IOLockLock(lock);
    online = true;
    marble_haptics_runtime_stats[0] = 1;
    IOLog("MarbleHaptics: Actuator endpoint ready, PCM16 48000 Hz, envelope 2 ms\n");
    unsigned activeGeneration = generation, applied = 0, appliedPeriod = 0;
    uint64_t expires = 0, powerDeadline = 0, onset = 0;
    // MiCode marble-s-oss BOOST_VREG_OFF_DELAY_SECONDS. Stop PLAY at
    // the requested edge, but keep the supply ready between short taps.
    auto quiet = [&]() {
        powerDeadline = mach_absolute_time() + 2 * ticksPerSecond;
        return native_marble_haptics_quiet();
    };
    while (!stopping) {
        const uint64_t now = mach_absolute_time();
        if (activeGeneration != generation) {
            activeGeneration = generation;
            if (applied) {
                IOLockUnlock(lock);
                int result = quiet();
                IOLockLock(lock);
                if (result) error(result);
                ++marble_haptics_runtime_stats[8];
            }
            applied = 0;
            appliedPeriod = 0;
            marble_haptics_runtime_stats[13] = 0;
        }
        if (powerDeadline && now >= powerDeadline) {
            IOLockUnlock(lock);
            int result = native_marble_haptics_power_down();
            IOLockLock(lock);
            if (result) error(result);
            else ++marble_haptics_runtime_stats[20];
            powerDeadline = result ? mach_absolute_time() + ticksPerSecond : 0;
            continue;
        }
        if (count && queue[head].at <= now) {
            Segment segment = queue[head];
            head = (head + 1) % kSegments;
            --count;
            ++marble_haptics_runtime_stats[6];
            if (segment.end + ticksPerSecond / 10 < now) {
                ++marble_haptics_runtime_stats[16];
                continue;
            }
            expires = segment.end + ticksPerSecond / 125; // 8 ms underflow deadline
            const unsigned input = segment.amplitude;
            // HAP520, factory-calibrated period unless the packet carries a
            // measurable carrier. Give short UI transients three cycles to build
            // displacement, then return to the original envelope over two cycles.
            const unsigned resolvedPeriod = segment.periodUs ? segment.periodUs : native_marble_haptics_period_us();
            const uint64_t cycle = ticksPerSecond * resolvedPeriod / 1000000;
            if (input) {
                if (!applied) {
                    onset = segment.at;
                    for (unsigned i = 21; i <= 24; ++i) marble_haptics_runtime_stats[i] = 0;
                }
                const uint64_t age = segment.at > onset ? segment.at - onset : 0;
                segment.amplitude = marble_haptics_onset_amplitude(input, age, cycle);
            }
            if (applied != segment.amplitude || (segment.amplitude && resolvedPeriod != appliedPeriod)) {
                IOLockUnlock(lock);
                if (segment.amplitude) powerDeadline = 0;
                int result = segment.amplitude ? native_marble_haptics_drive(segment.amplitude, resolvedPeriod) :
                    quiet();
                IOLockLock(lock);
                if (result) {
                    error(result);
                    resetQueue();
                    IOLockUnlock(lock);
                    quiet();
                    IOLockLock(lock);
                    applied = 0;
                    appliedPeriod = 0;
                } else {
                    if (!applied && segment.amplitude) {
                        ++marble_haptics_runtime_stats[7];
                        ++marble_haptics_play_count;
                    }
                    if (applied && !segment.amplitude) ++marble_haptics_runtime_stats[8];
                    applied = segment.amplitude;
                    appliedPeriod = segment.amplitude ? resolvedPeriod : 0;
                }
                marble_haptics_runtime_stats[13] = applied != 0;
                marble_haptics_runtime_stats[19] = applied;
            }
            if (applied) {
                if (input > marble_haptics_runtime_stats[21]) marble_haptics_runtime_stats[21] = input;
                if (applied > marble_haptics_runtime_stats[22]) marble_haptics_runtime_stats[22] = applied;
                if (segment.end >= onset)
                    marble_haptics_runtime_stats[23] = uint32_t((segment.end-onset)*1000000/ticksPerSecond);
                if (segment.at >= onset + 5 * cycle) marble_haptics_runtime_stats[24] = applied;
            }
            continue;
        }
        if (applied && now >= expires) {
            IOLockUnlock(lock);
            int result = quiet();
            IOLockLock(lock);
            if (result) error(result);
            ++marble_haptics_runtime_stats[8];
            applied = 0;
            appliedPeriod = 0;
            marble_haptics_runtime_stats[13] = 0;
            continue;
        }
        uint64_t deadline = count ? queue[head].at : 0;
        if (applied && (!deadline || expires < deadline)) deadline = expires;
        if (powerDeadline && (!deadline || powerDeadline < deadline)) deadline = powerDeadline;
        if (deadline) IOLockSleepDeadline(lock, &count, deadline, THREAD_UNINT);
        else IOLockSleep(lock, &count, THREAD_UNINT);
    }
    online = false;
    resetQueue();
    IOLockUnlock(lock);
    native_marble_haptics_quiet();
    native_marble_haptics_power_down();
    marble_haptics_runtime_stats[0] = 0;
    marble_haptics_runtime_stats[13] = 0;
}

extern "C" void native_marble_haptics_runtime_stop(void) {
    if (!lock) return;
    IOLockLock(lock);
    stopping = true;
    IOLockWakeup(lock, &count, false);
    IOLockUnlock(lock);
}
