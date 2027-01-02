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
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PAGE_SIZE = 16384
ELLEKIT_SHA256 = '741d3ffd332290c12b06a28f12e79443132203876d5539c7dd92ad18ab6a14d3'
IRISIN_SHA256 = 'fc2ab90a57c713dae973bad016fd172b03c3637b37f3f70c309aefad24451740'
ROOTHIDE_MANAGER_SHA256 = '51c2b92260921908bd281bc06285196a2ae73e4d51258fe5f2db10dd5d21dca7'
ROOTHIDE_BOOTSTRAP_URL = 'https://stripe.owngoal.dev/bootstraps/1900/bootstrap-iphoneos-arm64e.tar.zst'
ROOTHIDE_BOOTSTRAP_SHA256 = '217da066280cd2d0d1350fb4aeeea1e117f195e25ef8bf6154c4c20f03febe24'
ROOTHIDE_REQUIRED = (
    '.jbroot',
    'etc/master.passwd',
    'etc/passwd',
    'etc/group',
    'usr/bin/sudo',
    'usr/lib/libiosexec.1.dylib',
    'usr/lib/libroothide.dylib',
    'usr/lib/libvroot.dylib',
    'usr/lib/libvrootapi.dylib',
    'usr/lib/roothideinit.dylib',
    'usr/lib/libxo.0.dylib',
    'usr/sbin/pwd_mkdb',
)
PASSWD_DB_HELPER = r'''#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <fcntl.h>
#include <db.h>

static int put_entry(DB *db, const char *name, const char *passwd, int32_t uid, int32_t gid,
                     int64_t change, const char *cls, const char *gecos, const char *dir,
                     const char *shell, int64_t expire, uint32_t num) {
    char key1[256], key3[5], key2[5];
    size_t nl = strlen(name), pl = strlen(passwd), cl = strlen(cls), gl = strlen(gecos),
           dl = strlen(dir), sl = strlen(shell);
    size_t vlen = nl + 1 + pl + 1 + 4 + 4 + 8 + cl + 1 + gl + 1 + dl + 1 + sl + 1 + 8 + 4;
    unsigned char *val = calloc(1, vlen);
    if (!val) return -1;
    unsigned char *p = val;
    memcpy(p, name, nl + 1); p += nl + 1;
    memcpy(p, passwd, pl + 1); p += pl + 1;
    memcpy(p, &uid, 4); p += 4;
    memcpy(p, &gid, 4); p += 4;
    memcpy(p, &change, 8); p += 8;
    memcpy(p, cls, cl + 1); p += cl + 1;
    memcpy(p, gecos, gl + 1); p += gl + 1;
    memcpy(p, dir, dl + 1); p += dl + 1;
    memcpy(p, shell, sl + 1); p += sl + 1;
    memcpy(p, &expire, 8); p += 8;
    uint32_t flags = 0;
    memcpy(p, &flags, 4); p += 4;
    if ((size_t)(p - val) != vlen) { fprintf(stderr, "vlen mismatch\n"); return -1; }
    DBT k, d;
    memset(&k, 0, sizeof(k)); memset(&d, 0, sizeof(d));
    d.data = val; d.size = vlen;
    key1[0] = '1';
    if (nl > 254) nl = 254;
    memcpy(key1 + 1, name, nl);
    k.data = key1; k.size = 1 + nl;
    if (db->put(db, &k, &d, 0) != 0) { fprintf(stderr, "put name failed %s\n", name); return -1; }
    key3[0] = '3'; memcpy(key3 + 1, &uid, 4);
    k.data = key3; k.size = 5;
    if (db->put(db, &k, &d, 0) != 0) { fprintf(stderr, "put uid failed %s\n", name); return -1; }
    key2[0] = '2'; memcpy(key2 + 1, &num, 4);
    k.data = key2; k.size = 5;
    if (db->put(db, &k, &d, 0) != 0) { fprintf(stderr, "put num failed %s\n", name); return -1; }
    free(val);
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 4) { fprintf(stderr, "usage: %s master.passwd pwd.db spwd.db\n", argv[0]); return 2; }
    FILE *f = fopen(argv[1], "r");
    if (!f) { perror("fopen"); return 1; }
    DB *pdb = dbopen(argv[2], O_CREAT|O_TRUNC|O_RDWR, 0644, DB_HASH, NULL);
    DB *sdb = dbopen(argv[3], O_CREAT|O_TRUNC|O_RDWR, 0600, DB_HASH, NULL);
    if (!pdb || !sdb) { perror("dbopen"); return 1; }
    char line[4096]; uint32_t num = 0; int rc = 0;
    while (fgets(line, sizeof(line), f)) {
        char *nl = strchr(line, '\n'); if (nl) *nl = '\0';
        if (!line[0] || line[0] == '#') continue;
        char *fields[10]; int nf = 0; char *p = line;
        while (nf < 10) { fields[nf++] = p; char *c = strchr(p, ':'); if (!c) break; *c = '\0'; p = c + 1; }
        if (nf < 10) { fprintf(stderr, "bad line: %s\n", line); rc = 1; break; }
        int32_t uid = (int32_t)strtol(fields[2], NULL, 10);
        int32_t gid = (int32_t)strtol(fields[3], NULL, 10);
        int64_t change = strtoll(fields[5], NULL, 10);
        int64_t expire = strtoll(fields[6], NULL, 10);
        const char *passwd = fields[1];
        ++num;
        if (put_entry(pdb, fields[0], "*", uid, gid, change, fields[4], fields[7], fields[8], fields[9], expire, num) != 0 ||
            put_entry(sdb, fields[0], passwd, uid, gid, change, fields[4], fields[7], fields[8], fields[9], expire, num) != 0) { rc = 1; break; }
    }
    fclose(f);
    if (pdb->close(pdb) != 0 || sdb->close(sdb) != 0) { fprintf(stderr, "close failed\n"); rc = 1; }
    return rc;
}
'''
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


