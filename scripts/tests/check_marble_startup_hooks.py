#!/usr/bin/env python3
"""Check the board startup patches are applied to a replayed XNU tree, not a kernel build."""
import argparse
import subprocess
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('xnu', type=Path)
xnu = parser.parse_args().xnu
repo = Path(__file__).resolve().parents[2]
directory = repo / 'patches/xnu-12377'
series = [line.strip() for line in (directory / 'series').read_text().splitlines()
          if line.strip() and not line.lstrip().startswith('#')]
assert series, 'empty startup series'
for name in series:
    patch = directory / name
    target = None
    added = []
    blocks = []
    for line in patch.read_text().splitlines():
        if line.startswith('+++ b/'):
            target = line[6:]
        elif line.startswith('+') and not line.startswith('+++'):
            added.append(line[1:] + '\n')
        elif added:
            blocks.append(''.join(added))
            added = []
    if added:
        blocks.append(''.join(added))
    assert target and blocks, name
    source = (xnu / target).read_text()
    for block in blocks:
        assert block in source, (name, target)
    result = subprocess.run(['git', 'apply', '--reverse', '--check', str(patch)], cwd=xnu,
                            capture_output=True, text=True)
    assert result.returncode == 0, (name, result.stderr)
    print('PASS', name, target)
for target in ('bsd/kern/bsd_init.c', 'bsd/kern/kern_exec.c', 'osfmk/arm/pmap/pmap.c',
               'osfmk/arm64/machine_routines.c', 'osfmk/kern/debug.c', 'bsd/kern/kern_exit.c',
               'pexpert/arm/pe_bootargs.c'):
    source = (xnu / target).read_text()
    for forbidden in ('native_root_block_authorized', 'native_marble_bindfs_allowed'):
        assert forbidden not in source, (target, forbidden)
print(f'PASS: {len(series)} startup patches applied and excluded hooks absent')
