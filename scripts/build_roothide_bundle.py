#!/usr/bin/env python3
"""Build a randomized RootHide dual-container bundle for marble (16 KiB pages).

Uses pure-C/ObjC Liter8 RootHide helpers (no SSH/sshrd scripts), pinned
ElleKit RootHide 1.2-3, pinned Irisin 5.1.11, Procursus 1900 bootstrap, and
RelaxinUD managed Irisin source lists. Outputs tar archives ready for live
Data-volume staging via marble-stage-apps (--allow-symlinks).

The primary container carries the RootHide arming marker `.marble-roothide`
(regular file, mode 0600, uid/gid 0 in the tar). All rootless `/usr/local/lib`
and `/var/jb` Mach-O install names/loads/rpaths are rewritten to
`@loader_path/.jbroot/...` before 16 KiB re-signing and verified fail-closed.
`MobileSafety.dylib` is ElleKit's safemode UI library: its own LC_ID_DYLIB was
`/usr/local/lib/libsafemode-ui.dylib` (not a missing LC_LOAD dependency), so its
ID is rewritten and `usr/lib/libsafemode-ui.dylib` symlinks to it.

The Irisin LaunchDaemon plist inside the container is rewritten to the stable
`/private/var/db/marble/jbroot/usr/libexec/irisind` path and copied to
`out/wiki.qaq.irisind.plist` for OS launchd staging
(`/System/Library/LaunchDaemons/wiki.qaq.irisind.plist`, or
`launchctl bootstrap system`), which the device/overlay build step owns.
"""
import argparse
import hashlib
import io
import json
import os
import plistlib
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PAGE_SIZE = 16384
ELLEKIT_SHA256 = '741d3ffd332290c12b06a28f12e79443132203876d5539c7dd92ad18ab6a14d3'
IRISIN_SHA256 = 'fc2ab90a57c713dae973bad016fd172b03c3637b37f3f70c309aefad24451740'
MACHO_MAGICS = {b'\xfe\xed\xfa\xcf', b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca'}
STABLE_JBROOT = '/private/var/db/marble/jbroot'
STABLE_IRISIND = STABLE_JBROOT + '/usr/libexec/irisind'
ROOTHIDE_MARKER = '.marble-roothide'
ROOTHIDE_MARKER_MODE = 0o600
ROOTLESS_LIB_PREFIX = '/usr/local/lib/'


def sha256_file(path: Path) -> str:
    with path.open('rb') as fh:
        return hashlib.file_digest(fh, 'sha256').hexdigest()


def jbrand_checksum(val: int) -> int:
    csum = 0
    for shift in range(8, 64, 8):
        csum ^= (val >> shift) & 0xFF
    return csum


def format_jbrand(val: int) -> str:
    return f'{val:016X}'


def parse_jbrand(text: str) -> int | None:
    """Parse a persisted jbrand file: 16 uppercase hex digits + XOR checksum."""
    s = text.strip()
    if not re.fullmatch(r'[0-9A-F]{16}', s):
        return None
    val = int(s, 16)
    if val == 0 or (val & 0xFF) != jbrand_checksum(val):
        return None
    return val


def jbroot_name_for_jbrand(val: int) -> str:
    if val == 0 or (val & 0xFF) != jbrand_checksum(val):
        raise ValueError(f'Invalid jbrand value: {val:#x}')
    return f'.jbroot-{format_jbrand(val)}'


def generate_jbroot_name() -> str:
    """Generate a valid .jbroot-<16-UPPERCASE-HEX> name (low byte = XOR of bytes 1..7)."""
    while True:
        hi = secrets.randbits(56)
        if hi == 0:
            continue
        val = (hi << 8) | jbrand_checksum(hi << 8)
        if val != 0:
            return jbroot_name_for_jbrand(val)


def is_macho(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        if path.stat().st_size < 4:
            return False
        with path.open('rb') as fh:
            return fh.read(4) in MACHO_MAGICS
    except OSError:
        return False


def run(cmd, cwd=None):
    subprocess.run([str(c) for c in cmd], cwd=cwd, check=True)


def extract_deb(deb: Path, dest: Path):
    deb = deb.resolve()
    with tempfile.TemporaryDirectory(prefix='deb-') as td:
        tmp = Path(td)
        run(['ar', '-x', deb], cwd=tmp)
        control_tar = next((p for p in tmp.iterdir() if p.name.startswith('control.tar')), None)
        data_tar = next(p for p in tmp.iterdir() if p.name.startswith('data.tar'))
        run(['tar', '-xf', data_tar, '-C', dest])
        if control_tar is not None:
            control = subprocess.check_output(['tar', '-xOf', str(control_tar), './control'], text=True).strip()
            pkg_m = re.search(r'^Package:\s*(\S+)\s*$', control, re.MULTILINE)
            if pkg_m:
                pkg = pkg_m.group(1)
                dpkg_dir = dest / 'Library/dpkg'
                info_dir = dpkg_dir / 'info'
                info_dir.mkdir(parents=True, exist_ok=True)
                status_path = dpkg_dir / 'status'
                existing = status_path.read_text() if status_path.is_file() else ''
                if not re.search(rf'^Package:\s*{re.escape(pkg)}\s*$', existing, re.MULTILINE):
                    stanza = control
                    if not re.search(r'^Status:', stanza, re.MULTILINE):
                        stanza += '\nStatus: install ok installed'
                    sep = '\n\n' if existing.strip() else ''
                    status_path.write_text(existing.rstrip() + sep + stanza + '\n')
                members = subprocess.check_output(['tar', '-tf', str(data_tar)], text=True).splitlines()
                paths = []
                for entry in members:
                    clean = entry.rstrip('/')
                    if clean in ('', '.'):
                        paths.append('/.')
                    elif clean.startswith('./'):
                        paths.append('/' + clean[2:])
                    elif clean.startswith('/'):
                        paths.append(clean)
                    else:
                        paths.append('/' + clean)
                (info_dir / f'{pkg}.list').write_text('\n'.join(paths) + '\n')


def rewrite_var_jb_rpath(macho: Path, is_irisin: bool = False) -> bool:
    """Replace rootless /var/jb LC_RPATH entries with @loader_path/.jbroot/..."""
    out = subprocess.run(['otool', '-l', str(macho)], capture_output=True, text=True).stdout
    if '/var/jb' not in out:
        return False
    lines = out.splitlines()
    changed = False
    seen = set()
    for i, line in enumerate(lines):
        if line.strip() == 'cmd LC_RPATH':
            for j in range(i + 1, min(i + 6, len(lines))):
                m = re.search(r'path (/var/jb[^\s]*) \(offset', lines[j])
                if m:
                    old = m.group(1)
                    if old in seen:
                        break
                    seen.add(old)
                    if is_irisin:
                        cmd = ['install_name_tool', '-delete_rpath', old, str(macho)]
                    else:
                        new = '@loader_path/.jbroot' + old.removeprefix('/var/jb')
                        if new in out:
                            cmd = ['install_name_tool', '-delete_rpath', old, str(macho)]
                        else:
                            cmd = ['install_name_tool', '-rpath', old, new, str(macho)]
                    r = subprocess.run(cmd, check=False, capture_output=True)
                    if r.returncode == 0:
                        changed = True
                    break
    return changed


def macho_load_command_paths(macho: Path) -> list[tuple[str, str]]:
    """Return (kind, path) for LC_ID_DYLIB/LC_LOAD_*/LC_REEXPORT_DYLIB/LC_RPATH."""
    out = subprocess.run(['otool', '-l', str(macho)], capture_output=True, text=True, check=True).stdout
    lines = out.splitlines()
    result: list[tuple[str, str]] = []
    for i, line in enumerate(lines):
        cmd = line.strip()
        if cmd == 'cmd LC_ID_DYLIB':
            kind = 'id'
        elif cmd in ('cmd LC_LOAD_DYLIB', 'cmd LC_LOAD_WEAK_DYLIB', 'cmd LC_REEXPORT_DYLIB'):
            kind = 'load'
        elif cmd == 'cmd LC_RPATH':
            kind = 'rpath'
        else:
            continue
        for j in range(i + 1, min(i + 6, len(lines))):
            m = re.search(r'\b(?:name|path) ([^\s]+) \(offset', lines[j])
            if m:
                result.append((kind, m.group(1)))
                break
    return result


def rewrite_rootless_install_names(prim: Path) -> set[str]:
    """Rewrite /usr/local/lib Mach-O IDs/loads/rpaths to @loader_path/.jbroot/usr/lib."""
    rewritten: set[str] = set()
    for dirpath, _, filenames in os.walk(prim, followlinks=False):
        dp = Path(dirpath)
        for name in filenames:
            p = dp / name
            if not is_macho(p):
                continue
            entries = macho_load_command_paths(p)
            if not any(path.startswith(ROOTLESS_LIB_PREFIX) for _, path in entries):
                continue
            changed = False
            for kind, old in entries:
                if not old.startswith(ROOTLESS_LIB_PREFIX):
                    continue
                new = '@loader_path/.jbroot/usr/lib/' + old[len(ROOTLESS_LIB_PREFIX):]
                if kind == 'id':
                    cmd = ['install_name_tool', '-id', new, str(p)]
                elif kind == 'load':
                    cmd = ['install_name_tool', '-change', old, new, str(p)]
                else:
                    cmd = ['install_name_tool', '-rpath', old, new, str(p)]
                r = subprocess.run(cmd, check=False, capture_output=True, text=True)
                if r.returncode != 0:
                    raise RuntimeError(f'install_name_tool failed on {p} ({old}): {r.stderr.strip()}')
                changed = True
            if changed:
                rewritten.add(p.relative_to(prim).as_posix())
    return rewritten


def verify_no_rootless_install_names(prim: Path) -> None:
    """Fail closed if any Mach-O still references /usr/local/lib or /var/jb."""
    bad: list[str] = []
    for dirpath, _, filenames in os.walk(prim, followlinks=False):
        dp = Path(dirpath)
        for name in filenames:
            p = dp / name
            if not is_macho(p):
                continue
            for kind, path in macho_load_command_paths(p):
                if (path.startswith(ROOTLESS_LIB_PREFIX) or path == '/usr/local/lib'
                        or path == '/var/jb' or path.startswith('/var/jb/')
                        or path == '/private/var/jb' or path.startswith('/private/var/jb/')):
                    bad.append(f'{p.relative_to(prim).as_posix()} {kind}={path}')
    if bad:
        raise RuntimeError(f'Leftover rootless Mach-O install names: {bad[:10]}')


def slice_cdhashes(path: Path) -> dict[str, str]:
    """Return per-architecture CDHashes for a thin or universal Mach-O."""
    archs = subprocess.check_output(['lipo', '-archs', str(path)], text=True).split()
    result: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix='rh-cdh-') as td:
        for arch in archs:
            if len(archs) == 1:
                target = path
            else:
                target = Path(td) / f'{path.name}.{arch}'
                run(['lipo', '-thin', arch, str(path), '-output', str(target)])
            detail = subprocess.run(['codesign', '--display', '--verbose=4', str(target)],
                                    check=True, capture_output=True, text=True).stderr
            m = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.MULTILINE)
            if not m:
                raise RuntimeError(f'No CDHash for {path} slice {arch}')
            result[arch] = m.group(1)
    return result


