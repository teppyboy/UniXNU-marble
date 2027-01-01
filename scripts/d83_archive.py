"""Repackage pinned local compile probes, never a D83 SDK or production seed.

Order is probe.py's passed list, not the unknown current MarbleBoot order.
Source hashes describe the SOURCES commit, not proof of compile-time inputs.
"""

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

# SHA256 of concatenated JSON arrays in FIELDS order, captured from the two
# boot-archive/*-results.json runs. Never learn new pins from supplied donors.
# The last commit that still holds every probed source.
SOURCES = '8e523558e10a6be504486b7bdb60e9636c5bc287'
FIELDS = ('member', 'source', 'source_sha256', 'flags_sha256', 'raw_sha256', 'object_sha256')
PINS = {
    'probe': '1cbb27a364275fdf3d4c526df0a8d0597ee086014645de99dab66caa9aabe6fb',
    'probe-bt': '6bfa68c2e86f8e684c7d40711703b476ead8f39dd8eef3696241284a9c9f27e2',
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_digest(root, relative):
    tracked = subprocess.check_output(['git', '-C', root, 'ls-tree', '--name-only', SOURCES, '--', str(relative)])
    if not tracked:  # fetched or generated, never in Git; the pin still checks it
        return digest(root/relative)
    data = subprocess.check_output(['git', '-C', root, 'show', f'{SOURCES}:{relative}'])
    return hashlib.sha256(data).hexdigest()


def validate(profile, rows):
    pin = hashlib.sha256()
    for row in rows:
        pin.update(json.dumps([row[key] for key in FIELDS]).encode())
    if pin.hexdigest() != PINS.get(profile):
        raise ValueError('unrecognized probe sources, flags, objects or member order')


def inventory(build, profile):
    if profile not in PINS:
        raise ValueError('unknown probe')
    evidence = build/'boot-archive'
    kernel = evidence/profile/'build/kernel'
    try:
        result = json.loads((evidence/f'{profile}-results.json').read_text())
    except (OSError, ValueError) as error:
        raise ValueError(f'unreadable {profile} results') from error
    if result['failed'] != ['MarbleDisplay.cpp']:
        raise ValueError('unexpected probe failures')
    rows = []
    for name in result['passed']:
        if Path(name).name != name or not name.endswith('.o'):
            raise ValueError('invalid member')
        raw = kernel/name.replace('.late.o', '.o')
        target, continuation, source = raw.with_suffix('.d').read_text().split()[:3]
        src = Path(source)
        if (target != f'{raw}:' or continuation != '\\' or src.stem != raw.stem
                or src.resolve() != src):
            raise ValueError(f'unexpected dependency record: {name}')
        root = build.parents[2]
        relative = src.relative_to(root)
        rows.append(dict(zip(FIELDS, [name, str(relative), source_digest(root, relative),
                                     digest(raw.with_suffix('.flags')), digest(raw), digest(kernel/name)], strict=True)))
    validate(profile, rows)
    if digest(build/'cpu-proof/MarbleCpu.o') != rows[-1]['object_sha256']:
        raise ValueError('CPU proof mismatch')
    return rows


def generate(build, profile):
    build = build.resolve(strict=True)
    rows = inventory(build, profile)
    root = build/'d83-native/archive'
    if root.resolve() != root:
        raise ValueError('redirected output directory')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    out = Path(tempfile.mkdtemp(dir=root, prefix=profile+'-'))
    ar = shutil.which('llvm-ar') or '/opt/homebrew/opt/llvm/bin/llvm-ar'
    names = [row['member'] for row in rows]
    path = out/'partial.a'
    subprocess.run([ar, '--format=darwin', 'rcsD', path, *names],
                   cwd=build/'boot-archive'/profile/'build/kernel', check=True)
    if subprocess.check_output([ar, 't', path], text=True).splitlines() != names:
        raise ValueError('archive member order changed')
    with tempfile.TemporaryDirectory(dir=out) as check:
        subprocess.run([ar, 'x', path], cwd=check, check=True)
        for row in rows:
            if digest(Path(check)/row['member']) != row['object_sha256']:
                raise ValueError('archive member changed')
    manifest = {'production': False, 'order': 'probe passed list', 'profile': profile,
                'probe_failures': ['MarbleDisplay.cpp'], 'archive_sha256': digest(path), 'members': rows}
    path.with_suffix('.json').write_text(json.dumps(manifest, indent=2)+'\n')
    return path


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('build', type=Path)
    parser.add_argument('profile', choices=PINS)
    args = parser.parse_args()
    print(generate(args.build, args.profile))
