"""Host regression: pin the per-key button mask mapping and debounce intervals."""

import subprocess
import tempfile
from pathlib import Path

root = Path(__file__).parents[1]
source = (root / 'MarbleButtons.cpp').read_text()
first = source.index('constexpr uint32_t kButtonBits[3]')
policy = source[first:source.index('void fail(', first)]

program = r'''
#include <stdint.h>
#include <stdio.h>
''' + policy + r'''
int main() {
    int failures = 0;
#define CHECK(x) if (!(x)) { puts(#x); ++failures; }
    // Power = PMIC 0x80 -> bit 1 (mask 2); VolDown = PMIC 0x40 -> bit 3 (mask 8);
    // VolUp = PM8350 GPIO6 active-low -> bit 2 (mask 4).
    CHECK(buttonMask(0x80, 1) == 2);
    CHECK(buttonMask(0x40, 1) == 8);
    CHECK(buttonMask(0, 0) == 4);
    CHECK(buttonMask(0, 1) == 0);
    CHECK(buttonMask(0xc0, 1) == 10);
    CHECK(kButtonBits[0] == 2 && kButtonBits[1] == 4 && kButtonBits[2] == 8);
    CHECK(buttonDebounceMS(0) == 2);   // Power
    CHECK(buttonDebounceMS(1) == 32);  // Volume Up: DT debounce-interval = 0x20
    CHECK(buttonDebounceMS(2) == 2);   // Volume Down
    CHECK(buttonDebounceMS(3) == 0);
    return failures;
}
'''
with tempfile.TemporaryDirectory() as tmp:
    binary = Path(tmp) / 'button_policy'
    subprocess.run(['clang++', '-std=c++17', '-x', 'c++', '-', '-o', binary],
                   input=program, text=True, check=True)
    subprocess.run([binary], check=True)
