#!/usr/bin/env python3
"""Stage the pinned HID headers NativeHomeInput needs into the SDK."""
import argparse
import hashlib
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from target import SDK

TARBALL_SHA256 = '4baad8d6312a2a47f9c9d91e048076f7f623f5bba308f4fa41b0e289a8839cf8'
GRAPHICS_URL = ('https://raw.githubusercontent.com/apple-oss-distributions/IOGraphics/'
                '76285384ff0ce63965a21b8023bf6d7e447fcc19/IOGraphicsFamily/IOKit/graphics/'
                'IOGraphicsTypes.h')
GRAPHICS_SHA256 = 'e7221e3a52e4e9d880f2ea89880d33fa0fb3df00997276d7e723ea3a698cda46'
SDK_PINS = {
    'TargetConditionals.h': ('iphoneos', 'usr/include/TargetConditionals.h',
                             'edb4fa7407ca49cb6470098606cc6fc58aa3751f12d46af198792a5f8774c7f5'),
    'HIDDriverKit/IOHIDDevice.h': (
        'driverkit',
        'System/DriverKit/System/Library/Frameworks/HIDDriverKit.framework/Headers/IOHIDDevice.h',
        'dff83031dcf7edf3cfcdb78dd8bd7cf410a52495c58461c3446c153e3891c10d'),
    'HIDDriverKit/IOHIDDeviceTypes.h': (
        'driverkit',
        'System/DriverKit/System/Library/Frameworks/HIDDriverKit.framework/Headers/'
        'IOHIDDeviceTypes.h',
        '1cd972c2cbaa12e32e4fc2e057843105f8880c82b1e513fe9038017ac3d9b8a9'),
}
TARBALL_DIRS = {'IOHIDFamily': 'hid', 'IOHIDSystem/IOKit/hidsystem': 'hidsystem'}


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def check(path, digest):
    if sha256(path) != digest:
        raise ValueError(f'{path}: hash mismatch, expected {digest}')
    return path


def sdk_path(sdk):
    return Path(subprocess.check_output(['xcrun', '--sdk', sdk, '--show-sdk-path'], text=True).strip())


def build(tarball, out):
    check(tarball, TARBALL_SHA256)
    include = out / 'include'
    for name, (sdk, relative, digest) in SDK_PINS.items():
        source = check(sdk_path(sdk) / relative, digest)
        target = include / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    graphics = include / 'IOKit/graphics/IOGraphicsTypes.h'
    if not graphics.is_file() or sha256(graphics) != GRAPHICS_SHA256:
        graphics.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['curl', '-qfsSL', '--max-time', '30', GRAPHICS_URL, '-o', str(graphics)],
                       check=True)
        check(graphics, GRAPHICS_SHA256)
    with tarfile.open(tarball) as tar:
        for member in tar:
            parts = Path(member.name).parts
            dest = TARBALL_DIRS.get('/'.join(parts[1:-1]))
            if dest and member.isfile() and member.name.endswith('.h'):
                extracted = tar.extractfile(member)
                if extracted is not None:
                    target = include / 'IOKit' / dest / parts[-1]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(extracted.read())
    return include


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tarball', type=Path, required=True, help='pinned HID header tarball')
    parser.add_argument('--output', type=Path, default=SDK / 'marble-hid',
                        help='directory that receives include/')
    args = parser.parse_args()
    include = build(args.tarball, args.output)
    print(len(list(include.rglob('*.h'))), 'headers in', include)


if __name__ == '__main__':
    main()