def rewrite_irisind_plist(plist_data: dict, jbroot_name: str) -> dict:
    """Rewrite Irisin LaunchDaemon paths to the stable /private/var/db/marble/jbroot."""
    dynamic_prefix = f'/private/var/containers/Bundle/Application/{jbroot_name}'

    def rewrite(value):
        if isinstance(value, str):
            for pfx in (dynamic_prefix, '/private/var/jb', '/var/jb'):
                if value == pfx:
                    return STABLE_JBROOT
                if value.startswith(pfx + '/'):
                    return STABLE_JBROOT + value[len(pfx):]
            if value.startswith('/usr/'):
                return STABLE_JBROOT + value
            return value
        if isinstance(value, list):
            return [rewrite(v) for v in value]
        if isinstance(value, dict):
            return {k: rewrite(v) for k, v in value.items()}
        return value

    plist_data = rewrite(plist_data)
    args = plist_data.get('ProgramArguments')
    if not isinstance(args, list) or not args or args[0] != STABLE_IRISIND:
        plist_data['ProgramArguments'] = [STABLE_IRISIND]
    if plist_data.get('UserName') != 'root':
        raise RuntimeError('Irisin plist UserName must be root')
    env = plist_data.get('EnvironmentVariables') or {}
    if env.get('DISABLE_TWEAKS') != '1':
        raise RuntimeError('Irisin plist must keep DISABLE_TWEAKS=1')
    return plist_data