def download_bootstrap(dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + '.part')
    tmp.unlink(missing_ok=True)
    try:
        req = urllib.request.Request(ROOTHIDE_BOOTSTRAP_URL,
                                     headers={'User-Agent': 'UniXNU-marble/1.0'})
        with urllib.request.urlopen(req, timeout=120) as resp, tmp.open('wb') as fh:
            shutil.copyfileobj(resp, fh)
    except (OSError, urllib.error.URLError):
        tmp.unlink(missing_ok=True)
        subprocess.run(['curl', '-fsSL', '--retry', '3', '-o', str(tmp),
                        ROOTHIDE_BOOTSTRAP_URL], check=True)
    actual = sha256_file(tmp)
    if actual != ROOTHIDE_BOOTSTRAP_SHA256:
        tmp.unlink(missing_ok=True)
        raise SystemExit(f'RootHide bootstrap SHA-256 mismatch: {actual} != {ROOTHIDE_BOOTSTRAP_SHA256}')
    tmp.replace(dest)
    return dest


def resolve_bootstrap(args, out: Path) -> Path:
    candidates = []
    if args.bootstrap:
        candidates.append(Path(args.bootstrap))
    env = os.environ.get('MARBLE_ROOTHIDE_BOOTSTRAP')
    if env:
        candidates.append(Path(env))
    candidates.extend([
        args.inputs / 'bootstrap_roothide_1900.tar.zst',
        args.liter8 / 'device/bootstrap_roothide_1900.tar.zst',
    ])
    for cand in candidates:
        if cand.is_file():
            actual = sha256_file(cand)
            if actual != ROOTHIDE_BOOTSTRAP_SHA256:
                raise SystemExit(f'RootHide bootstrap SHA-256 mismatch for {cand}: {actual} '
                                 f'!= {ROOTHIDE_BOOTSTRAP_SHA256}')
            return cand.resolve()
    print(f'Downloading RootHide bootstrap {ROOTHIDE_BOOTSTRAP_URL}', flush=True)
    return download_bootstrap(out / 'bootstrap_roothide_1900.tar.zst')


