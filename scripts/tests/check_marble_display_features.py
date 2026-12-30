#!/usr/bin/env python3
"""Check Marble display feature sources and event-driven ambient-light policy."""
import subprocess
import tempfile
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
harness = r"""
#include <cassert>
#include <cstdint>
#include "MarbleDisplayFeatures.h"
#include "MarbleButtonReports.h"
#include "MarbleTouchReport.h"

// Synthetic coordinates, not captured frames. Android advertises inclusive
// maxima 10800 and 24000; the current mapping saturates one unit earlier.
static void checkTouch(unsigned x, unsigned y, unsigned hidX, unsigned hidY) {
    uint8_t point[8] = {0x20, 0, uint8_t(x), uint8_t(x >> 8), uint8_t(y), uint8_t(y >> 8)};
    uint8_t out[4] = {};
    marble_touch_coordinates(point, out);
    assert(out[0] + 256u * out[1] == hidX);
    assert(out[2] + 256u * out[3] == hidY);
}

int main() {
    checkTouch(0, 0, 0, 0);
    checkTouch(1, 1, 3, 1);
    checkTouch(5400, 12000, 16385, 16384);
    checkTouch(10798, 23998, 32763, 32765);
    checkTouch(10799, 23999, 32767, 32767);
    checkTouch(10800, 0, 32767, 0);
    checkTouch(0, 24000, 0, 32767);
    checkTouch(10801, 24001, 32767, 32767);
    checkTouch(65535, 65535, 32767, 32767);
    MarbleDisplayFeatureState marble = marble_display_feature_state(1, 1, 0, 1, 0, 0);
    assert(marble.features == 0);
    assert(marble.sources == (MARBLE_DISPLAY_SOURCE_TOUCH |
                              MARBLE_DISPLAY_SOURCE_BACKLIGHT |
                              MARBLE_DISPLAY_SOURCE_COMPOSITOR));

    MarbleDisplayFeatureState all = marble_display_feature_state(1, 1, 1, 1, 1, UINT32_MAX);
    assert((all.features & (MARBLE_DISPLAY_FEATURE_TAP_WAKE |
                           MARBLE_DISPLAY_FEATURE_AUTO_BRIGHTNESS |
                           MARBLE_DISPLAY_FEATURE_ACCESSIBILITY_FILTER |
                           MARBLE_DISPLAY_FEATURE_NIGHT_SHIFT |
                           MARBLE_DISPLAY_FEATURE_TRUE_TONE)) ==
           (MARBLE_DISPLAY_FEATURE_TAP_WAKE |
            MARBLE_DISPLAY_FEATURE_AUTO_BRIGHTNESS |
            MARBLE_DISPLAY_FEATURE_ACCESSIBILITY_FILTER |
            MARBLE_DISPLAY_FEATURE_NIGHT_SHIFT |
            MARBLE_DISPLAY_FEATURE_TRUE_TONE));

    MarbleButtonReports keys;
    MarbleButtonReport down{nullptr, 100, 2}, up{nullptr, 180, 0};
    MarbleButtonReport volume{nullptr, 200, 4}, combo{nullptr, 210, 6}, held{nullptr, 640, 2};
    assert(keys.append(&down) && keys.head == &down && down.powerDownSince(keys.delivered));
    assert(keys.append(&up) && keys.completed() == &down && keys.head == &up);
    assert(!up.powerDownSince(keys.delivered) && keys.completed() == &up);
    assert(keys.append(&volume) && !volume.powerDownSince(keys.delivered));
    assert(keys.completed() == &volume && keys.append(&combo) && combo.powerDownSince(keys.delivered));
    assert(keys.completed() == &combo && keys.append(&held) && !held.powerDownSince(keys.delivered));
    assert(keys.completed() == &held && keys.count == 0);

    MarbleBlankTap tap = {};
    assert(marble_blank_tap_update(&tap, 0, 0, 1, 990, 1100, 100, 350, 0) == MARBLE_BLANK_TAP_FORWARD);
    assert(marble_blank_tap_update(&tap, 1, 1, 1, 990, 1100, 100, 350, 0) == MARBLE_BLANK_TAP_FORWARD);
    assert(marble_blank_tap_update(&tap, 1, 0, 1, 990, 1100, 100, 350, 0) == MARBLE_BLANK_TAP_CONSUME);
    assert(marble_blank_tap_update(&tap, 1, 0, 0, 0, 0, 175, 350, 0) == MARBLE_BLANK_TAP_WAKE);
    assert(marble_blank_tap_update(&tap, 1, 0, 1, 990, 1100, 100, 350, 0) == MARBLE_BLANK_TAP_CONSUME);
    assert(marble_blank_tap_update(&tap, 1, 0, 1, 1231, 1100, 110, 350, 0) == MARBLE_BLANK_TAP_CONSUME);
    assert(marble_blank_tap_update(&tap, 1, 0, 0, 0, 0, 175, 350, 0) == MARBLE_BLANK_TAP_CONSUME);
    assert(marble_blank_tap_update(&tap, 1, 0, 1, 990, 1100, 100, 350, 0) == MARBLE_BLANK_TAP_CONSUME);
    assert(marble_blank_tap_update(&tap, 1, 0, 0, 0, 0, 451, 350, 0) == MARBLE_BLANK_TAP_CONSUME);
    assert(marble_blank_tap_update(&tap, 1, 0, 2, 990, 1100, 100, 350, 0) == MARBLE_BLANK_TAP_CONSUME);
    assert(marble_blank_tap_update(&tap, 1, 0, 0, 0, 0, 175, 350, 0) == MARBLE_BLANK_TAP_CONSUME);
    assert(marble_blank_tap_update(&tap, 1, 0, 1, 990, 1100, 100, 350, 0) == MARBLE_BLANK_TAP_CONSUME);
    assert(marble_blank_tap_update(&tap, 1, 0, 0, 0, 0, 175, 350, 1) == MARBLE_BLANK_TAP_CONSUME);

    MarbleAmbientLightSample sample = {80, 1000, 1};
    assert(marble_display_sample_state(sample, 1100, 200) == MARBLE_DISPLAY_SENSOR_VALID);
    assert(marble_display_sample_state(sample, 1201, 200) == MARBLE_DISPLAY_SENSOR_STALE);
    sample.valid = 0;
    assert(marble_display_sample_state(sample, 1100, 200) == MARBLE_DISPLAY_SENSOR_UNAVAILABLE);

    const uint32_t dark = marble_display_auto_brightness_level(0, 4, 4095);
    const uint32_t room = marble_display_auto_brightness_level(300, 4, 4095);
    const uint32_t sun = marble_display_auto_brightness_level(10000, 4, 4095);
    assert(dark == 4 && room > dark && sun == 4095);
    assert(marble_display_auto_brightness_level(100000, 4, 4095) == 4095);
    assert(marble_display_auto_brightness_level(300, 90, 40) == 90);
    return 0;
}
"""
with tempfile.TemporaryDirectory(prefix='marble-display-features-') as directory:
    directory = Path(directory)
    source = directory / 'test.cpp'
    binary = directory / 'test'
    source.write_text(harness)
    subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    '-I', str(repo / 'package'), str(source), '-o', str(binary)], check=True)
    subprocess.run([str(binary)], check=True)
print('PASS: Goodix HID coordinates, display capability gating, power-key dispatch and ambient-light policy')
