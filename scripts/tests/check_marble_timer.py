#!/usr/bin/env python3
"""Host-test the patched XNU microtime function, not the kernel or hardware."""
import argparse
import subprocess
import tempfile
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('xnu', type=Path)
root = parser.parse_args().xnu / 'osfmk'
source = (root / 'arm/rtclock.c').read_text()
start = source.index('void\nabsolutetime_to_microtime(')
function = source[start:source.index('\n}', start) + 2]
units = next(line for line in (root / 'mach/clock_types.h').read_text().splitlines()
             if line.split()[:2] == ['#define', 'USEC_PER_SEC'])
# LP64 types from kern/clock.h and divisor fields from arm/rtclock.h.
harness = '''
#include <stdint.h>
#include <stdio.h>
typedef unsigned long clock_sec_t;
typedef unsigned int clock_usec_t;
uint32_t rtclock_sec_divisor, rtclock_usec_divisor;
''' + units + '\n' + function + r'''
int main(void) {
    const uint32_t rates[] = {19200000, 24000000};
    for (unsigned i = 0; i < 2; ++i) {
        uint64_t hz = rates[i];
        rtclock_sec_divisor = hz;
        rtclock_usec_divisor = hz / USEC_PER_SEC;
        const uint64_t ticks[] = {0, 1, 19, 20, 23, 24, 19000000, hz-1, hz, hz+1,
                                  2*hz-1, 2*hz, UINT64_MAX};
        for (unsigned j = 0; j < sizeof ticks / sizeof ticks[0]; ++j) {
            clock_sec_t sec;
            clock_usec_t us;
            absolutetime_to_microtime(ticks[j], &sec, &us);
            printf("%llu %llu %lu %u\n", (unsigned long long)hz,
                   (unsigned long long)ticks[j], sec, us);
        }
    }
}
'''
with tempfile.TemporaryDirectory() as work:
    exe = Path(work) / 'timer'
    subprocess.run(['cc', '-std=c11', '-Wall', '-Werror', '-x', 'c', '-', '-o', exe],
                   input=harness, text=True, check=True)
    rows = subprocess.check_output([exe], text=True).splitlines()
    if len(rows) != 26:
        raise SystemExit(f'Expected 26 results, got {len(rows)}')
    for row in rows:
        hz, ticks, sec, us = map(int, row.split())
        expected = divmod(ticks * 1_000_000 // hz, 1_000_000)
        if (sec, us) != expected:
            raise SystemExit(f'{hz} Hz, {ticks} ticks: got {(sec, us)}, expected {expected}')
print('PASS: 26 microtime cases at 19.2 and 24 MHz')
