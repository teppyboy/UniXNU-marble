#!/usr/bin/env python3
"""Experimental 24B119 source replay only. Run optional tests inside the temporary XNU tree."""
import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

BOARD = Path(__file__).resolve().parents[1]
U = '58fd80fd6f5561f0a1e7397f4828f250f798989c'
X = 'ac9718fb1af618d5ce8678d0dc6e8a58f252216f'


def entries(series):
    return [s.strip() for s in series.splitlines() if s.strip() and not s.lstrip().startswith('#')]


def startup_patches():
    return ['patches/xnu-12377/' + p
            for p in entries((BOARD / 'patches/xnu-12377/series').read_text())]


def board_patches():
    """Board changes the linked kernel carries beyond the upstream series.

    webkit-gpu-page-size stays out: it skips a MACF check. The TrustCache and firehose
    headers come from the pinned Apple sources that build_xnu_objects.sh extracts.
    """
    return [
        'patches/xnu-11417/release-msgbuf-size.patch',
        'patches/xnu-11417/marble-storage-capacity.patch',
        'patches/xnu-11417/native-union-statfs-fsid.patch',
        'patches/xnu-11417/marble-bindfs-lowerrootvp.patch',
        'patches/xnu-11417/marble-preserve-root-union.patch',
        'patches/xnu-11417/marble-spawn-fail-log.patch',
        'patches/xnu-11417/swap-early-retry-and-budget.patch',
        'patches/xnu-11417/marble-retained-sleep.patch',
        'patches/xnu-11417/native-rtc.patch',
        'shared/source/patches/xnu-12377/zzx-pmap-batch-flush-non-cacheable.patch',
        'patches/xnu-11417/marble-edge-prime-cpu.patch',
        'patches/xnu-11417/marble-edge-stickiness.patch',
        'patches/xnu-11417/sheng-cpu-idle.patch',
        'patches/xnu-11417/audiomxd-rt-computation-19m.patch',
        'patches/xnu-11417/early-video-console.patch',
        'patches/xnu-11417/native-pac-el0.patch',
        'patches/xnu-11417/vm-shared-region-trace-none.patch',
        'patches/xnu-11417/gpu-trust-cache.patch',
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__, usage='%(prog)s UNIXNU APPLE [-- COMMAND ...]')
    parser.add_argument('unixnu')
    parser.add_argument('apple')
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    for repo, pin in [(args.unixnu, U), (args.apple, X)]:
        head = subprocess.check_output(['git', '-C', repo, 'rev-parse', 'HEAD'], text=True).strip()
        if head != pin:
            sys.exit(f'{repo}: expected {pin}, got {head}')

    def upstream(path):
        return subprocess.check_output(['git', '-C', args.unixnu, 'show', f'{U}:{path}'])

    arch = entries(upstream('profiles/arch/arm64e/patches/xnu/series').decode())
    soc = entries((BOARD / 'socs/sm7475/patches/xnu/series').read_text())
    os_series = entries((BOARD / 'profiles/os/kernel/patches/xnu/series').read_text())
    if len(arch) != 100 or soc or len(os_series) != 4 or not all(p.startswith('arch:') for p in os_series):
        sys.exit('Expected 100 architecture, 0 SoC and 4 upstream OS patches')
    startup = startup_patches()
    patches = ['patches/xnu-12377/' + Path(p).name for p in arch + os_series]
    patches.insert(100, 'shared/source/patches/xnu/sheng-platform-power.patch')
    patches.extend(['patches/xnu-12377/marble-startup.patch',
                    'patches/xnu-11417/fractional-mhz-microtime.patch'])
    patches.extend(startup)
    patches.extend(board_patches())
    board = {'shared/source/patches/xnu/sheng-platform-power.patch',
             'patches/xnu-12377/marble-startup.patch',
             'patches/xnu-11417/fractional-mhz-microtime.patch', *startup, *board_patches()}
    with tempfile.TemporaryDirectory() as work:
        with tempfile.TemporaryFile() as archive:
            subprocess.run(['git', '-C', args.apple, 'archive', X], stdout=archive, check=True)
            archive.seek(0)
            subprocess.run(['tar', 'xf', '-'], cwd=work, stdin=archive, check=True)
        subprocess.run(['git', 'init', '-q'], cwd=work, check=True)
        for i, patch in enumerate(patches, 1):
            print(i, patch, flush=True)
            try:
                data = (BOARD / patch).read_bytes() if patch in board else upstream(patch)
            except OSError as exc:
                sys.exit(f'First failure: #{i} {exc}')
            if subprocess.run(['git', 'apply', '-'], cwd=work, input=data, check=False).returncode:
                sys.exit(f'First failure: #{i} {patch}')
        if args.command:
            return subprocess.run(args.command, cwd=work, check=False).returncode


if __name__ == '__main__':
    sys.exit(main())