def normalize_passwd_files(prim: Path) -> None:
    replacements = {'4294967294': '-2', '4294967295': '-1'}
    for rel in ('etc/master.passwd', 'etc/passwd', 'etc/group'):
        path = prim / rel
        if not path.is_file() or path.is_symlink():
            raise RuntimeError(f'missing passwd database file: {rel}')
        out_lines = []
        for line in path.read_text().splitlines(keepends=True):
            ending = '\n' if line.endswith('\n') else ''
            body = line[:-1] if ending else line
            if not body or body.startswith('#'):
                out_lines.append(line)
                continue
            fields = body.split(':')
            out_lines.append(':'.join(replacements.get(f, f) for f in fields) + ending)
        path.write_text(''.join(out_lines))
    master = (prim / 'etc/master.passwd').read_text()
    for user in ('root', 'mobile'):
        if not re.search(rf'^{user}:', master, re.M):
            raise RuntimeError(f'master.passwd missing {user}')


def generate_passwd_dbs(prim: Path) -> None:
    master = prim / 'etc/master.passwd'
    pwd_db = prim / 'etc/pwd.db'
    spwd_db = prim / 'etc/spwd.db'
    for path in (pwd_db, spwd_db):
        path.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix='rh-pwdb-') as td:
        tmp = Path(td)
        source = tmp / 'mkpasswddb.c'
        source.write_text(PASSWD_DB_HELPER)
        exe = tmp / 'mkpasswddb'
        run(['xcrun', '--sdk', 'macosx', 'clang', '-O2', '-Wall', '-Wextra', '-Werror',
             source, '-o', exe])
        run([exe, master, pwd_db, spwd_db])
    pwd_db.chmod(0o644)
    spwd_db.chmod(0o600)
    for path in (pwd_db, spwd_db):
        if not path.is_file() or path.stat().st_size == 0:
            raise RuntimeError(f'failed to generate {path}')


def rewrite_irisin_app_jbroot_refs(prim: Path, irisin_app: Path) -> None:
    for dirpath, _, filenames in os.walk(irisin_app, followlinks=False):
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if not is_macho(path):
                continue
            depth = len(path.parent.relative_to(prim).parts)
            up = '/'.join(['..'] * depth)
            for kind, old in macho_load_command_paths(path):
                if old == '@loader_path/.jbroot':
                    new = '@loader_path/' + up
                elif old.startswith('@loader_path/.jbroot/'):
                    new = '@loader_path/' + up + '/' + old[len('@loader_path/.jbroot/'):]
                else:
                    continue
                if kind == 'id':
                    cmd = ['install_name_tool', '-id', new, str(path)]
                elif kind == 'load':
                    cmd = ['install_name_tool', '-change', old, new, str(path)]
                else:
                    cmd = ['install_name_tool', '-rpath', old, new, str(path)]
                result = subprocess.run(cmd, capture_output=True, text=True)
                if result.returncode != 0:
                    raise RuntimeError(f'install_name_tool failed on {path} ({old}): {result.stderr.strip()}')
    leftovers = []
    for dirpath, _, filenames in os.walk(irisin_app, followlinks=False):
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if not is_macho(path):
                continue
            for kind, old in macho_load_command_paths(path):
                if old == '@loader_path/.jbroot' or old.startswith('@loader_path/.jbroot/'):
                    leftovers.append(f'{path.relative_to(prim)} {kind}={old}')
    if leftovers:
        raise RuntimeError(f'Irisin still references .jbroot symlink: {leftovers[:5]}')


