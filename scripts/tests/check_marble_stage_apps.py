#!/usr/bin/env python3
"""Host ASan/UBSan tests for package/marble_stage_apps.c tar extraction and safety checks."""
import io
import os
import subprocess
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / 'package/marble_stage_apps.c'


def make_tar(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w', format=tarfile.PAX_FORMAT) as tf:
        for entry in entries:
            kind = entry[0]
            name = entry[1]
            ti = tarfile.TarInfo(name=name)
            ti.mode = 0o755 if kind == 'dir' else 0o644
            if kind == 'dir':
                ti.type = tarfile.DIRTYPE
                tf.addfile(ti)
            elif kind == 'file':
                data = entry[2]
                ti.type = tarfile.REGTYPE
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            elif kind == 'link':
                ti.type = tarfile.LNKTYPE
                ti.linkname = entry[2]
                tf.addfile(ti)
            elif kind == 'symlink':
                ti.type = tarfile.SYMTYPE
                ti.linkname = entry[2]
                tf.addfile(ti)
    return buf.getvalue()


def main():
    with tempfile.TemporaryDirectory(prefix='stage-apps-test-') as td:
        tmp = Path(td)
        exe = tmp / 'marble-stage-apps'
        subprocess.run([
            'clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
            '-fsanitize=address,undefined', str(SRC), '-o', str(exe),
        ], check=True)

        # 1. Regular files, dirs, and valid in-root hardlink + verify + remove.
        good = tmp / 'good'
        payload = make_tar([
            ('dir', 'App.app'),
            ('file', 'App.app/Info.plist', b'plist-data'),
            ('link', 'App.app/CodeResources', 'App.app/Info.plist'),
        ])
        r = subprocess.run([str(exe), '--root', str(good), '--no-chown'],
                           input=payload, capture_output=True, check=True)
        assert b'EXTRACTED dirs=1 files=2 links=0 bytes=10' in r.stdout, r.stdout
        src_stat = os.stat(good / 'App.app/Info.plist')
        lnk_stat = os.stat(good / 'App.app/CodeResources')
        assert src_stat.st_ino == lnk_stat.st_ino and src_stat.st_nlink == 2, 'expected true hardlink'
        assert (good / 'App.app/CodeResources').read_bytes() == b'plist-data'
        vr = subprocess.run([str(exe), '--root', str(good), '--no-chown', '--verify'],
                            capture_output=True, check=True)
        assert b'VERIFY dirs=2 files=2 bytes=20 xattrs=0 other=0' in vr.stdout, vr.stdout
        rr = subprocess.run([str(exe), '--root', str(good), '--no-chown', '--remove'],
                            capture_output=True, check=True)
        assert b'REMOVED children' in rr.stdout and not any(good.iterdir())

        # 2. Reject path traversal, absolute hardlink target, symlink target, missing target.
        for label, bad_entries in [
            ('traversal-path', [('file', '../escape', b'x')]),
            ('traversal-hardlink', [('file', 'a', b'x'), ('link', 'b', '../a')]),
            ('abs-hardlink', [('file', 'a', b'x'), ('link', 'b', '/etc/passwd')]),
            ('missing-hardlink', [('link', 'b', 'does-not-exist')]),
            ('dir-hardlink', [('dir', 'd'), ('link', 'b', 'd')]),
            ('symlink-denied', [('symlink', 's', 'a')]),
        ]:
            dst = tmp / label
            res = subprocess.run([str(exe), '--root', str(dst), '--no-chown'],
                                 input=make_tar(bad_entries), capture_output=True)
            assert res.returncode != 0, f'{label} unexpectedly passed: {res.stdout}'

        # 3. Allow symlink when --allow-symlinks is passed, then reject hardlink to symlink.
        sym = tmp / 'sym'
        res = subprocess.run([str(exe), '--root', str(sym), '--no-chown', '--allow-symlinks'],
                             input=make_tar([('file', 'a', b'ok'), ('symlink', 's', 'a'), ('link', 'h', 's')]),
                             capture_output=True)
        assert res.returncode != 0 and b'invalid hardlink target' in res.stderr, res.stderr

        # 4. Valid RootHide-style symlinks: relative in-root and expected absolute roots.
        rh = tmp / 'rh'
        jb = '.jbroot-2B41EA74649BD4DF'
        rh_entries = [
            ('dir', jb),
            ('dir', f'{jb}/Applications/irisin.app'),
            ('dir', f'{jb}/bin'),
            ('dir', f'{jb}/usr/bin'),
            ('dir', f'{jb}/private'),
            ('file', f'{jb}/usr/bin/bash', b'bin'),
            ('symlink', f'{jb}/.jbroot', '.'),
            ('symlink', f'{jb}/Applications/irisin.app/.jbroot', '../../.jbroot'),
            ('symlink', f'{jb}/bin/bash', '../usr/bin/bash'),
            ('symlink', f'{jb}/bin/sh', '../usr/bin/bash'),
            ('symlink', f'{jb}/etc/localtime', '/var/db/timezone/localtime'),
            ('symlink', f'{jb}/private/var',
             '/private/var/mobile/Containers/Shared/AppGroup/.jbroot-2B41EA74649BD4DF/var'),
            ('symlink', f'{jb}/var/lib/dpkg', '/var/jb/Library/dpkg'),
            ('symlink', f'{jb}/dev', '/dev'),
            ('symlink', f'{jb}/rootfs', '/'),
            ('symlink', f'{jb}/System/Library/CoreServices/SystemVersion.plist',
             '/System/Library/CoreServices/SystemVersion.plist'),
            ('symlink', f'{jb}/bin/df', '/bin/df'),
            ('symlink', f'{jb}/etc/hosts', '/etc/hosts'),
            ('symlink', f'{jb}/etc/hosts.equiv', '/etc/hosts.equiv'),
            ('symlink', f'{jb}/private/preboot', '/private/preboot'),
            ('symlink', f'{jb}/sbin/mount', '/sbin/mount'),
            ('symlink', f'{jb}/usr/share/zoneinfo', '/usr/share/zoneinfo'),
            ('symlink', f'{jb}/usr/share/misc/trace.codes', '/usr/share/misc/trace.codes'),
            ('symlink', f'{jb}/var/db/timezone', '/var/db/timezone'),
            ('symlink', f'{jb}/var/run/utmpx', '/var/run/utmpx'),
        ]
        res = subprocess.run([str(exe), '--root', str(rh), '--no-chown', '--allow-symlinks'],
                             input=make_tar(rh_entries), capture_output=True)
        assert res.returncode == 0, res.stderr
        assert os.readlink(rh / jb / 'Applications/irisin.app/.jbroot') == '../../.jbroot'
        assert os.readlink(rh / jb / 'etc/localtime') == '/var/db/timezone/localtime'

        # 5. Reject escaping relative targets and suspicious absolute targets.
        for label, entries in [
            ('rel-escape', [('dir', 'd'), ('symlink', 'd/s', '../../../escape')]),
            ('rel-escape-deep', [('dir', 'd/e'), ('symlink', 'd/e/s', '../../../x')]),
            ('rel-double-slash', [('dir', 'usr/lib'), ('symlink', 'usr/lib/l', '..//local/lib/l')]),
            ('abs-etc', [('symlink', 's', '/etc/passwd')]),
            ('abs-system-other', [('symlink', 's', '/System/Library/CoreServices/Other.plist')]),
            ('abs-dotdot', [('symlink', 's', '/private/var/../etc/passwd')]),
            ('abs-dot', [('symlink', 's', '/var/jb/./x')]),
            ('abs-double-slash', [('symlink', 's', '//var/jb/x')]),
            ('abs-outside', [('symlink', 's', '/private/var/../../etc/passwd')]),
            ('abs-escape', [('symlink', 's', '/private/var/x/../../etc/passwd')]),
            ('abs-trailing', [('symlink', 's', '/var/jb/')]),
        ]:
            dst = tmp / label
            res = subprocess.run([str(exe), '--root', str(dst), '--no-chown', '--allow-symlinks'],
                                 input=make_tar(entries), capture_output=True)
            assert res.returncode != 0, f'{label} unexpectedly passed: {res.stdout}'

        # 6. Reject writing through a symlinked parent directory.
        for label, entries in [
            ('parent-symlink', [('symlink', 's', 'target'), ('file', 's/evil', b'x')]),
            ('parent-symlink-nested', [('dir', 'd'), ('symlink', 'd/l', 'x'), ('file', 'd/l/evil', b'x')]),
            ('dir-over-symlink', [('symlink', 's', 'target'), ('dir', 's')]),
        ]:
            dst = tmp / label
            res = subprocess.run([str(exe), '--root', str(dst), '--no-chown', '--allow-symlinks'],
                                 input=make_tar(entries), capture_output=True)
            assert res.returncode != 0, f'{label} unexpectedly passed: {res.stdout}'
            assert not (dst / 's' / 'evil').exists(), f'{label} wrote through symlink'

    print('PASS: marble_stage_apps tar/hardlink/safety checks')


if __name__ == '__main__':
    main()
