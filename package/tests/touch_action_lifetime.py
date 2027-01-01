"""Host regression: touch publications must own their payload before the async work-loop action.

Extracts NativeMarbleTouchInput::publish() from package/NativeHomeInput.cpp and
runs it against a stub IOWorkLoop::runAction that defers send() until after the
caller overwrites its stack/frame buffer.
"""

import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(__file__).parents[1]
source = Path(sys.argv[1] if len(sys.argv) > 1 else root / 'NativeHomeInput.cpp').read_text()
first = source.index('    void publish(unsigned count')
publish = source[first:source.index('    void tap(unsigned x', first)]

program = r'''
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <stdio.h>
#include <stdlib.h>
#include "MarbleTouchReport.h"
using IOReturn = int;
struct OSObject {};
struct IORegistryEntry : OSObject {
    void setProperty(const char *, OSObject *) {}
    void setProperty(const char *, uint64_t, unsigned) {}
    IORegistryEntry *getParentEntry(const char *) { return nullptr; }
};
static const char *gIOServicePlane = "IOService";
struct OSBoolean : OSObject {};
static OSBoolean kOSBooleanTrueObj;
static OSObject *kOSBooleanTrue = &kOSBooleanTrueObj;
static IORegistryEntry *findEventDriver(IORegistryEntry *, unsigned) { return nullptr; }
namespace edge { static void install(IORegistryEntry *) {} }
static void native_hid_input_observed(unsigned, int) {}
static volatile uint64_t native_touch_action_drops;
static void *IOMalloc(size_t n) { return malloc(n); }
static void IOFree(void *p, size_t) { free(p); }
struct IOLock { int locked = 0; };
static void IOLockLock(IOLock *l) { ++l->locked; }
static void IOLockUnlock(IOLock *l) { --l->locked; }

struct Recorded { unsigned count = 0; uint8_t points[80] = {}; bool cancel = false, called = false; } recorded;
static void record(unsigned count, const uint8_t *points, bool cancel) {
    recorded.count = count; recorded.cancel = cancel; recorded.called = true;
    if (count && points) memcpy(recorded.points, points, count * 8);
}
// Baseline publish passes the caller pointer through runAction; fixed publish
// passes a heap MarbleTouchPayload. Both arrive here as send().
static int send(OSObject *, void *a0, void *a1, void *a2, void *) {
    if (a0 && !a1 && !a2) {
        auto *payload = static_cast<MarbleTouchPayload *>(a0);
        record(payload->count, payload->points, payload->cancel);
        IOFree(payload, sizeof(*payload));
    } else {
        record((unsigned)(uintptr_t)a0, static_cast<const uint8_t *>(a1), a2 != nullptr);
    }
    return 0;
}
struct StubLoop {
    IOReturn (*action)(OSObject *, void *, void *, void *, void *) = nullptr;
    OSObject *target = nullptr; void *a0 = nullptr, *a1 = nullptr, *a2 = nullptr;
    IOReturn runAction(IOReturn (*fn)(OSObject *, void *, void *, void *, void *), OSObject *t,
                       void *x0 = nullptr, void *x1 = nullptr, void *x2 = nullptr) {
        action = fn; target = t; a0 = x0; a1 = x1; a2 = x2; return 0;
    }
    void fire() { action(target, a0, a1, a2, nullptr); }
};
struct TouchInput : IORegistryEntry {
    StubLoop *inputLoop = nullptr;
    IOLock *matchLock = nullptr;
    bool eventDriverMatched = false;
''' + publish + r'''
};
int main() {
    StubLoop loop;
    TouchInput input;
    input.inputLoop = &loop;
    uint8_t frame[80];
    for (int i = 0; i < 80; ++i) frame[i] = uint8_t(0x10 + i);
    input.publish(2, frame, false);
    // The caller reuses its stack/frame storage before the work loop runs.
    memset(frame, 0xee, sizeof(frame));
    loop.fire();
    if (!recorded.called || recorded.count != 2 || recorded.cancel) { puts("bad metadata"); return 1; }
    for (int i = 0; i < 16; ++i)
        if (recorded.points[i] != uint8_t(0x10 + i)) { puts("payload corrupted (stack lifetime bug)"); return 1; }
    recorded = {};
    input.publish(0, nullptr, true);
    loop.fire();
    if (!recorded.called || recorded.count != 0 || !recorded.cancel) { puts("bad cancel"); return 1; }
    if (input.matchLock && input.matchLock->locked != 0) { puts("match lock leaked"); return 1; }
    puts("ok");
    return 0;
}
'''
with tempfile.TemporaryDirectory() as tmp:
    binary = Path(tmp) / 'touch_action'
    subprocess.run(['clang++', '-std=c++17', '-I', str(root), '-x', 'c++', '-', '-o', binary],
                   input=program, text=True, check=True)
    subprocess.run([binary], check=True)