def remove_irisin_jbroot_links(irisin_app: Path) -> int:
    removed = 0
    for dirpath, dirnames, filenames in os.walk(irisin_app, followlinks=False):
        dp = Path(dirpath)
        for name in [*dirnames, *filenames]:
            path = dp / name
            if name == '.jbroot' and path.is_symlink():
                path.unlink()
                removed += 1
    return removed


def sign_bundle_16k(app: Path) -> str:
    run(['codesign', '--force', '--sign', '-', '--pagesize', str(PAGE_SIZE),
         '--digest-algorithm', 'sha256', '--preserve-metadata=identifier,entitlements',
         '--generate-entitlement-der', str(app)])
    run(['codesign', '--verify', '--strict', '--deep', str(app)])
    detail = subprocess.run(['codesign', '--display', '--verbose=4', str(app)],
                            check=True, capture_output=True, text=True).stderr
    if not re.search(rf'^Page size={PAGE_SIZE}$', detail, re.MULTILINE):
        raise RuntimeError(f'Bundle signature page size is not {PAGE_SIZE}: {app}')
    match = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.MULTILINE)
    if not match:
        raise RuntimeError(f'No bundle CDHash after signing {app}')
    return match.group(1)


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
    parser.add_argument('--bootstrap', type=Path, help='RootHide bootstrap archive (default: inputs/liter8/cached download)')
    args = parser.parse_args()

    jbroot_name = args.jbroot_name or generate_jbroot_name()
    if not re.fullmatch(r'\.jbroot-[0-9A-F]{16}', jbroot_name):
        raise ValueError(f'Invalid jbroot name: {jbroot_name}')

    ellekit_deb = (args.inputs / 'ellekit_1.2-3_iphoneos-arm64e.deb').resolve()
    irisin_deb = (args.inputs / 'wiki.qaq.irisin_5.1.11_iphoneos-arm64e.deb').resolve()
    manager_deb = (args.inputs / 'roothideapp.deb').resolve()
    assert sha256_file(ellekit_deb) == ELLEKIT_SHA256, 'ellekit sha mismatch'
    assert sha256_file(irisin_deb) == IRISIN_SHA256, 'irisin sha mismatch'
    if manager_deb.is_file():
        assert sha256_file(manager_deb) == ROOTHIDE_MANAGER_SHA256, 'roothide manager sha mismatch'
    else:
        manager_deb = None

    out = args.out.resolve()
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    bootstrap_zst = resolve_bootstrap(args, out)
    sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
    l8dev = args.liter8 / 'device'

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

        # Extract the RootHide (own-goal stripe 1900) bootstrap; it is root-relative,
        # ships libvroot/libvrootapi/libiosexec/real libroothide, and has no /var/jb prefix.
        p1 = subprocess.Popen(['zstd', '-dc', str(bootstrap_zst)], stdout=subprocess.PIPE)
        subprocess.run(['tar', '-xf', '-', '-C', str(prim)], stdin=p1.stdout, check=True)
        p1.wait()
        assert p1.returncode == 0
        missing_bootstrap = [rel for rel in ROOTHIDE_REQUIRED
                             if not (prim / rel).exists() and not (prim / rel).is_symlink()]
        if missing_bootstrap:
            raise RuntimeError(f'RootHide bootstrap missing required paths: {missing_bootstrap}')

        # Overlay ElleKit RootHide 1.2-3, Irisin 5.1.11, and optional RootHide Manager 1.4.0.
        extract_deb(ellekit_deb, prim)
        extract_deb(irisin_deb, prim)
        manager_app = prim / 'Applications/RootHide.app'
        if manager_deb is not None:
            extract_deb(manager_deb, prim)
        normalize_passwd_files(prim)
        generate_passwd_dbs(prim)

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
                def map_daemon_path(value):
                    if not isinstance(value, str):
                        return value
                    for pfx in ('/private/var/jb/', '/var/jb/'):
                        if value.startswith(pfx):
                            return f'{apps_prefix}/{jbroot_name}/' + value[len(pfx):]
                    for pfx in ('/usr/', '/bin/', '/sbin/'):
                        if value.startswith(pfx):
                            return f'{apps_prefix}/{jbroot_name}{value}'
                    return value
                if 'ProgramArguments' in plist_data and isinstance(plist_data['ProgramArguments'], list):
                    new_args = [map_daemon_path(a) for a in plist_data['ProgramArguments']]
                    if new_args != plist_data['ProgramArguments']:
                        plist_data['ProgramArguments'] = new_args
                        changed_plist = True
                if isinstance(plist_data.get('Program'), str):
                    new_program = map_daemon_path(plist_data['Program'])
                    if new_program != plist_data['Program']:
                        plist_data['Program'] = new_program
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

        # Relocate rootless /var/jb/* symlinks from the bootstrap into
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
                            target = rel_target
                            break
                    # Collapse duplicate slashes in relative symlink targets
                    # (e.g. upstream liblzma.5.dylib -> ..//local/lib/liblzma.5.dylib).
                    if not target.startswith('/') and '//' in target:
                        clean = re.sub(r'/+', '/', target)
                        p.unlink()
                        os.symlink(clean, p)

        # Run Liter8's roothide_fixlinks.py on the primary container (normalizes
        # internal symlinks and synthesizes .jbroot links for Mach-O directories).
        run(['python3', str(l8dev / 'roothide_fixlinks.py'), str(prim)])
        run(['python3', str(l8dev / 'roothide_fixlinks.py'), '--check', str(prim)])

        # Irisin.app is a signed bundle: a .jbroot symlink escaping the bundle
        # invalidates its resource seal. Rewrite its @loader_path/.jbroot refs to
        # direct relative paths, drop the synthesized links inside the app, and
        # re-seal the bundle after signing every Mach-O at 16 KiB pages.
        rewrite_irisin_app_jbroot_refs(prim, irisin_app)
        remove_irisin_jbroot_links(irisin_app)
        has_manager_app = manager_deb is not None and manager_app.is_dir()
        if has_manager_app:
            rewrite_irisin_app_jbroot_refs(prim, manager_app)
            remove_irisin_jbroot_links(manager_app)

        # Re-sign every payload Mach-O at 16 KiB pages (RootHide bootstrap binaries
        # are 4 KiB-signed upstream; codesign metadata is otherwise stale after rpath rewrites).
        machos = []
        for dirpath, _, filenames in os.walk(prim, followlinks=False):
            dp = Path(dirpath)
            for name in filenames:
                p = dp / name
                if is_macho(p):
                    machos.append(p)
        signed_count = 0
        for p in sorted(machos):
            rel = p.relative_to(prim).as_posix()
            cdhashes[rel] = resign_preserving_entitlements(p, f'org.roothide.{p.name}')
            cdhashes_by_arch[rel] = slice_cdhashes(p)
            signed_count += 1

        bundle_cdh = sign_bundle_16k(irisin_app)
        iris_exe = irisin_app / 'irisin'
        iris_arch = slice_cdhashes(iris_exe)
        cdhashes['Applications/irisin.app'] = bundle_cdh
        cdhashes['Applications/irisin.app/irisin'] = next(iter(iris_arch.values()))
        cdhashes_by_arch['Applications/irisin.app/irisin'] = iris_arch
        if has_manager_app:
            mgr_bundle_cdh = sign_bundle_16k(manager_app)
            mgr_exe = manager_app / 'RootHide'
            mgr_arch = slice_cdhashes(mgr_exe)
            cdhashes['Applications/RootHide.app'] = mgr_bundle_cdh
            cdhashes['Applications/RootHide.app/RootHide'] = next(iter(mgr_arch.values()))
            cdhashes_by_arch['Applications/RootHide.app/RootHide'] = mgr_arch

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
