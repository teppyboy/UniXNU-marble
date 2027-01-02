#!/usr/bin/env python3
"""Compile-check 24B119 AppleUSBXDCI layout offsets against a 0x2650 instance stub."""
import subprocess
import tempfile
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
program = r'''
#include <cassert>
#include <cstdint>
struct AppleUSBXDCI { unsigned char bytes[0x2650]; };
#include "runtime/UsbXdciLayout.h"

int main() {
    static_assert(sizeof(AppleUSBXDCI) == 0x2650, "stub size");
    static_assert(kXdciMap == 0x448 && kXdciRegisters == 0x450);
    static_assert(kXdciPeriodic == 0x58c && kXdciParameters == 0x2628);
    static_assert(__builtin_offsetof(MarbleAppleUSBXDCILayoutView, parameters) == 0x2628);
    assert(sizeof(MarbleAppleUSBXDCILayoutView) == 0x2650);
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix='marble-usb-layout-') as tmp:
    path = Path(tmp)
    (path / 'test.cpp').write_text(program)
    subprocess.run(['xcrun', 'clang++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    '-I', str(repo / 'package'), str(path / 'test.cpp'),
                    '-o', str(path / 'test')], check=True)
    subprocess.run([str(path / 'test')], check=True)
print('PASS: AppleUSBXDCI layout offsets and constants compile-time checked')
