#!/usr/bin/env python3
"""Host checks for the power-slice telemetry/state fixes (no kernel compile)."""
import subprocess
import tempfile
from pathlib import Path

repo = Path(__file__).resolve().parents[2]
package = repo / 'package'

# 1. capture_resident.py exports battery/charger/sleep/thermal counters.
capture = (repo / 'scripts/capture_resident.py').read_text()
for name, count in (('_marble_cpu_thermal_diag', 24), ('_marble_cpu_thermal_safety_diag', 8),
                    ('_marble_thermal_now', 5), ('_marble_system_sleep', 32),
                    ('_marble_system_sleep_wait', 8), ('_marble_wifi_retained_batch', 3),
                    ('_marble_wake_deadline', 1)):
    assert name in capture, name
    assert f"'{name}', {count}" in capture, (name, count)
for name in ('_native_battery_stats', '_native_charger_stats'):
    assert name in capture, name

# 2. Kernel array declarations match the capture widths.
cpu = (package / 'MarbleCpu.cpp').read_text()
assert 'volatile uint32_t marble_cpu_thermal_diag[24];' in cpu
assert 'volatile uint32_t marble_cpu_thermal_safety_diag[8];' in cpu
assert 'volatile int32_t marble_thermal_now[5]' in cpu
sleep = (package / 'MarbleCpuSleep.c').read_text()
assert 'volatile uint64_t marble_system_sleep[32];' in sleep
assert 'volatile uint64_t marble_system_sleep_wait[8];' in sleep
assert 'volatile uint64_t marble_wifi_retained_batch[3];' in sleep

# 3. Per-zone validity exported and hot/boot logs carry the fields.
assert 'marble_cpu_thermal_diag[16] = thermSt.zone_valid_mask;' in cpu
assert 'marble_cpu_thermal_diag[17] = thermSt.zone_fault_mask;' in cpu
assert 'MarbleCPU: hot ' in cpu and 'zones=%02x/%02x' in cpu
assert 'MarbleCPU: thermal d0=' in cpu

# 4. GPU thermal fallback uses the shared battery helper (parity with CPU).
gmu = (package / 'MarbleGmu.cpp').read_text()
assert 'const int32_t batC100=native_battery_stats[4];' not in gmu
assert 'marble_effective_bat_c100(native_battery_stats[4],native_battery_stats[5])' in gmu
assert gmu.count('marble_effective_bat_c100(native_battery_stats[4],native_battery_stats[5])') == 2

# 5. ADSP channel loss clears stale battery/charging state (source + host model).
battery = (package / 'MarbleBattery.cpp').read_text()
lost = battery.index('if (events & ChannelLost)')
block = battery[lost:battery.index('if (up && !self->wasUp)', lost)]
for call in ('self->setExternalConnected(false);', 'self->setIsCharging(false);',
             'self->setBatteryInstalled(false);', 'self->setCurrentCapacity(0);',
             'self->setVoltage(0);', 'self->setAmperage(0);',
             'marble_battery_clear_lost(native_battery_stats);'):
    assert call in block, call
assert 'native_marble_battery_mark_wake' in battery
assert 'native_marble_battery_mark_wake' in sleep
assert 'native_marble_battery_wake' not in sleep

start = battery.index('extern "C" void marble_battery_clear_lost(volatile int32_t stats[16])')
end = battery.index('\n}', start) + 2
clear_fn = battery[start:end]
source = r'''#include <assert.h>
#include <stdint.h>
''' + clear_fn + r'''
int main(void) {
    int32_t stats[16] = {4, 73, 4010, 448, 5000, 0x1f, 10, 20, 0, 30, 1, 4140, 5000, 419, 0, 0};
    marble_battery_clear_lost(stats);
    assert(stats[1] == 0 && stats[2] == 0 && stats[3] == 0);
    assert(stats[5] == 0 && stats[10] == -1);
    assert(stats[0] == 4); // stage is owned by the channel state machine
    return 0;
}
'''
with tempfile.TemporaryDirectory(prefix='marble-battery-lost-') as tmp:
    path = Path(tmp)
    (path / 'test.cpp').write_text(source)
    subprocess.run(['clang++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    str(path / 'test.cpp'), '-o', str(path / 'test')], check=True)
    subprocess.run([str(path / 'test')], check=True)

# 6. Hot log fields and lock-free battery wake mark are wired in the retained-sleep loop.
assert 'retained_kernel_deadline' in sleep and 'marble_wake_deadline' in sleep
assert 'native_marble_battery_mark_wake' in sleep
print('PASS: capture exports, thermal/zone logs, GPU fallback parity, GLINK-loss clearing')