def sign_16k(path: Path, identifier: str, entitlements: Path | None = None) -> str:
    cmd = [
        'codesign', '--force', '--sign', '-', '--pagesize', str(PAGE_SIZE),
        '--digest-algorithm', 'sha256', '--identifier', identifier,
    ]
    if entitlements is not None:
        cmd += ['--entitlements', str(entitlements), '--generate-entitlement-der']
    cmd.append(str(path))
    run(cmd)
    run(['codesign', '--verify', '--strict', str(path)])
    if entitlements is not None:
        signed_bytes = path.read_bytes()
        is_exec = (len(signed_bytes) >= 16 and signed_bytes[:4] == b'\xcf\xfa\xed\xfe'
                   and int.from_bytes(signed_bytes[12:16], 'little') == 2)
        if is_exec and (b'\xfa\xde\x71\x71' not in signed_bytes or b'\xfa\xde\x71\x72' not in signed_bytes):
            raise RuntimeError(f'Missing XML/DER entitlements after signing {path}')
    detail = subprocess.run(['codesign', '--display', '--verbose=4', str(path)],
                            check=True, capture_output=True, text=True).stderr
    m = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.MULTILINE)
    if not m:
        raise RuntimeError(f'No CDHash after signing {path}')
    return m.group(1)


def resign_preserving_entitlements(path: Path, fallback_id: str) -> str:
    """Re-sign a Mach-O at 16 KiB pages while preserving its existing entitlements."""
    with tempfile.TemporaryDirectory(prefix='ent-') as td:
        tmp = Path(td)
        raw = path.read_bytes()
        had_ent = b'\xfa\xde\x71\x71' in raw or b'\xfa\xde\x71\x72' in raw
        ent_out = b''
        cs = subprocess.run(
            ['codesign', '-d', '--entitlements', '-', '--xml', str(path)],
            capture_output=True,
        )
        if cs.returncode == 0 and b'<plist' in cs.stdout:
            ent_out = cs.stdout
        elif had_ent:
            # Fallback to extracting the embedded XML entitlements blob directly.
            idx = raw.find(b'\xfa\xde\x71\x71')
            if idx >= 0 and idx + 8 <= len(raw):
                blen = int.from_bytes(raw[idx + 4:idx + 8], 'big')
                if 8 < blen <= len(raw) - idx:
                    cand = raw[idx + 8:idx + blen]
                    if b'<plist' in cand:
                        ent_out = cand
        if had_ent and b'<plist' not in ent_out:
            raise RuntimeError(f'Failed to extract existing entitlements from {path} (codesign rc={cs.returncode})')
        ent_file = None
        if ent_out.strip().startswith(b'<?xml') or b'<plist' in ent_out:
            ent_obj = plistlib.loads(ent_out)
            if isinstance(ent_obj, dict) and ent_obj:
                ent_file = tmp / 'ent.plist'
                ent_file.write_bytes(ent_out)
        # Preserve existing identifier if present.
        ident = fallback_id
        d = subprocess.run(['codesign', '--display', '--verbose=2', str(path)],
                           capture_output=True, text=True).stderr
        im = re.search(r'^Identifier=(.+)$', d, re.MULTILINE)
        if im and im.group(1).strip():
            ident = im.group(1).strip()
        return sign_16k(path, ident, ent_file)


