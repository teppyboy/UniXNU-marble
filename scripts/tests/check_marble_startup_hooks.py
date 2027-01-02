#!/usr/bin/env python3
"""Check the board startup patches are applied to a replayed XNU tree, not a kernel build."""
import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('xnu', type=Path)
xnu = parser.parse_args().xnu
repo = Path(__file__).resolve().parents[2]
directory = repo / 'patches/xnu-12377'
series = [line.strip() for line in (directory / 'series').read_text().splitlines()
          if line.strip() and not line.lstrip().startswith('#')]
assert series, 'empty startup series'
patch_entries = []
touched_files = set()
for name in series:
    patch = directory / name
    target = None
    added = []
    entries = []
    for line in patch.read_text().splitlines():
        if line.startswith('+++ b/'):
            if added:
                entries.append((target, ''.join(added)))
                added = []
            target = line[6:]
        elif line.startswith('+') and not line.startswith('+++'):
            added.append(line[1:] + '\n')
        elif added:
            entries.append((target, ''.join(added)))
            added = []
    if added:
        entries.append((target, ''.join(added)))
    assert entries and all(t for t, _ in entries), name
    patch_entries.append((name, patch, entries))
    touched_files.update(t for t, _ in entries)

# Unwind the entire series in reverse order on a temp copy of touched files
# so stacked patches on shared files (e.g. security/mac_vfs.c) verify cleanly.
with tempfile.TemporaryDirectory(prefix='marble-startup-hooks-') as td:
    snap = Path(td)
    for rel in sorted(touched_files):
        dst = snap / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(xnu / rel, dst)
    for name, patch, _ in reversed(patch_entries):
        result = subprocess.run(['git', 'apply', '--reverse', str(patch)], cwd=snap,
                                capture_output=True, text=True)
        assert result.returncode == 0, (name, result.stderr)

for name, _, entries in patch_entries:
    print('PASS', name, ', '.join(dict.fromkeys(t for t, _ in entries)))
print(f'PASS: {len(series)} startup patches reverse-applied cleanly')
