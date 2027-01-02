// SPDX-License-Identifier: BSD-2-Clause-Patent
// Host harness for package/MarbleHapticsRuntime.cpp with stubbed kernel APIs.
#include <pthread.h>
#include <time.h>
#include <unistd.h>
#include <errno.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <assert.h>
#include <math.h>
#include <mach/mach_time.h>
#include <sys/uio.h>

struct IOLock {
    pthread_mutex_t mutex;
    pthread_cond_t cond;
};
static double ticksPerSecondHost = 1e9;

extern "C" {
void *IOMalloc(size_t size) { return malloc(size); }
void IOFree(void *address, size_t) { free(address); }
void IOLog(const char *, ...) {}
IOLock *IOLockAlloc(void) {
    auto *lock = static_cast<IOLock *>(calloc(1, sizeof(IOLock)));
    if (!lock) return nullptr;
    pthread_mutex_init(&lock->mutex, nullptr);
    pthread_cond_init(&lock->cond, nullptr);
    return lock;
}
void IOLockLock(IOLock *lock) { pthread_mutex_lock(&lock->mutex); }
void IOLockUnlock(IOLock *lock) { pthread_mutex_unlock(&lock->mutex); }
void IOLockWakeup(IOLock *lock, void *, bool) { pthread_cond_broadcast(&lock->cond); }
void IOLockSleep(IOLock *lock, void *, int) { pthread_cond_wait(&lock->cond, &lock->mutex); }
void IOLockSleepDeadline(IOLock *lock, void *, uint64_t deadline, int) {
    const uint64_t now = mach_absolute_time();
    const uint64_t delta = deadline > now ? deadline - now : 0;
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    const double seconds = double(delta) / ticksPerSecondHost;
    const double total = double(ts.tv_sec) + double(ts.tv_nsec) / 1e9 + seconds;
    ts.tv_sec = time_t(total);
    ts.tv_nsec = long((total - double(ts.tv_sec)) * 1e9);
    if (ts.tv_nsec < 0) ts.tv_nsec = 0;
    pthread_cond_timedwait(&lock->cond, &lock->mutex, &ts);
}
void clock_timebase_info(void *info) { mach_timebase_info(static_cast<mach_timebase_info_data_t *>(info)); }
void thread_set_thread_name(thread_t, const char *) {}
int uiomove(char *buffer, int bytes, struct uio *uio) {
    if (bytes > uio->resid) return EFAULT;
    memcpy(buffer, uio->data + uio->offset, size_t(bytes));
    uio->offset += bytes;
    uio->resid -= bytes;
    return 0;
}
int cdevsw_add(int, struct cdevsw *) { return 0; }
static int devfsNode;
void *devfs_make_node(dev_t, int, uid_t, gid_t, int, const char *) { return &devfsNode; }
int eno_rdwrt(dev_t, struct uio *, int) { return EIO; }
int eno_ioctl(dev_t, unsigned long, void *, int, struct proc *) { return EIO; }
int eno_stop(struct tty *, int) { return 0; }
int eno_reset(int) { return 0; }
int eno_select(dev_t, int, void *, struct proc *) { return 0; }
int eno_mmap(dev_t, int, void *, int, struct proc *) { return EIO; }
int eno_strat(struct buf *) { return EIO; }
int eno_getc(dev_t) { return 0; }
int eno_putc(dev_t, int) { return 0; }
}

extern "C" { volatile uint32_t marble_haptics_play_count; }
static unsigned driveCalls, lastAmplitude, lastPeriodUs;
static unsigned drivePeriods[16], driveAmplitudes[16];
extern "C" unsigned native_marble_haptics_period_us(void) { return 5882; }
extern "C" int native_marble_haptics_drive(unsigned amplitude, unsigned periodUs) {
    lastAmplitude = amplitude;
    lastPeriodUs = periodUs;
    if (driveCalls < 16) {
        driveAmplitudes[driveCalls] = amplitude;
        drivePeriods[driveCalls] = periodUs;
    }
    ++driveCalls;
    return 0;
}
extern "C" int native_marble_haptics_quiet(void) { return 0; }
extern "C" int native_marble_haptics_power_down(void) { return 0; }

#include "../../package/MarbleHapticsRuntime.cpp"
#include "../../package/MarbleHapticsMath.h"

static uint64_t hostTicksPerSecond;

