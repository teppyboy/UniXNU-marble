#!/usr/bin/env python3
"""Build a minimal ad-hoc signed arm64e iOS 27.2 non-platform probe .ipa fixture.

Produces <out>/marble-roothide-probe.ipa containing Payload/MarbleProbe.app/
{MarbleProbeApp,Info.plist}, signed with 16 KiB pages, no entitlements, and
writes <out>/ipa-report.json. Uses only the Python standard library plus the
installed Xcode toolchain (clang, codesign, lipo, xcrun).
"""
import argparse
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PROBE_DIR = REPO / 'package' / 'tools' / 'marble_probe_app'
DEFAULT_OUT = REPO / 'outputs' / 'UniXNU_marble' / 'build' / 'roothide-fixtures'
TARGET = 'arm64e-apple-ios27.2'
PAGE_SIZE = 16384


def die(msg):
    print(f'error: {msg}', file=sys.stderr)
    raise SystemExit(1)


def run(cmd, **kw):
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, **kw)
    if r.returncode != 0:
        die(f"command failed ({r.returncode}): {' '.join(str(c) for c in cmd)}\n"
            f"{r.stdout}{r.stderr}")
    return r


def find_sdk(explicit):
    if explicit:
        sdk = Path(explicit)
        if not sdk.is_dir():
            die(f'SDK path does not exist: {sdk}')
        return str(sdk)
    xcrun = shutil.which('xcrun')
    if not xcrun:
        die('xcrun not found in PATH')
    r = subprocess.run([xcrun, '--sdk', 'iphoneos', '--show-sdk-path'],
                       capture_output=True, text=True)
    sdk = r.stdout.strip()
    if r.returncode != 0 or not sdk or not Path(sdk).is_dir():
        die(f'failed to resolve iPhoneOS SDK: {r.stderr.strip()}')
    return sdk


def require_tool(name):
    path = shutil.which(name)
    if not path:
        die(f'required tool not found in PATH: {name}')
    return path


def build_info_plist(path: Path, identifier: str, app_name: str):
    plist = {
        'CFBundleDevelopmentRegion': 'en',
        'CFBundleExecutable': app_name,
        'CFBundleIdentifier': identifier,
        'CFBundleInfoDictionaryVersion': '6.0',
        'CFBundleName': app_name,
        'CFBundlePackageType': 'APPL',
        'CFBundleShortVersionString': '1.0',
        'CFBundleSupportedPlatforms': ['iPhoneOS'],
        'CFBundleVersion': '1',
        'LSRequiresIPhoneOS': True,
        'MinimumOSVersion': '15.0',
        'UIDeviceFamily': [1],
    }
    path.write_bytes(plistlib.dumps(plist, fmt=plistlib.FMT_XML, sort_keys=True))


