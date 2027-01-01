"""Host regression: compile the driver's IC checks, worker retry and DMA release without IOKit."""

import subprocess
import tempfile
from pathlib import Path

source = Path(__file__).parents[1].joinpath('MarbleTouch.cpp').read_text()


def section(start, end):
    first = source.index(start)
    return source[first:source.index(end, first)]


program = r'''
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#define IOLog(...) ((void)0)
constexpr int GENI_ERR_PROTO = -1;
constexpr int GENI_ERR_IO = -2;
using thread_t = int;
using kern_return_t = int;
using wait_result_t = int;
unsigned touchStage, launches, releases, allocations, cancels, deletes, marble_input_profile_enabled, sleeps;
uint64_t marble_input_timebase[2];
volatile uint64_t marble_touch_retry_stats[8];
int touchResult, inputProfileLock, nextRunResult;
volatile uint32_t *touchPin;
bool touchInterruptDriven, touchStartedDuringDelete;
int IOLockAlloc() { return ++allocations; }
void PE_parse_boot_argn(const char *, unsigned *v, size_t) { *v = 1; }
void absolutetime_to_nanoseconds(uint64_t n, uint64_t *out) { *out = n; }
void native_touch_cancel() { ++cancels; }
void IOSleep(unsigned) { ++sleeps; }
''' + section('bool touchStarted = false;', 'bool touchPending(') + '''
struct Touch {
    int run() { return nextRunResult; }
    ~Touch() {
        touchStartedDuringDelete = __atomic_load_n(&touchStarted, __ATOMIC_ACQUIRE);
        ++deletes;
    }
};
''' + section('void worker(void *, wait_result_t) {', '\n}\n}') + '\n}\n' + '''
int kernel_thread_start(void (*)(void *, wait_result_t), void *, int *t) { *t = 1; return ++launches <= 3 ? 5 : 0; }
void thread_deallocate(int) { ++releases; }
''' + section('uint16_t little16(', '// RPMh') + '''
int parse(const uint8_t *info, size_t bytes) {
''' + section('if (!checksum(info, bytes))', '__atomic_store_n(&touchStage, 3, __ATOMIC_RELEASE);') + '''
    return 0;
}
''' + section('extern "C" void native_marble_input_profile_init(void) {', '\n}') + '\n}\n' + section(
    'extern "C" void native_marble_touch_start(void) {', 'extern "C" void native_marble_touch_report') + r'''
struct FakeDma {
    inline static int completeCalls = 0, releases = 0;
    void complete() { ++completeCalls; }
};
#define OSSafeReleaseNULL(p) do { if (p) { ++FakeDma::releases; delete (p); (p) = nullptr; } } while (0)
struct DmaHolder {
    FakeDma *dma = nullptr;
    bool dmaPrepared = false;
''' + section('    void releaseDma() {', '    ~Touch() {') + r'''
};
int main() {
    int failures = 0;
#define CHECK(x) if (!(x)) { puts(#x); ++failures; }
    uint8_t info[91] = {};
    info[0] = 90; info[2] = 149; info[81] = 1; info[85] = info[87] = 8;
    info[89] = 1;
    CHECK(checksum(info, 90) && parse(info, 90) == GENI_ERR_PROTO);
    info[0] = 91; info[90] = 1;
    CHECK(checksum(info, 91) && parse(info, 91) == 0);
    native_marble_touch_start();
    CHECK(launches == 2 && touchStage == 4 && touchResult == 5 && releases == 0);
    native_marble_touch_start();
    native_marble_touch_start();
    CHECK(launches == 4 && releases == 1 && allocations == 1);
    CHECK(touchStage == 1 && touchResult == 0);
    // Simulate worker exiting after touch->run() fails: bounded retry, then active suppression.
    uint32_t pinRegs[4] = {0, 0, 1, 1};
    touchPin = pinRegs;
    touchInterruptDriven = true;
    nextRunResult = GENI_ERR_IO;
    worker(nullptr, 0);
    CHECK(cancels == 6 && deletes == 6 && touchStartedDuringDelete);
    CHECK(sleeps == 5);
    CHECK(marble_touch_retry_stats[6] == 5 && marble_touch_retry_stats[7] == 6);
    CHECK(!touchPin && !touchInterruptDriven && pinRegs[2] == 0 && pinRegs[3] == 0);
    CHECK(touchStage == 4 && touchResult == GENI_ERR_IO && !touchStarted);
    native_marble_touch_start();
    CHECK(launches == 5 && releases == 2 && allocations == 1);
    CHECK(touchStage == 1 && touchResult == 0 && touchStarted);
    native_marble_touch_start();
    CHECK(launches == 5 && releases == 2);
    // DMA ownership: prepared DMA completes and releases; unprepared DMA releases only.
    DmaHolder holder;
    holder.dma = new FakeDma; holder.dmaPrepared = true;
    holder.releaseDma();
    CHECK(holder.dma == nullptr && holder.dmaPrepared == false);
    holder.dma = new FakeDma; holder.dmaPrepared = false;
    holder.releaseDma();
    CHECK(holder.dma == nullptr && FakeDma::completeCalls == 1 && FakeDma::releases == 2);
    holder.releaseDma();
    return failures;
}
'''
with tempfile.TemporaryDirectory() as tmp:
    binary = Path(tmp) / 'touch'
    subprocess.run(['clang++', '-std=c++17', '-x', 'c++', '-', '-o', binary],
                   input=program, text=True, check=True)
    subprocess.run([binary], check=True)