static int sendPacket(unsigned flags, uint64_t hostTime, const int16_t *samples, unsigned frames) {
    unsigned char buffer[sizeof(MarbleHapticsPacket) + MARBLE_HAPTICS_MAX_FRAMES * 2];
    auto *packet = reinterpret_cast<MarbleHapticsPacket *>(buffer);
    memset(packet, 0, sizeof(*packet));
    packet->magic = MARBLE_HAPTICS_MAGIC;
    packet->version = MARBLE_HAPTICS_VERSION;
    packet->flags = flags;
    packet->frames = frames;
    packet->host_time = hostTime;
    packet->rate = MARBLE_HAPTICS_RATE;
    if (frames) memcpy(packet + 1, samples, frames * 2);
    struct uio uio = { reinterpret_cast<const char *>(buffer), 0,
        int(sizeof(*packet) + frames * 2) };
    return deviceWrite(0, &uio, 0);
}

static void fillTone(int16_t *samples, unsigned frames, double frequency) {
    for (unsigned i = 0; i < frames; ++i) {
        const double t = double(i) / MARBLE_HAPTICS_RATE;
        samples[i] = int16_t(16000.0 * sin(t * frequency * 6.283185307179586));
    }
}

static void fillSquareTone(int16_t *samples, unsigned frames, double frequency, int16_t peak) {
    for (unsigned i = 0; i < frames; ++i) {
        const double t = double(i) / MARBLE_HAPTICS_RATE;
        samples[i] = sin(t * frequency * 6.283185307179586) >= 0 ? peak : int16_t(-peak);
    }
}

static void waitFor(bool (*ready)(void)) {
    for (unsigned i = 0; i < 2000 && !ready(); ++i) usleep(1000);
    assert(ready());
}

static void *runtimeThread(void *) {
    native_marble_haptics_runtime();
    return nullptr;
}

