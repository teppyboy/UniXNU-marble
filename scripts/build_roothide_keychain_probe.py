#!/usr/bin/env python3
"""Build and ad-hoc sign the standalone marble keychain round-trip probe.

Targets arm64e-apple-ios27.2 with 16 KiB code-signing pages. No entitlements
are applied: the probe only uses public Security.framework APIs.
"""
import argparse
import hashlib
import json
import plistlib
import re
import struct
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / 'package/tools/marble_keychain_probe.m'
TARGET = 'arm64e-apple-ios27.2'
PAGE_SIZE = 16384
ARM64E_CPU_TYPE = 0x0100000C
ARM64E_CPU_SUBTYPE = 2
MH_EXECUTE = 2


def fail(message: str) -> 'NoReturn':
    print(f'error: {message}', file=sys.stderr)
    raise SystemExit(1)


def run(cmd, *, capture=False):
    try:
        return subprocess.run(
            [str(c) for c in cmd],
            check=not capture,
            capture_output=capture,
            text=capture,
        )
    except FileNotFoundError as exc:
        fail(f'missing required tool: {cmd[0]} ({exc})')
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or '').strip() if capture else ''
        fail(f'command failed ({exc.returncode}): {" ".join(str(c) for c in cmd)}'
             + (f'\n{stderr}' if stderr else ''))


def sha256_file(path: Path) -> str:
    with path.open('rb') as fh:
        return hashlib.file_digest(fh, 'sha256').hexdigest()


def parse_macho(path: Path):
    raw = path.read_bytes()
    if len(raw) < 32:
        fail(f'{path} is too small to be a Mach-O binary')
    magic = struct.unpack_from('<I', raw, 0)[0]
    if magic != 0xFEEDFACF:
        fail(f'{path} is not a 64-bit Mach-O binary (magic=0x{magic:08x})')
    cputype, cpusubtype, filetype = struct.unpack_from('<III', raw, 4)
    subtype = cpusubtype & 0x00FFFFFF
    if cputype != ARM64E_CPU_TYPE or subtype != ARM64E_CPU_SUBTYPE:
        fail(f'{path} is not arm64e (cputype=0x{cputype:x} cpusubtype=0x{cpusubtype:x})')
    if filetype != MH_EXECUTE:
        fail(f'{path} is not a Mach-O executable (filetype={filetype})')
    return 'arm64e'


def sign_binary(binary: Path, identifier: str, entitlements_path: Path | None = None):
    cmd = [
        'codesign', '--force', '--sign', '-',
        '--pagesize', str(PAGE_SIZE),
        '--digest-algorithm', 'sha256',
        '--identifier', identifier,
    ]
    if entitlements_path is not None:
        cmd += ['--entitlements', entitlements_path]
    cmd.append(binary)
    run(cmd)
    run(['codesign', '--verify', '--strict', binary])


def codesign_detail(binary: Path) -> str:
    r = run(['codesign', '--display', '--verbose=4', binary], capture=True)
    # codesign writes its display output to stderr.
    return (r.stderr or '') + (r.stdout or '')


def parse_codesign(detail: str):
    cdhash_match = re.search(r'^CDHash=([0-9a-f]{40,64})$', detail, re.MULTILINE)
    if not cdhash_match:
        fail('codesign output has no CDHash')
    page_match = re.search(r'^Page size=(\d+)$', detail, re.MULTILINE)
    if not page_match:
        fail('codesign output has no Page size')
    page_size = int(page_match.group(1))
    if page_size != PAGE_SIZE:
        fail(f'code-signing page size is {page_size}, expected {PAGE_SIZE}')
    ident_match = re.search(r'^Identifier=(.+)$', detail, re.MULTILINE)
    identifier = ident_match.group(1).strip() if ident_match else ''
    return cdhash_match.group(1), page_size, identifier


