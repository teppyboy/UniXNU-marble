#!/usr/bin/env python3
"""Write the board release export list consumed by kernel_toolchain.link.

XNU generates all-kpi.exp (the board release export list) and all-alias.exp
(exported symbol aliases). Only symbols implemented by the linked objects may
appear in the -exported_symbols_list file; the rule is the one used by the
upstream ios27_migration build (a2fc9392).
"""
import argparse
import fnmatch
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from target import SDK, XNU_16K_DIR

EXTRA_OBJECTS = ('version.o', 'lastkerneldataconst.o', 'lastkernelconstructor.o')


def generate(obj_dir, out, extra=(), nm=('xcrun', 'nm', '-gUj')):
    obj_dir = Path(obj_dir)
    objects = (obj_dir/'link.filelist').read_text().split()
    objects += [str(obj_dir/name) for name in EXTRA_OBJECTS]
    objects += [str(path) for path in extra]
    names = set()
    for index in range(0, len(objects), 80):
        result = subprocess.run([*nm, *objects[index:index+80]],
                                capture_output=True, text=True, check=True)
        names.update(name for name in result.stdout.splitlines()
                     if name.startswith('_') and ' ' not in name)
    aliases = [line.split() for line in (obj_dir/'all-alias.exp').read_text().splitlines()
               if len(line.split()) == 2]
    while True:
        added = {alias for symbol, alias in aliases if symbol in names} - names
        if not added:
            break
        names |= added
    wanted = [line.strip() for line in (obj_dir/'all-kpi.exp').read_text().splitlines()
              if line.strip() and not line.startswith('#')]
    kept = [symbol for symbol in wanted
            if symbol in names or ('*' in symbol and any(fnmatch.fnmatchcase(name, symbol) for name in names))]
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text('\n'.join(kept) + '\n')
    return len(wanted), len(kept)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--obj', type=Path, default=XNU_16K_DIR/'obj/RELEASE_ARM64_BCM2837')
    parser.add_argument('--out', type=Path, default=SDK/'board-release.exports')
    parser.add_argument('--extra', type=Path, action='append', default=[])
    args = parser.parse_args(argv)
    wanted, kept = generate(args.obj, args.out, args.extra)
    print(f'exports {wanted} kept {kept} omitted {wanted - kept}')


if __name__ == '__main__':
    main()
