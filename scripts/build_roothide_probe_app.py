#!/usr/bin/env python3
"""Build a staged non-platform RootHide probe app bundle tar (MarbleProbe.app).

Layout (fixed mtime=0, uid/gid=0, deterministic entry order):
  MarbleProbe.app/Info.plist
  MarbleProbe.app/MarbleProbe            (arm64e iOS 27 executable, 16 KiB ad-hoc)
  TweakInject/libMarbleProbeTweak.dylib  (only with --tweak-probe)
  TweakInject/libMarbleProbeTweak.plist  (only with --tweak-probe)

Device staging: extract the tar under a fixed container UUID directory:
  mkdir -p /private/var/containers/Bundle/Application/<UUID>
  marble-stage-apps --root /private/var/containers/Bundle/Application/<UUID> \
      --allow-symlinks < probe.tar
Then copy TweakInject/* into <jbroot>/usr/lib/TweakInject/ and create the arming
marker <jbroot>/.marble-roothide (regular file, mode 0600, root:root).
"""
import argparse
import io
import os
import plistlib
import subprocess
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DETECT_SRC = REPO / 'package/tools/marble_roothide_detect_probe.c'
TWEAK_SRC = REPO / 'package/tools/marble_roothide_tweak_probe.c'
PAGE_SIZE = 16384
BUNDLE_ID = 'org.unixnu.marble.roothideprobe'
EXECUTABLE = 'MarbleProbe'
APP_DIR = 'MarbleProbe.app'
TWEAK_DIR = 'TweakInject'
TWEAK_NAME = 'libMarbleProbeTweak.dylib'
TWEAK_PLIST = 'libMarbleProbeTweak.plist'
MARKER_NAME = '.marble-roothide'


def run(cmd):
    subprocess.run([str(c) for c in cmd], check=True)


def info_plist_bytes() -> bytes:
    data = {
        'CFBundleDevelopmentRegion': 'en',
        'CFBundleExecutable': EXECUTABLE,
        'CFBundleIdentifier': BUNDLE_ID,
        'CFBundleInfoDictionaryVersion': '6.0',
        'CFBundleName': EXECUTABLE,
        'CFBundlePackageType': 'APPL',
        'CFBundleShortVersionString': '1.0',
        'CFBundleSupportedPlatforms': ['iPhoneOS'],
        'CFBundleVersion': '1',
        'MinimumOSVersion': '27.0',
        'UIDeviceFamily': [1],
    }
    return plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=True)


def tweak_filter_plist_bytes() -> bytes:
    data = {
        'Filter': {
            'Bundles': [BUNDLE_ID],
            'Executables': [EXECUTABLE],
        },
        'MarbleMarker': MARKER_NAME,
        'MarbleRequiredFile': f'<jbroot>/{MARKER_NAME}',
    }
    return plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=True)


def sign_16k(path: Path, identifier: str) -> None:
    run([
        'codesign', '--force', '--sign', '-', '--pagesize', str(PAGE_SIZE),
        '--digest-algorithm', 'sha256', '--identifier', identifier, str(path),
    ])
    run(['codesign', '--verify', '--strict', str(path)])


