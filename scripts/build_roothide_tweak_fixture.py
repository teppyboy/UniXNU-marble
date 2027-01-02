#!/usr/bin/env python3
"""Build a minimal RootHide/ElleKit tweak fixture (.dylib + Filter plist + .deb).

Targets bundle id org.unixnu.marble.roothideprobe so Track 6 can install via
unixnu-appinst + Irisin and prove live tweak injection.
"""
import argparse
import hashlib
import io
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / 'package/tools/marble_probe_tweak/marble_roothide_probe_tweak.c'
FILTER_PLIST = REPO / 'package/tools/marble_probe_tweak/MarbleRootHideProbe.plist'
DYLIB_NAME = 'marble_roothide_probe_tweak.dylib'
PLIST_NAME = 'marble_roothide_probe_tweak.plist'
TWEAK_DIR = 'usr/lib/TweakInject'
TARGET = 'arm64e-apple-ios27.2'
PAGE_SIZE = 16384

CPU_TYPE_ARM64 = 0x0100000c
CPU_SUBTYPE_ARM64E = 2
LC_RPATH = 0x8000001c
MH_MAGIC_64 = 0xfeedfacf


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def run(cmd, cwd=None, capture=True):
    return subprocess.run(
        [str(c) for c in cmd],
        cwd=cwd,
        check=True,
        text=True,
        capture_output=capture,
    )


def parse_macho(path: Path):
    data = path.read_bytes()
    if len(data) < 32:
        raise SystemExit(f'{path}: too small for Mach-O')
    magic, cputype, cpusubtype, _filetype, ncmds, sizeofcmds, _flags, _res = struct.unpack_from(
        '<IiiIIIII', data, 0
    )
    if magic != MH_MAGIC_64:
        raise SystemExit(f'{path}: not a 64-bit Mach-O (magic {magic:#x})')
    if cputype != CPU_TYPE_ARM64 or (cpusubtype & 0x00ffffff) != CPU_SUBTYPE_ARM64E:
        raise SystemExit(f'{path}: expected arm64e, got cputype={cputype:#x} subtype={cpusubtype:#x}')
    rpaths = []
    off = 32
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from('<II', data, off)
        if cmd == LC_RPATH:
            str_off = struct.unpack_from('<I', data, off + 8)[0]
            raw = data[off + str_off:off + cmdsize]
            rpaths.append(raw.split(b'\x00', 1)[0].decode('utf-8', 'replace'))
        off += cmdsize
    return rpaths


