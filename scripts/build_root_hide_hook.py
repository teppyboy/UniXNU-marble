#!/usr/bin/env python3
"""Build the universal System-volume MarbleRootHideHook.dylib bootstrap hook.

The hook is staged next to MarblePhoneUI.dylib in NativeAdrenoMetal.bundle and
signed ad-hoc with 16 KiB pages for the board trust cache.
"""
import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path

from target import IOS_TARGET, PAGE_SIZE

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / 'package/roothide/marble_roothide_hook.c'
IDENTIFIER = 'org.unixnu.marble.roothide-hook'
INSTALL_NAME = '@loader_path/MarbleRootHideHook.dylib'


def _targets():
    if not IOS_TARGET.startswith('arm64e-'):
        raise ValueError(f'Unexpected iOS target: {IOS_TARGET}')
    return ('arm64' + IOS_TARGET[len('arm64e'):], IOS_TARGET)


def build_roothide_hook_dylib(out_dir: Path, bundle: Path, sdk: str) -> Path:
    """Build and ad-hoc sign MarbleRootHideHook.dylib into `bundle`."""
    library = bundle / 'MarbleRootHideHook.dylib'
    with tempfile.TemporaryDirectory(prefix='marble-rh-hook-') as td:
        slices = []
        for target in _targets():
            arch = target.split('-', 1)[0]
            slice_path = Path(td) / f'MarbleRootHideHook-{arch}.dylib'
            subprocess.run([
                'xcrun', 'clang', '-target', target,
                '-isysroot', sdk,
                '-O2', '-Wall', '-Wextra', '-Werror', '-dynamiclib',
                '-install_name', INSTALL_NAME,
                '-compatibility_version', '1.0.0', '-current_version', '1.0.0',
                '-o', str(slice_path), str(SOURCE),
            ], check=True)
            slices.append(slice_path)
        bundle.mkdir(parents=True, exist_ok=True)
        subprocess.run([
            'xcrun', 'lipo', '-create', *[str(path) for path in slices],
            '-output', str(library),
        ], check=True)
    subprocess.run([
        'codesign', '--force', '--sign', '-', '--pagesize', str(PAGE_SIZE),
        '--digest-algorithm', 'sha256', '--identifier', IDENTIFIER,
        str(library),
    ], check=True)
    subprocess.run(['codesign', '--verify', '--strict', str(library)], check=True)
    return library


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path,
                        default=REPO / 'build/roothide/MarbleRootHideHook.dylib')
    args = parser.parse_args()
    sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'],
                                  text=True).strip()
    output = args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='marble-rh-hook-out-') as td:
        built = build_roothide_hook_dylib(Path(td), Path(td), sdk)
        shutil.copyfile(built, output)
    print(output)


if __name__ == '__main__':
    main()