def build_payload(tmp: Path, with_tweak: bool) -> list[tuple[str, str, bytes | None]]:
    """Return (type, arcname, data) entries; type is 'dir' or 'file'."""
    sdk = subprocess.check_output(
        ['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
    app_dir = tmp / APP_DIR
    app_dir.mkdir()
    (app_dir / 'Info.plist').write_bytes(info_plist_bytes())
    exe = app_dir / EXECUTABLE
    run([
        'xcrun', 'clang', '-isysroot', sdk, '-target', 'arm64e-apple-ios27.0',
        '-miphoneos-version-min=27.0', '-O2', '-Wall', '-Wextra', '-Werror',
        str(DETECT_SRC), '-o', str(exe),
    ])
    run([
        'codesign', '--force', '--sign', '-', '--pagesize', str(PAGE_SIZE),
        '--digest-algorithm', 'sha256', '--identifier', BUNDLE_ID, str(app_dir),
    ])
    run(['codesign', '--verify', '--strict', str(app_dir)])

    entries: list[tuple[str, str, bytes | None]] = [('dir', APP_DIR, None)]
    for dirpath, dirnames, filenames in os.walk(app_dir):
        dirnames.sort()
        filenames.sort()
        dp = Path(dirpath)
        for name in dirnames:
            rel = (dp / name).relative_to(tmp).as_posix()
            entries.append(('dir', rel, None))
        for name in filenames:
            fp = dp / name
            rel = fp.relative_to(tmp).as_posix()
            entries.append(('file', rel, fp.read_bytes()))
    if with_tweak:
        dylib = tmp / TWEAK_NAME
        run([
            'xcrun', 'clang', '-isysroot', sdk, '-target', 'arm64e-apple-ios27.0',
            '-miphoneos-version-min=27.0', '-O2', '-Wall', '-Wextra', '-Werror',
            '-dynamiclib', '-install_name', f'@rpath/{TWEAK_NAME}',
            str(TWEAK_SRC), '-o', str(dylib),
        ])
        sign_16k(dylib, BUNDLE_ID + '.tweak')
        entries += [
            ('dir', TWEAK_DIR, None),
            ('file', f'{TWEAK_DIR}/{TWEAK_NAME}', dylib.read_bytes()),
            ('file', f'{TWEAK_DIR}/{TWEAK_PLIST}', tweak_filter_plist_bytes()),
        ]
    entries.sort(key=lambda e: (e[1], e[0]))
    return entries


def write_tar(entries, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(output, 'w', format=tarfile.PAX_FORMAT) as tf:
        for kind, arcname, data in entries:
            ti = tarfile.TarInfo(arcname)
            ti.uid = 0
            ti.gid = 0
            ti.mtime = 0
            if kind == 'dir':
                ti.type = tarfile.DIRTYPE
                ti.mode = 0o755
                tf.addfile(ti)
            else:
                assert data is not None
                ti.type = tarfile.REGTYPE
                ti.mode = 0o755 if (
                    arcname == f'{APP_DIR}/{EXECUTABLE}'
                    or arcname == f'{TWEAK_DIR}/{TWEAK_NAME}'
                ) else 0o644
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))


def verify_tar(path: Path) -> None:
    if not path.is_file():
        raise RuntimeError(f'missing tar: {path}')
    with tarfile.open(path, 'r') as tf:
        members = tf.getmembers()
        names = [m.name for m in members]
        if names != sorted(names):
            raise RuntimeError('tar entries are not deterministically sorted')
        for m in members:
            if m.name.startswith('/') or '..' in m.name.split('/'):
                raise RuntimeError(f'unsafe tar path: {m.name}')
            if m.uid != 0 or m.gid != 0 or m.mtime != 0:
                raise RuntimeError(f'non-deterministic tar metadata on {m.name}')
        by_name = {m.name: m for m in members}
        required = [APP_DIR, f'{APP_DIR}/Info.plist', f'{APP_DIR}/{EXECUTABLE}']
        for req in required:
            if req not in by_name:
                raise RuntimeError(f'missing tar entry: {req}')
        if not by_name[f'{APP_DIR}/{EXECUTABLE}'].isfile():
            raise RuntimeError('probe executable is not a regular file')
        if by_name[f'{APP_DIR}/{EXECUTABLE}'].mode & 0o111 == 0:
            raise RuntimeError('probe executable is not executable')
        with tempfile.TemporaryDirectory(prefix='probe-verify-') as td:
            tmp = Path(td)
            tf.extractall(tmp, filter='data')
            info = plistlib.loads((tmp / APP_DIR / 'Info.plist').read_bytes())
            expect = {
                'CFBundleIdentifier': BUNDLE_ID,
                'CFBundleExecutable': EXECUTABLE,
                'CFBundlePackageType': 'APPL',
                'MinimumOSVersion': '27.0',
            }
            for key, val in expect.items():
                if info.get(key) != val:
                    raise RuntimeError(f'Info.plist {key}={info.get(key)!r} expected {val!r}')
            exe = tmp / APP_DIR / EXECUTABLE
            raw = exe.read_bytes()
            if raw[:4] != b'\xcf\xfa\xed\xfe':
                raise RuntimeError('probe executable is not a thin 64-bit Mach-O')
            archs = subprocess.check_output(['lipo', '-archs', str(exe)], text=True).split()
            if archs != ['arm64e']:
                raise RuntimeError(f'probe executable archs={archs}, expected [arm64e]')
            run(['codesign', '--verify', '--strict', str(tmp / APP_DIR)])
            if f'{TWEAK_DIR}/{TWEAK_NAME}' in by_name:
                plist = plistlib.loads((tmp / TWEAK_DIR / TWEAK_PLIST).read_bytes())
                flt = plist.get('Filter', {})
                if EXECUTABLE not in flt.get('Executables', []):
                    raise RuntimeError('tweak filter missing executable')
                if BUNDLE_ID not in flt.get('Bundles', []):
                    raise RuntimeError('tweak filter missing bundle id')
                if plist.get('MarbleRequiredFile') != f'<jbroot>/{MARKER_NAME}':
                    raise RuntimeError('tweak filter missing marker path')
                dylib = tmp / TWEAK_DIR / TWEAK_NAME
                if dylib.read_bytes()[:4] != b'\xcf\xfa\xed\xfe':
                    raise RuntimeError('tweak dylib is not a Mach-O')
                run(['codesign', '--verify', '--strict', str(dylib)])
    print(f'PASS: verified {path} entries={len(names)}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--tweak-probe', action='store_true',
                        help='include TweakInject/libMarbleProbeTweak.dylib + filter plist')
    parser.add_argument('--verify', action='store_true',
                        help='validate the resulting tar layout and Info.plist')
    args = parser.parse_args()
    output = args.output.resolve()
    with tempfile.TemporaryDirectory(prefix='probe-app-') as td:
        entries = build_payload(Path(td), args.tweak_probe)
        write_tar(entries, output)
    print(f'built {output} bytes={output.stat().st_size} tweak_probe={args.tweak_probe}')
    if args.verify:
        verify_tar(output)


if __name__ == '__main__':
    main()