def codesign_verbose(dylib: Path) -> str:
    proc = subprocess.run(
        ['codesign', '-dv', '--verbose=4', str(dylib)],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise SystemExit(f'codesign -dv failed: {proc.stderr.strip()}')
    return proc.stderr + proc.stdout


def codesign_entitlements(dylib: Path) -> str:
    proc = subprocess.run(
        ['codesign', '-d', '--entitlements', ':-', str(dylib)],
        text=True,
        capture_output=True,
    )
    out = (proc.stdout + proc.stderr).strip()
    # macOS prints "codesign_allocate: ..." noise sometimes; treat absence of plist keys as empty.
    return out


def make_tar_xz(entries, compression='xz') -> bytes:
    """entries: list of (arcname, mode, bytes). Deterministic uid/gid/mtime=0."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w', format=tarfile.GNU_FORMAT) as tf:
        for arcname, mode, data in sorted(entries, key=lambda e: e[0]):
            info = tarfile.TarInfo(arcname)
            info.size = len(data)
            info.mode = mode
            info.uid = 0
            info.gid = 0
            info.uname = 'root'
            info.gname = 'wheel'
            info.mtime = 0
            tf.addfile(info, io.BytesIO(data))
    raw = buf.getvalue()
    if compression == 'xz':
        return lzma.compress(raw, format=lzma.FORMAT_XZ, check=lzma.CHECK_CRC64, preset=6)
    return raw


def build_deb(out_deb: Path, control_bytes: bytes, data_entries, compression='xz'):
    suffix = '.xz' if compression == 'xz' else '.tar'
    control_name = 'control.tar.xz' if compression == 'xz' else 'control.tar'
    data_name = 'data.tar.xz' if compression == 'xz' else 'data.tar'
    control_tar = make_tar_xz(
        [('./control', 0o644, control_bytes)], compression=compression
    )
    data_tar = make_tar_xz(data_entries, compression=compression)
    members = [
        ('debian-binary', b'2.0\n'),
        (control_name, control_tar),
        (data_name, data_tar),
    ]
    out_deb.write_bytes(build_ar(members))
    return suffix


def build_ar(members) -> bytes:
    """Deterministic GNU ar archive (mtime/uid/gid 0, mode 0644, even padding)."""
    out = bytearray(b'!<arch>\n')
    for name, data in members:
        if len(name) > 15:
            raise SystemExit(f'ar member name too long: {name}')
        header = (
            name.ljust(16)
            + '0'.ljust(12)
            + '0'.ljust(6)
            + '0'.ljust(6)
            + '100644'.ljust(8)
            + str(len(data)).ljust(10)
            + '`\n'
        )
        assert len(header) == 60, len(header)
        out += header.encode('ascii')
        out += data
        if len(data) % 2:
            out += b'\n'
    return bytes(out)


def verify_deb(deb: Path, dylib_bytes: bytes, plist_bytes: bytes, package: str):
    listing = [m.rstrip('/') for m in run(['ar', '-t', str(deb)]).stdout.split()]
    expected = ['debian-binary', 'control.tar.xz', 'data.tar.xz']
    if listing != expected:
        raise SystemExit(f'ar members {listing} != {expected}')
    with tempfile.TemporaryDirectory(prefix='deb-verify-') as td:
        tmp = Path(td)
        run(['ar', '-x', str(deb)], cwd=tmp)
        if (tmp / 'debian-binary').read_bytes() != b'2.0\n':
            raise SystemExit('debian-binary is not 2.0')
        control_tar = tmp / 'control.tar.xz'
        data_tar = tmp / 'data.tar.xz'
        with tarfile.open(control_tar, 'r:xz') as tf:
            members = tf.getnames()
            control_member = next(m for m in members if m.endswith('/control') or m == './control')
            control = tf.extractfile(control_member).read().decode()
        fields = {}
        for line in control.splitlines():
            if ':' in line and not line.startswith(' '):
                k, v = line.split(':', 1)
                fields[k.strip()] = v.strip()
        if fields.get('Package') != package:
            raise SystemExit(f'control Package {fields.get("Package")!r} != {package!r}')
        if fields.get('Architecture') != 'iphoneos-arm64e':
            raise SystemExit(f'control Architecture {fields.get("Architecture")!r} != iphoneos-arm64e')
        with tarfile.open(data_tar, 'r:xz') as tf:
            names = tf.getnames()
            want_dylib = f'./{TWEAK_DIR}/{DYLIB_NAME}'
            want_plist = f'./{TWEAK_DIR}/{PLIST_NAME}'
            if want_dylib not in names or want_plist not in names:
                raise SystemExit(f'data.tar members missing expected paths: {names}')
            got_dylib = tf.extractfile(want_dylib).read()
            got_plist = tf.extractfile(want_plist).read()
        if sha256_bytes(got_dylib) != sha256_bytes(dylib_bytes):
            raise SystemExit('data.tar dylib sha256 mismatch')
        if sha256_bytes(got_plist) != sha256_bytes(plist_bytes):
            raise SystemExit('data.tar plist sha256 mismatch')
    return listing


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        '--out',
        default=str(REPO / 'outputs/UniXNU_marble/build/roothide-fixtures'),
    )
    ap.add_argument('--sdk', default=None)
    ap.add_argument('--bundle-id', default='org.unixnu.marble.roothideprobe')
    ap.add_argument('--package', default='org.unixnu.marble.roothideprobe.tweak')
    ap.add_argument('--version', default='1.0')
    args = ap.parse_args()

    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    sdk = args.sdk
    if not sdk:
        sdk = run(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path']).stdout.strip()

    plist_bytes = FILTER_PLIST.read_bytes()
    if args.bundle_id.encode() not in plist_bytes:
        raise SystemExit(
            f'Filter plist {FILTER_PLIST} does not reference bundle id {args.bundle_id}'
        )

    with tempfile.TemporaryDirectory(prefix='tweak-build-') as td:
        work = Path(td)
        dylib = work / DYLIB_NAME
        run([
            'xcrun', 'clang',
            '-target', TARGET,
            '-isysroot', sdk,
            '-dynamiclib',
            '-O2',
            '-Wall', '-Wextra', '-Werror',
            '-install_name', f'@rpath/{DYLIB_NAME}',
            '-o', dylib,
            SRC,
        ])
        run([
            'codesign', '--force', '--sign', '-',
            '--pagesize', str(PAGE_SIZE),
            '--digest-algorithm', 'sha256',
            '--identifier', args.package,
            dylib,
        ])
        run(['codesign', '--verify', '--strict', dylib])

        rpaths = parse_macho(dylib)
        for rp in rpaths:
            if '/var/jb' in rp or '.jbroot' in rp:
                raise SystemExit(f'dylib has forbidden LC_RPATH {rp!r}')
        cs = codesign_verbose(dylib)
        m = re.search(r'Page size=(\d+)', cs)
        if not m or int(m.group(1)) != PAGE_SIZE:
            raise SystemExit(f'codesign page size not {PAGE_SIZE}: {cs}')
        page_size = int(m.group(1))
        cdhash_m = re.search(r'CDHash=([0-9a-fA-F]+)', cs)
        if not cdhash_m:
            raise SystemExit('could not parse CDHash from codesign output')
        cdhash = cdhash_m.group(1)
        ents = codesign_entitlements(dylib)
        if '<key>' in ents or '<dict>' in ents:
            raise SystemExit(f'dylib unexpectedly has entitlements: {ents}')

        dylib_bytes = dylib.read_bytes()

    control = (
        f'Package: {args.package}\n'
        f'Name: Marble RootHide Probe Tweak\n'
        f'Version: {args.version}\n'
        f'Architecture: iphoneos-arm64e\n'
        f'Maintainer: UniXNU <marble@unixnu.local>\n'
        f'Section: Tweak Injection\n'
        f'Priority: optional\n'
        f'Description: RootHide/ElleKit injection probe tweak for {args.bundle_id}\n'
    ).encode()

    data_entries = [
        (f'./{TWEAK_DIR}/{DYLIB_NAME}', 0o755, dylib_bytes),
        (f'./{TWEAK_DIR}/{PLIST_NAME}', 0o644, plist_bytes),
    ]
    compression = 'xz'
    deb_name = f'{args.package}_{args.version}_iphoneos-arm64e.deb'
    deb = out_dir / deb_name
    build_deb(deb, control, data_entries, compression=compression)
    members = verify_deb(deb, dylib_bytes, plist_bytes, args.package)

    # Persist standalone dylib/plist copies next to the deb for inspection.
    (out_dir / DYLIB_NAME).write_bytes(dylib_bytes)
    (out_dir / PLIST_NAME).write_bytes(plist_bytes)

    report = {
        'bundle_id': args.bundle_id,
        'package': args.package,
        'version': args.version,
        'deb': str(deb),
        'deb_sha256': sha256_file(deb),
        'deb_bytes': deb.stat().st_size,
        'deb_members': members,
        'dylib': str(out_dir / DYLIB_NAME),
        'dylib_sha256': sha256_bytes(dylib_bytes),
        'dylib_cdhash': cdhash,
        'filter_plist': str(out_dir / PLIST_NAME),
        'filter_plist_sha256': sha256_bytes(plist_bytes),
        'page_size': page_size,
        'arch': 'arm64e',
        'install_paths': [
            f'{TWEAK_DIR}/{DYLIB_NAME}',
            f'{TWEAK_DIR}/{PLIST_NAME}',
        ],
    }
    (out_dir / 'tweak-report.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    main()