def parse_entitlements(binary: Path):
    r = run(['codesign', '--display', '--entitlements', '-', '--xml', binary], capture=True)
    blob = (r.stdout or b'') if isinstance(r.stdout, bytes) else (r.stdout or '')
    if isinstance(blob, str):
        blob = blob.encode()
    if not blob.strip() or b'<plist' not in blob:
        return {}
    try:
        ent = plistlib.loads(blob)
    except Exception as exc:
        fail(f'failed to parse entitlements from codesign: {exc}')
    if not isinstance(ent, dict):
        fail(f'unexpected entitlements type: {type(ent).__name__}')
    return ent


def parse_frameworks(binary: Path):
    r = run(['otool', '-L', binary], capture=True)
    out = (r.stdout or '') + (r.stderr or '')
    frameworks = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        path = line.split(' (compatibility version', 1)[0].strip()
        if '/System/Library/Frameworks/' in path and path not in frameworks:
            frameworks.append(path)
    if '/System/Library/Frameworks/Security.framework/Security' not in frameworks:
        fail('probe does not link /System/Library/Frameworks/Security.framework/Security')
    return frameworks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', default=str(REPO / 'outputs/UniXNU_marble/build/roothide-fixtures'),
                        help='output directory')
    parser.add_argument('--sdk', default=None, help='iPhoneOS SDK path (default: xcrun --sdk iphoneos --show-sdk-path)')
    parser.add_argument('--identifier', default='org.unixnu.marble.keychainprobe',
                        help='code-signing identifier')
    parser.add_argument('--entitled', action='store_true',
                        help='build a companion entitled binary for software keychain round-trip testing')
    args = parser.parse_args()

    if not SOURCE.is_file():
        fail(f'missing probe source: {SOURCE}')

    sdk = args.sdk
    if sdk is None:
        r = run(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], capture=True)
        sdk = (r.stdout or '').strip()
        if not sdk:
            fail('xcrun did not return an iPhoneOS SDK path')
    sdk_path = Path(sdk)
    if not sdk_path.is_dir():
        fail(f'SDK path does not exist: {sdk_path}')

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    binary = out_dir / ('marble-keychain-probe-entitled' if args.entitled else 'marble-keychain-probe')

    run([
        'xcrun', 'clang',
        '-target', TARGET,
        '-isysroot', str(sdk_path),
        '-O2', '-Wall', '-Wextra', '-Werror', '-fobjc-arc',
        '-framework', 'Foundation', '-framework', 'Security',
        SOURCE,
        '-o', binary,
    ])

    if not binary.is_file():
        fail(f'compiler did not produce {binary}')
    binary.chmod(0o755)

    expected_ents = {}
    ent_path = None
    if args.entitled:
        expected_ents = {
            'application-identifier': args.identifier,
            'keychain-access-groups': [args.identifier],
            'com.apple.private.security.no-container': True,
        }
        ent_path = out_dir / 'marble-keychain-probe-entitled.plist'
        ent_path.write_bytes(plistlib.dumps(expected_ents))
    try:
        sign_binary(binary, args.identifier, ent_path)
    finally:
        if ent_path is not None:
            ent_path.unlink(missing_ok=True)

    arch = parse_macho(binary)
    detail = codesign_detail(binary)
    cdhash, page_size, signed_identifier = parse_codesign(detail)
    if signed_identifier and signed_identifier != args.identifier:
        fail(f'signed identifier is {signed_identifier!r}, expected {args.identifier!r}')
    frameworks = parse_frameworks(binary)
    entitlements = parse_entitlements(binary)
    if entitlements != expected_ents:
        fail(f'probe entitlements mismatch: got {entitlements!r}, expected {expected_ents!r}')

    report = {
        'binary': str(binary),
        'sha256': sha256_file(binary),
        'bytes': binary.stat().st_size,
        'cdhash': cdhash,
        'identifier': args.identifier,
        'page_size': page_size,
        'arch': arch,
        'frameworks': frameworks,
        'entitlements': entitlements,
        'target': TARGET,
    }
    report_name = 'keychain-probe-entitled-report.json' if args.entitled else 'keychain-probe-report.json'
    report_path = out_dir / report_name
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
