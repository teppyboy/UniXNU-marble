#!/usr/bin/env python3
"""Host simulation of the patched bsd_autoconf, not a kernel build."""
import argparse
import subprocess
import tempfile
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('xnu', type=Path)
source = (parser.parse_args().xnu / 'bsd/kern/bsd_init.c').read_text()
start = source.index('\nkern_return_t\nbsd_autoconf(void)\n{')
function = source[start:source.index('\n}', start) + 2]
if 'native_legacy_display_late_probe' in function:
    raise SystemExit('legacy display probe still present')

harness = r'''
#include <assert.h>
#include <mach/kern_return.h>
#define kprintf(...) ((void)0)
static void kminit(void) {}
static struct pseudo_init { void (*ps_func)(int); int ps_count; } pseudo_inits[1];
static int stage;
static kern_return_t status;
static kern_return_t IOKitBSDInit(void) { assert(stage == 0); stage++; return status; }
''' + function + r'''
void native_marble_root_start(void) { assert(stage == 1); stage++; }
void native_marble_display_start(void) { assert(stage == 2); stage++; }
int main(void) {
    status = KERN_INVALID_ARGUMENT;
    assert(bsd_autoconf() == status && stage == 1);
    stage = 0;
    status = KERN_SUCCESS;
    assert(bsd_autoconf() == status && stage == 3);
}
'''
with tempfile.TemporaryDirectory() as tmp:
    exe = Path(tmp) / 'startup'
    for debug in (0, 1):
        subprocess.run(['cc', '-std=c11', '-Wall', '-Werror', f'-DDEBUG={debug}',
                        '-DXNU_NATIVE_LEGACY_DISPLAY=1', '-x', 'c', '-', '-o', exe],
                       input=harness, text=True, check=True)
        subprocess.run([exe], check=True)
print('PASS: host simulation, error status preserved; success: IOKit -> root -> display')