def build_universal(sdk: str, sources: list[Path], out: Path, extra_flags: list[str],
                    install_name: str | None = None, is_dylib: bool = False):
    slices = []
    with tempfile.TemporaryDirectory(prefix='rh-cc-') as td:
        tmp = Path(td)
        for arch in ('arm64', 'arm64e'):
            sl = tmp / f'{out.name}.{arch}'
            cmd = [
                'xcrun', 'clang', '-isysroot', sdk, '-arch', arch,
                '-miphoneos-version-min=15.0', '-O2', '-Wall', '-Wextra', '-Werror',
                *extra_flags,
            ]
            if is_dylib:
                cmd += ['-dynamiclib', '-Wl,-not_for_dyld_shared_cache']
                if install_name:
                    cmd += ['-install_name', install_name]
            cmd += [str(s) for s in sources] + ['-o', str(sl)]
            run(cmd)
            slices.append(sl)
        run(['lipo', '-create', *slices, '-output', out])


def write_tar(src: Path, out: Path, root_prefix: str = ''):
    with tarfile.open(out, 'w', format=tarfile.PAX_FORMAT) as tf:
        for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
            dp = Path(dirpath)
            dirnames.sort()
            filenames.sort()
            for name in [*dirnames, *filenames]:
                p = dp / name
                rel = p.relative_to(src).as_posix()
                arcname = f'{root_prefix}{rel}' if root_prefix else rel
                st = p.lstat()
                ti = tarfile.TarInfo(arcname)
                ti.uid = 0
                ti.gid = 0
                ti.mtime = 0
                if p.is_symlink():
                    ti.type = tarfile.SYMTYPE
                    ti.mode = 0o777
                    ti.linkname = os.readlink(p)
                    tf.addfile(ti)
                elif p.is_dir():
                    ti.type = tarfile.DIRTYPE
                    ti.mode = st.st_mode & 0o7777 or 0o755
                    tf.addfile(ti)
                elif p.is_file():
                    ti.type = tarfile.REGTYPE
                    ti.mode = st.st_mode & 0o7777
                    ti.size = st.st_size
                    with p.open('rb') as fh:
                        tf.addfile(ti, fh)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--liter8', type=Path, required=True)
    parser.add_argument('--relaxinud', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, default=REPO / 'outputs/UniXNU_marble/inputs/roothide')
    parser.add_argument('--out', type=Path, default=REPO / 'outputs/UniXNU_marble/build/roothide')
    parser.add_argument('--jbroot-name', default='')
    args = parser.parse_args()

    jbroot_name = args.jbroot_name or generate_jbroot_name()
    if not re.fullmatch(r'\.jbroot-[0-9A-F]{16}', jbroot_name):
        raise ValueError(f'Invalid jbroot name: {jbroot_name}')

    ellekit_deb = (args.inputs / 'ellekit_1.2-3_iphoneos-arm64e.deb').resolve()
    irisin_deb = (args.inputs / 'wiki.qaq.irisin_5.1.11_iphoneos-arm64e.deb').resolve()
    bootstrap_zst = (args.liter8 / 'device/bootstrap_1900.tar.zst').resolve()
    assert sha256_file(ellekit_deb) == ELLEKIT_SHA256, 'ellekit sha mismatch'
    assert sha256_file(irisin_deb) == IRISIN_SHA256, 'irisin sha mismatch'
    assert bootstrap_zst.is_file(), f'missing {bootstrap_zst}'

    sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
    l8dev = args.liter8 / 'device'
    out = args.out.resolve()
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    # 1. Build pure-C/ObjC RootHide helpers (universal arm64+arm64e, 16 KiB pages).
    helpers = out / 'helpers'
    helpers.mkdir()
    cdhashes = {}
    cdhashes_by_arch = {}

    def sign_record(key: str, path: Path, identifier: str, entitlements: Path | None = None) -> str:
        cdh = sign_16k(path, identifier, entitlements)
        cdhashes[key] = cdh
        cdhashes_by_arch[key] = slice_cdhashes(path)
        return cdh

    l8rh = helpers / 'l8roothide'
    build_universal(sdk, [l8dev / 'roothide/l8roothide.c'], l8rh,
                    ['-std=c99', '-I', str(l8dev / 'common'), '-I', str(l8dev / 'launchdhook')])
    sign_record('l8roothide', l8rh, 'com.liter8.l8roothide', l8dev / 'roothide/l8roothide.entitlements')

    libroot = helpers / 'libroot.dylib'
    build_universal(sdk, [l8dev / 'libroot/libroot.c'], libroot,
                    ['-std=c99', '-I', str(l8dev / 'common')],
                    install_name='@loader_path/.jbroot/usr/lib/libroot.dylib', is_dylib=True)
    sign_record('libroot.dylib', libroot, 'com.liter8.libroot')

    libroothide = helpers / 'libroothide.dylib'
    build_universal(sdk, [REPO / 'package/roothide/libroothide.mm'], libroothide,
                    ['-std=c++17', '-fobjc-arc', '-I', str(l8dev / 'common'),
                     '-framework', 'Foundation', '-lc++'],
                    install_name='@loader_path/.jbroot/usr/lib/libroothide.dylib', is_dylib=True)
    sign_record('libroothide.dylib', libroothide, 'org.unixnu.libroothide')

    rhhooks = helpers / 'l8roothidehooks.dylib'
    build_universal(sdk, [l8dev / 'roothidehooks/l8roothidehooks.m'], rhhooks,
                    ['-fno-objc-arc', '-I', str(l8dev / 'common'), '-I', str(l8dev / 'launchdhook'),
                     '-framework', 'Foundation'],
                    install_name='@rpath/l8roothidehooks.dylib', is_dylib=True)
    sign_record('l8roothidehooks.dylib', rhhooks, 'com.liter8.l8roothidehooks')

    cfprefs = helpers / 'l8cfprefshook.dylib'
    build_universal(sdk, [l8dev / 'cfprefshook/l8cfprefshook.m'], cfprefs,
                    ['-fno-objc-arc', '-I', str(l8dev / 'common'), '-I', str(l8dev / 'launchdhook'),
                     '-framework', 'CoreFoundation', '-lobjc'],
                    install_name='@rpath/l8cfprefshook.dylib', is_dylib=True)
    sign_record('l8cfprefshook.dylib', cfprefs, 'com.liter8.l8cfprefshook')

    # 2. Assemble dual-container RootHide tree in a temp staging dir.
    apps_prefix = '/private/var/containers/Bundle/Application'
    ag_prefix = '/private/var/mobile/Containers/Shared/AppGroup'
    with tempfile.TemporaryDirectory(prefix='rh-stage-') as td:
        stage = Path(td)
        prim = stage / jbroot_name
        sec = stage / 'secondary'
        prim.mkdir()
        sec.mkdir()

        # Extract Procursus 1900 bootstrap (./var/jb/... -> prim/)
        bs_tmp = stage / 'bs'
        bs_tmp.mkdir()
        p1 = subprocess.Popen(['zstd', '-dc', str(bootstrap_zst)], stdout=subprocess.PIPE)
        subprocess.run(['tar', '-xf', '-', '-C', str(bs_tmp)], stdin=p1.stdout, check=True)
        p1.wait()
        assert p1.returncode == 0
        vb = bs_tmp / 'var/jb'
        assert vb.is_dir(), 'bootstrap missing var/jb'
        for item in list(vb.iterdir()):
            shutil.move(str(item), str(prim / item.name))

        # Overlay ElleKit RootHide 1.2-3 and Irisin 5.1.11.
        extract_deb(ellekit_deb, prim)
        extract_deb(irisin_deb, prim)

        # Strip /var/jb/usr/lib from Irisin LC_RPATH and place managed lists from RelaxinUD.
        irisin_app = prim / 'Applications/irisin.app'
        for macho in (irisin_app / 'irisin', prim / 'usr/libexec/irisind',
                      prim / 'usr/libexec/irisin-install', prim / 'usr/bin/irisin-cli'):
            rewrite_var_jb_rpath(macho, is_irisin=True)
        # Also rewrite /var/jb LC_RPATH in all bootstrap Mach-Os and ensure sudo tools
        # resolve @rpath/libsudo_util.0.dylib from @loader_path/.jbroot/usr/libexec/sudo.
        rpath_rewritten = set()
        irisin_framework_machos = set()
        for dirpath, _, filenames in os.walk(prim, followlinks=False):
            dp = Path(dirpath)
            for name in filenames:
                p = dp / name
                if not is_macho(p):
                    continue
                rel = p.relative_to(prim).as_posix()
                if rel.startswith('Applications/irisin.app/Frameworks/'):
                    irisin_framework_machos.add(rel)
                if rewrite_var_jb_rpath(p, is_irisin=False):
                    rpath_rewritten.add(rel)
                ot = subprocess.run(['otool', '-L', str(p)], capture_output=True, text=True).stdout
                if '@rpath/libsudo_util.0.dylib' in ot:
                    orl = subprocess.run(['otool', '-l', str(p)], capture_output=True, text=True).stdout
                    sudo_rpath = '@loader_path' if rel.startswith('usr/libexec/sudo/') else '@loader_path/.jbroot/usr/libexec/sudo'
                    if sudo_rpath not in orl:
                        r = subprocess.run(['install_name_tool', '-add_rpath', sudo_rpath, str(p)],
                                           check=False, capture_output=True)
                        if r.returncode == 0:
                            rpath_rewritten.add(rel)
        # Rewrite rootless /usr/local/lib IDs/loads/rpaths (libellekit, libinjector,
        # MobileSafety) to @loader_path/.jbroot/usr/lib before re-signing.
        rootless_rewritten = rewrite_rootless_install_names(prim)
        # MobileSafety.dylib is ElleKit's safemode UI lib whose LC_ID_DYLIB was
        # /usr/local/lib/libsafemode-ui.dylib; expose that name via a symlink.
        safe_ui = prim / 'usr/lib/libsafemode-ui.dylib'
        if (prim / 'usr/lib/ellekit/MobileSafety.dylib').is_file() and not safe_ui.exists():
            os.symlink('ellekit/MobileSafety.dylib', safe_ui)
        # Verify no /var/jb LC_RPATH remains anywhere.
        leftover_rpaths = []
        for dirpath, _, filenames in os.walk(prim, followlinks=False):
            dp = Path(dirpath)
            for name in filenames:
                p = dp / name
                if is_macho(p):
                    ot = subprocess.run(['otool', '-l', str(p)], capture_output=True, text=True).stdout
                    if re.search(r'path /var/jb', ot):
                        leftover_rpaths.append(p.relative_to(prim).as_posix())
        if leftover_rpaths:
            raise RuntimeError(f'Leftover /var/jb LC_RPATH in: {leftover_rpaths[:10]}')
        rlx_res = args.relaxinud / 'Relaxin/Resources'
        for src_name, dst_name in (
            ('irisin-default-list-managed.plist', 'default-list-managed.plist'),
            ('irisin-bootstrap-list-managed.plist', 'bootstrap-list-managed.plist'),
        ):
            src = rlx_res / src_name
            if src.is_file():
                shutil.copyfile(src, irisin_app / dst_name)

        # Rewrite /var/jb/ paths across non-irisind LaunchDaemon plists to active randomized jbroot.
        daemons_dir = prim / 'Library/LaunchDaemons'
        if daemons_dir.is_dir():
            for plist_path in sorted(daemons_dir.glob('*.plist')):
                if plist_path.is_symlink() or not plist_path.is_file() or plist_path.name == 'wiki.qaq.irisind.plist':
                    continue
                plist_data = plistlib.loads(plist_path.read_bytes())
                changed_plist = False
                if 'ProgramArguments' in plist_data and isinstance(plist_data['ProgramArguments'], list):
                    new_args = [
                        a.replace('/var/jb/', f'{apps_prefix}/{jbroot_name}/')
                        if isinstance(a, str) and a.startswith('/var/jb/') else a
                        for a in plist_data['ProgramArguments']
                    ]
                    if new_args != plist_data['ProgramArguments']:
                        plist_data['ProgramArguments'] = new_args
                        changed_plist = True
                if isinstance(plist_data.get('Program'), str) and plist_data['Program'].startswith('/var/jb/'):
                    plist_data['Program'] = plist_data['Program'].replace('/var/jb/', f'{apps_prefix}/{jbroot_name}/', 1)
                    changed_plist = True
                if changed_plist:
                    plist_path.write_bytes(plistlib.dumps(plist_data))
        # Patch Irisin LaunchDaemon plist to the stable jbroot symlink path and
        # emit an OS-launchd staging copy outside the container tar.
        irisin_plist = prim / 'Library/LaunchDaemons/wiki.qaq.irisind.plist'
        plist_data = plistlib.loads(irisin_plist.read_bytes())
        plist_data = rewrite_irisind_plist(plist_data, jbroot_name)
        plist_bytes = plistlib.dumps(plist_data)
        irisin_plist.write_bytes(plist_bytes)
        irisind_plist_staging = out / 'wiki.qaq.irisind.plist'
        irisind_plist_staging.write_bytes(plist_bytes)

        # Install libroot, roothidehooks, cfprefshook + filter plists + markers.
        (prim / 'usr/lib/TweakInject').mkdir(parents=True, exist_ok=True)
        shutil.copy2(libroot, prim / 'usr/lib/libroot.dylib')
        shutil.copy2(libroothide, prim / 'usr/lib/libroothide.dylib')
        shutil.copy2(rhhooks, prim / 'usr/lib/TweakInject/l8roothidehooks.dylib')
        shutil.copy2(l8dev / 'roothidehooks/l8roothidehooks.plist',
                     prim / 'usr/lib/TweakInject/l8roothidehooks.plist')
        shutil.copy2(cfprefs, prim / 'usr/lib/TweakInject/l8cfprefshook.dylib')
        shutil.copy2(l8dev / 'cfprefshook/l8cfprefshook.plist',
                     prim / 'usr/lib/TweakInject/l8cfprefshook.plist')
        (prim / '.liter8-roothide-hooks').write_bytes(b'')
        (prim / '.liter8-roothide-hooks').chmod(0o644)
        (prim / '.liter8-cfprefsd-hook').write_bytes(b'')
        (prim / '.liter8-cfprefsd-hook').chmod(0o644)
        (prim / ROOTHIDE_MARKER).write_bytes(b'')
        (prim / ROOTHIDE_MARKER).chmod(ROOTHIDE_MARKER_MODE)

        # Install non-SSH tweaksign scripts (do NOT install any Liter8 SSH tooling).
        tdir = prim / 'usr/libexec/liter8'
        tdir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(l8dev / 'tweaksign/roothide-fixlinks.sh', tdir / 'roothide-fixlinks')
        shutil.copy2(l8dev / 'tweaksign/tweaksign.sh', tdir / 'tweaksign')
        (tdir / 'roothide-fixlinks').chmod(0o755)
        (tdir / 'tweaksign').chmod(0o755)

        # Move primary var/ into secondary AppGroup container & wire dual-container symlinks.
        sec_var = sec / 'var'
        if (prim / 'var').exists() and not (prim / 'var').is_symlink():
            shutil.move(str(prim / 'var'), str(sec_var))
        else:
            sec_var.mkdir(parents=True, exist_ok=True)
        (sec_var / 'mobile/Library/RootHide').mkdir(parents=True, exist_ok=True)
        (sec_var / 'mobile/Documents/wiki.qaq.irisin').mkdir(parents=True, exist_ok=True)
        (prim / 'private').mkdir(parents=True, exist_ok=True)
        if (prim / 'private/var').exists() or (prim / 'private/var').is_symlink():
            (prim / 'private/var').unlink()
        os.symlink(f'{ag_prefix}/{jbroot_name}/var', prim / 'private/var')
        if (prim / 'var').exists() or (prim / 'var').is_symlink():
            (prim / 'var').unlink()
        os.symlink('private/var', prim / 'var')
        os.symlink(f'{apps_prefix}/{jbroot_name}', sec / '.jbroot')

        # Re-sign ElleKit + Irisin + any rpath-rewritten Mach-Os at 16 KiB pages
        # BEFORE creating irisin.app/.jbroot (codesign --verify rejects symlinks escaping .app).
        if (irisin_app / '.jbroot').is_symlink():
            (irisin_app / '.jbroot').unlink()
        signed_count = 0
        to_sign = sorted(rpath_rewritten | irisin_framework_machos | rootless_rewritten | {
            'usr/lib/libellekit.dylib',
            'usr/lib/ellekit/libinjector.dylib',
            'usr/lib/ellekit/MobileSafety.dylib',
            'Applications/irisin.app/irisin',
            'usr/libexec/irisind',
            'usr/libexec/irisin-install',
            'usr/bin/irisin-cli',
        })
        for rel in to_sign:
            p = prim / rel
            if is_macho(p):
                cdhashes[rel] = resign_preserving_entitlements(p, f'org.roothide.{p.name}')
                cdhashes_by_arch[rel] = slice_cdhashes(p)
                signed_count += 1

        # Ensure Irisin app has its relative .jbroot link, then normalize & verify links.
        irisin_jbl = irisin_app / '.jbroot'
        if irisin_jbl.exists() or irisin_jbl.is_symlink():
            irisin_jbl.unlink()
        os.symlink('../../.jbroot', irisin_jbl)

        # Relocate rootless /var/jb/* symlinks from bootstrap_1900.tar.zst into
        # jbroot-relative paths (primary) or randomized primary container paths (secondary).
        for root_dir, is_secondary in ((prim, False), (sec, True)):
            for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
                dp = Path(dirpath)
                for name in [*dirnames, *filenames]:
                    p = dp / name
                    if not p.is_symlink():
                        continue
                    target = os.readlink(p)
                    for pfx in ('/private/var/jb/', '/var/jb/'):
                        if target.startswith(pfx):
                            suffix = target[len(pfx):]
                            rel_target = (f'{apps_prefix}/{jbroot_name}/{suffix}'
                                          if is_secondary else '/' + suffix)
                            p.unlink()
                            os.symlink(rel_target, p)
                            break

        # Run Liter8's roothide_fixlinks.py on the primary container.
        run(['python3', str(l8dev / 'roothide_fixlinks.py'), str(prim)])
        run(['python3', str(l8dev / 'roothide_fixlinks.py'), '--check', str(prim)])

        # Fail closed if any rootless /var/jb symlink leaked into either container.
        leaked_links = []
        for root_dir in (prim, sec):
            for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
                dp = Path(dirpath)
                for name in [*dirnames, *filenames]:
                    p = dp / name
                    if p.is_symlink():
                        target = os.readlink(p)
                        if target == '/var/jb' or target.startswith('/var/jb/') or \
                           target == '/private/var/jb' or target.startswith('/private/var/jb/'):
                            leaked_links.append(f'{p.relative_to(root_dir)} -> {target}')
        if leaked_links:
            raise RuntimeError(f'Leftover rootless symlinks in jbroot: {leaked_links[:10]}')

        # Fail closed if any Mach-O still references /usr/local/lib or /var/jb.
        verify_no_rootless_install_names(prim)

        # Archive primary & secondary containers.
        prim_tar = out / 'jbroot-primary.tar'
        sec_tar = out / 'jbroot-secondary.tar'
        write_tar(prim, prim_tar, root_prefix=f'{jbroot_name}/')
        write_tar(sec, sec_tar, root_prefix=f'{jbroot_name}/')

    manifest = {
        'jbroot_name': jbroot_name,
        'primary_target': apps_prefix,
        'secondary_target': ag_prefix,
        'primary_tar': str(prim_tar),
        'primary_tar_bytes': prim_tar.stat().st_size,
        'primary_tar_sha256': sha256_file(prim_tar),
        'secondary_tar': str(sec_tar),
        'secondary_tar_bytes': sec_tar.stat().st_size,
        'secondary_tar_sha256': sha256_file(sec_tar),
        'page_size': PAGE_SIZE,
        'resigned_payload_machos': signed_count,
        'cdhashes': cdhashes,
        'cdhashes_by_arch': cdhashes_by_arch,
        'marker': {'path': ROOTHIDE_MARKER, 'mode': '0600', 'uid': 0, 'gid': 0},
        'stable_jbroot': STABLE_JBROOT,
        'stable_irisind': STABLE_IRISIND,
        'irisind_plist_staging': str(irisind_plist_staging),
        'ssh_scripts_included': False,
        'package_manager': 'wiki.qaq.irisin 5.1.11',
    }
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
    print(json.dumps(manifest, indent=2))


if __name__ == '__main__':
    main()