def parse_codesign_detail(path: Path):
    r = subprocess.run(['codesign', '--display', '--verbose=4', str(path)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        die(f'codesign --display failed for {path}: {r.stderr.strip()}')
    out = r.stdout + r.stderr
    info = {}
    for line in out.splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            info.setdefault(k.strip(), v.strip())
    return info, out


def parse_codedir_page_size(path: Path):
    """Fallback: parse LC_CODE_SIGNATURE -> CodeDirectory pageSize (log2)."""
    data = path.read_bytes()
    if len(data) < 32 or data[:4] != b'\xcf\xfa\xed\xfe':
        return None
    ncmds = int.from_bytes(data[16:20], 'little')
    off = 32
    for _ in range(ncmds):
        cmd = int.from_bytes(data[off:off + 4], 'little')
        cmdsize = int.from_bytes(data[off + 4:off + 8], 'little')
        if cmd == 0x1d:  # LC_CODE_SIGNATURE
            cs_off = int.from_bytes(data[off + 8:off + 12], 'little')
            # SuperBlob: magic(4) length(4) count(4)
            count = int.from_bytes(data[cs_off + 8:cs_off + 12], 'big')
            for i in range(count):
                e = cs_off + 12 + i * 8
                blob_type = int.from_bytes(data[e:e + 4], 'big')
                blob_off = int.from_bytes(data[e + 4:e + 8], 'big')
                if blob_type == 0:  # CodeDirectory
                    cd = cs_off + blob_off
                    # pageSize field is at offset 39 in CodeDirectory
                    log2_page = data[cd + 39]
                    return 1 << log2_page if log2_page else 0
        off += cmdsize
    return None


def parse_entitlements(path: Path):
    r = subprocess.run(['codesign', '--display', '--entitlements', '-', '--xml', str(path)],
                       capture_output=True)
    out = r.stdout
    if b'<plist' in out:
        start = out.find(b'<?xml')
        if start < 0:
            start = out.find(b'<plist')
        try:
            obj = plistlib.loads(out[start:])
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}
    return {}


def deterministic_zip(zip_path: Path, entries):
    """entries: list of (arcname, source_path, mode)."""
    with zipfile.ZipFile(zip_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, src, mode in sorted(entries):
            zi = zipfile.ZipInfo(arcname, date_time=(1980, 1, 1, 0, 0, 0))
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = ((mode & 0xFFFF) << 16)
            zi.create_system = 3  # Unix
            zf.writestr(zi, src.read_bytes())


def sha256_file(path: Path):
    with path.open('rb') as fh:
        return hashlib.file_digest(fh, 'sha256').hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', default=str(DEFAULT_OUT))
    ap.add_argument('--sdk', default=None)
    ap.add_argument('--identifier', default='org.unixnu.marble.roothideprobe')
    ap.add_argument('--app-name', default='MarbleProbeApp')
    args = ap.parse_args()

    require_tool('codesign')
    require_tool('lipo')
    sdk = find_sdk(args.sdk)

    main_c = PROBE_DIR / 'main.c'
    if not main_c.is_file():
        die(f'missing probe source: {main_c}')

    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix='marble-probe-app-') as td:
        work = Path(td)
        app_dir = work / 'Payload' / f'{args.app_name}.app'
        app_dir.mkdir(parents=True)
        exe = app_dir / args.app_name
        plist = app_dir / 'Info.plist'

        run(['xcrun', 'clang', '-target', TARGET, '-isysroot', sdk,
             '-O2', '-Wall', '-Wextra', '-Werror', str(main_c), '-o', str(exe)])
        exe.chmod(0o755)
        build_info_plist(plist, args.identifier, args.app_name)

        ent_file = work / 'entitlements.plist'
        ent_file.write_bytes(plistlib.dumps(
            {'application-identifier': args.identifier}, fmt=plistlib.FMT_XML))
        sign_base = ['codesign', '--force', '--sign', '-',
                     '--pagesize', str(PAGE_SIZE),
                     '--digest-algorithm', 'sha256',
                     '--entitlements', str(ent_file),
                     '--identifier', args.identifier]
        run(sign_base + [str(exe)])
        run(sign_base + [str(app_dir)])
        run(['codesign', '--verify', '--strict', '--deep', str(app_dir)])

        # Verify Mach-O arch.
        arch_out = run(['lipo', '-archs', str(exe)]).stdout.strip()
        if arch_out != 'arm64e':
            die(f'unexpected arch: {arch_out!r} (want arm64e)')

        # Verify page size and extract CDHash.
        info, detail = parse_codesign_detail(exe)
        page_size = None
        if 'Page size' in info:
            try:
                page_size = int(info['Page size'])
            except ValueError:
                page_size = None
        if page_size is None:
            page_size = parse_codedir_page_size(exe)
        if page_size != PAGE_SIZE:
            die(f'page size verification failed: got {page_size}, want {PAGE_SIZE}')

        cdhash = info.get('CDHash')
        if not cdhash:
            die('failed to read CDHash from codesign output')

        # Verify Info.plist bundle id.
        parsed = plistlib.loads(plist.read_bytes())
        if parsed.get('CFBundleIdentifier') != args.identifier:
            die('Info.plist CFBundleIdentifier mismatch')

        # Verify only the required application-identifier entitlement (non-platform user app).
        expected_ent = {'application-identifier': args.identifier}
        ent = parse_entitlements(exe)
        if ent != expected_ent:
            die(f'unexpected executable entitlements: {ent!r} (want {expected_ent!r})')
        ent_bundle = parse_entitlements(app_dir)
        if ent_bundle != expected_ent:
            die(f'unexpected bundle entitlements: {ent_bundle!r} (want {expected_ent!r})')

        ipa = out_dir / 'marble-roothide-probe.ipa'
        # Zip the complete signed bundle, including the bundle seal that
        # codesign wrote to _CodeSignature/CodeResources; omitting it makes
        # the installed bundle fail verification (invalid resource directory).
        entries = []
        for path in sorted(app_dir.rglob('*')):
            if not path.is_file():
                continue
            arcname = path.relative_to(work).as_posix()
            mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            entries.append((arcname, path, mode))
        deterministic_zip(ipa, entries)

        # Verify zip contents and that the extracted bundle still verifies.
        with zipfile.ZipFile(ipa) as zf:
            names = set(zf.namelist())
        want_exe = f'Payload/{args.app_name}.app/{args.app_name}'
        want_plist = f'Payload/{args.app_name}.app/Info.plist'
        want_seal = f'Payload/{args.app_name}.app/_CodeSignature/CodeResources'
        if not {want_exe, want_plist, want_seal} <= names:
            die(f'ipa missing expected entries: {sorted(names)}')
        with tempfile.TemporaryDirectory(prefix='marble-probe-ipa-check-') as check_td:
            with zipfile.ZipFile(ipa) as zf:
                zf.extractall(check_td)
            extracted_app = Path(check_td) / 'Payload' / f'{args.app_name}.app'
            (extracted_app / args.app_name).chmod(0o755)
            run(['codesign', '--verify', '--strict', '--deep', str(extracted_app)])

        report = {
            'bundle_id': args.identifier,
            'ipa': str(ipa),
            'ipa_sha256': sha256_file(ipa),
            'ipa_bytes': ipa.stat().st_size,
            'executable_cdhash': cdhash,
            'identifier': args.identifier,
            'page_size': page_size,
            'arch': arch_out,
            'entitlements': ent,
            'target': TARGET,
        }
        report_path = out_dir / 'ipa-report.json'
        report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
        print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
