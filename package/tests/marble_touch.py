"""Host regression: compile the driver's IC checks and startup without IOKit."""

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
using thread_t = int;
using kern_return_t = int;
unsigned touchStage, launches, releases, allocations, marble_input_profile_enabled;
uint64_t marble_input_timebase[2];
int touchResult, inputProfileLock;
int IOLockAlloc() { return ++allocations; }
void PE_parse_boot_argn(const char *, unsigned *v, size_t) { *v = 1; }
void absolutetime_to_nanoseconds(uint64_t n, uint64_t *out) { *out = n; }
void worker() {}
int kernel_thread_start(void (*)(), void *, int *t) { *t = 1; return ++launches <= 3 ? 5 : 0; }
void thread_deallocate(int) { ++releases; }
''' + section('uint16_t little16(', '// RPMh') + '''
int parse(const uint8_t *info, size_t bytes) {
''' + section('if (!checksum(info, bytes))', 'touchStage = 3;') + '''
    return 0;
}
''' + section('extern "C" void native_marble_input_profile_init(void) {', '\n}') + '\n}\n' + section(
    'extern "C" void native_marble_touch_start(void) {', 'extern "C" void native_marble_touch_report') + r'''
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
    return failures;
}
'''
with tempfile.TemporaryDirectory() as tmp:
    binary = Path(tmp) / 'touch'
    subprocess.run(['clang++', '-std=c++17', '-x', 'c++', '-', '-o', binary],
                   input=program, text=True, check=True)
    subprocess.run([binary], check=True)