int main(void) {
    // Pure math checks: resonance window and programmed period rounding.
    assert(marble_haptics_resonance_period_us(100, 1) > 0);
    const unsigned inWindow = marble_haptics_resonance_period_us(120, 2); // ~5860 us
    assert(marble_haptics_resonance_in_window(inWindow));
    assert(!marble_haptics_resonance_in_window(4000)); // 250 Hz
    assert(!marble_haptics_resonance_in_window(8000)); // 125 Hz
    assert(marble_haptics_programmed_period(5882) == 1204);
    assert(marble_haptics_programmed_period(6000) == 1228);
    // Onset boost stays within the 8-bit amplitude bound for every input/age.
    for (unsigned input = 0; input <= 255; ++input)
        for (unsigned age = 0; age <= 5; ++age)
            assert(marble_haptics_onset_amplitude(input, age * 1000, 1000) <= 255);
    // 170 Hz and 250 Hz packets estimate distinguishable periods.
    int16_t tone[512];
    fillTone(tone, 512, 170);
    const unsigned period170 = marble_haptics_estimate_period_us(tone, 512, 48000);
    fillTone(tone, 512, 250);
    const unsigned period250 = marble_haptics_estimate_period_us(tone, 512, 48000);
    assert(period170 > 5000 && period170 < 7000);
    assert(period250 > 3500 && period250 < 4500);
    assert(period170 != period250);

    mach_timebase_info_data_t timebase;
    mach_timebase_info(&timebase);
    ticksPerSecondHost = 1e9 * timebase.denom / timebase.numer;
    hostTicksPerSecond = uint64_t(ticksPerSecondHost);

    pthread_t thread;
    assert(pthread_create(&thread, nullptr, runtimeThread, nullptr) == 0);
    waitFor([] { return marble_haptics_runtime_stats[0] == 1; });
    assert(deviceOpen(0, 0, 0, nullptr) == 0);
    assert(marble_haptics_runtime_stats[14] == 1);

    // Generation resets on START and STOP; both always counted.
    unsigned generation = marble_haptics_runtime_stats[17];
    assert(sendPacket(MARBLE_HAPTICS_START, 0, nullptr, 0) == 0);
    assert(marble_haptics_runtime_stats[17] == generation + 1);
    assert(marble_haptics_runtime_stats[18] == 1);
    assert(sendPacket(MARBLE_HAPTICS_STOP, 0, nullptr, 0) == 0);
    assert(marble_haptics_runtime_stats[17] == generation + 2);
    assert(marble_haptics_runtime_stats[15] == 1);

    // ERANGE: future window, past loud packet, and discarded past silence.
    int16_t loud[96];
    for (unsigned i = 0; i < 96; ++i) loud[i] = 8000;
    int16_t silence[96] = {};
    const uint64_t now = mach_absolute_time();
    const unsigned rejected = marble_haptics_runtime_stats[9];
    assert(sendPacket(0, now + 2 * hostTicksPerSecond, loud, 96) == ERANGE);
    assert(marble_haptics_runtime_stats[10] == ERANGE);
    assert(sendPacket(0, now - hostTicksPerSecond / 5, loud, 96) == ERANGE);
    assert(marble_haptics_runtime_stats[9] == rejected + 2);
    const unsigned discarded = marble_haptics_runtime_stats[27];
    assert(sendPacket(0, now - hostTicksPerSecond / 5, silence, 96) == 0);
    assert(marble_haptics_runtime_stats[27] == discarded + 1);

    // Queue full: 86 packets of 512 frames need 516 segments > 512.
    int16_t longLoud[512];
    fillTone(longLoud, 512, 170);
    const uint64_t future = mach_absolute_time() + hostTicksPerSecond / 2;
    int fullResult = 0;
    for (unsigned i = 0; i < 100; ++i) {
        fullResult = sendPacket(0, future, longLoud, 512);
        if (fullResult == EWOULDBLOCK) break;
        assert(fullResult == 0);
    }
    assert(fullResult == EWOULDBLOCK);
    assert(marble_haptics_runtime_stats[10] == EWOULDBLOCK);
    assert(sendPacket(MARBLE_HAPTICS_STOP, 0, nullptr, 0) == 0);

    // Worker drives the onset-boosted amplitude and the PCM-derived period.
    waitFor([] { return marble_haptics_runtime_stats[13] == 0; });
    driveCalls = 0;
    fillTone(longLoud, 512, 170);
    assert(sendPacket(0, mach_absolute_time() + hostTicksPerSecond / 100, longLoud, 512) == 0);
    waitFor([] { return driveCalls > 0; });
    assert(lastAmplitude > 0 && lastAmplitude <= 255);
    assert(lastPeriodUs == period170);
    const unsigned firstPeriod = lastPeriodUs;
    assert(sendPacket(MARBLE_HAPTICS_STOP, 0, nullptr, 0) == 0);
    waitFor([] { return marble_haptics_runtime_stats[13] == 0; });
    driveCalls = 0;
    fillTone(longLoud, 512, 250);
    assert(sendPacket(0, mach_absolute_time() + hostTicksPerSecond / 100, longLoud, 512) == 0);
    waitFor([] { return driveCalls > 0; });
    assert(lastAmplitude > 0 && lastAmplitude <= 255);
    assert(lastPeriodUs == period250 && lastPeriodUs != firstPeriod);

    // Carrier-period change at constant amplitude with no intervening STOP.
    assert(sendPacket(MARBLE_HAPTICS_STOP, 0, nullptr, 0) == 0);
    waitFor([] { return marble_haptics_runtime_stats[13] == 0; });
    driveCalls = 0;
    int16_t steady[512];
    fillSquareTone(steady, 512, 170, 12000);
    const uint64_t start = mach_absolute_time() + hostTicksPerSecond / 50;
    assert(sendPacket(0, start, steady, 512) == 0);
    assert(sendPacket(0, start + hostTicksPerSecond / 100, steady, 512) == 0);
    assert(sendPacket(0, start + hostTicksPerSecond / 50, steady, 512) == 0);
    fillSquareTone(steady, 512, 250, 12000);
    assert(sendPacket(0, start + 3 * hostTicksPerSecond / 100, steady, 512) == 0);
    for (unsigned i = 0; i < 2000 && !(driveCalls >= 2 && lastPeriodUs == period250); ++i) usleep(1000);
    assert(driveCalls >= 2 && lastPeriodUs == period250);
    bool sawConstantAmplitudeTransition = false;
    for (unsigned i = 0; i + 1 < driveCalls && i + 1 < 16; ++i) {
        if (drivePeriods[i] == period170 && drivePeriods[i + 1] == period250 &&
            driveAmplitudes[i] == driveAmplitudes[i + 1] && driveAmplitudes[i] > 0)
            sawConstantAmplitudeTransition = true;
    }
    assert(sawConstantAmplitudeTransition);

    assert(deviceClose(0, 0, 0, nullptr) == 0);
    native_marble_haptics_runtime_stop();
    pthread_join(thread, nullptr);
    assert(marble_haptics_runtime_stats[0] == 0);
    puts("PASS: runtime ERANGE windows, queue-full EWOULDBLOCK, START/STOP generation resets, onset boost bound and PCM-derived carrier periods");
    return 0;
}
