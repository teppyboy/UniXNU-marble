#!/usr/bin/env python3
"""Host ASan/UBSan tests for RootHide detect and tweak probes.

The detect probe is compiled with ASan/UBSan. The tweak probe is built as a
plain host dylib (no ASan) because it is loaded into a non-instrumented child
via DYLD_INSERT_LIBRARIES, which ASan cannot intercept safely.
"""
import os
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DETECT_SRC = REPO / 'package/tools/marble_roothide_detect_probe.c'
TWEAK_SRC = REPO / 'package/tools/marble_roothide_tweak_probe.c'
JBROOT = '.jbroot-2B41EA74649BD4DF'


def clean_env(extra=None):
    env = dict(os.environ)
    for key in ('DYLD_INSERT_LIBRARIES', '__MARBLE_JBROOT', 'MARBLE_PROBE_LOG',
                'MARBLE_PROBE_MARKER', 'MARBLE_PROBE_DISABLED',
                'MARBLE_PROBE_JBROOT_NAME'):
        env.pop(key, None)
    if extra:
        env.update(extra)
    return env


def build_visible_fixture(root: Path):
    paths = [
        f'private/var/containers/Bundle/Application/{JBROOT}',
        f'private/var/mobile/Containers/Shared/AppGroup/{JBROOT}',
        'private/var/db/marble',
        'private/var/ngpu/jbroot',
        'var/jb',
        'private/var/jb',
        'tmp/bin',
        'tmp/usr/bin',
    ]
    for rel in paths:
        (root / rel).mkdir(parents=True, exist_ok=True)


def main():
    with tempfile.TemporaryDirectory(prefix='roothide-probe-test-') as td:
        tmp = Path(td)
        detect = tmp / 'marble-roothide-detect-probe'
        subprocess.run([
            'clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
            '-fsanitize=address,undefined', str(DETECT_SRC), '-o', str(detect),
        ], check=True)

        visible_root = tmp / 'visible'
        build_visible_fixture(visible_root)
        hidden_root = tmp / 'hidden'
        hidden_root.mkdir()

        # Visible fixture (roothide=0 baseline view).
        r = subprocess.run([str(detect), '--expect', 'visible', '--root', str(visible_root)],
                           capture_output=True, text=True, env=clean_env())
        assert r.returncode == 0, r.stdout + r.stderr
        assert f'PROBE path.bundle.{JBROOT} PASS visible' in r.stdout, r.stdout
        assert f'PROBE path.appgroup.{JBROOT} PASS visible' in r.stdout, r.stdout
        assert 'PROBE readdir.bundle PASS' in r.stdout, r.stdout
        assert 'PROBE readdir.appgroup PASS' in r.stdout, r.stdout
        assert 'PROBE env.dyld_insert PASS null' in r.stdout, r.stdout
        assert 'PROBE_SUMMARY' in r.stdout and 'fail=0' in r.stdout, r.stdout

        # Hidden simulation: no sensitive paths present, hiding expectations pass.
        r = subprocess.run([str(detect), '--expect', 'hidden', '--root', str(hidden_root)],
                           capture_output=True, text=True, env=clean_env())
        assert r.returncode == 0, r.stdout + r.stderr
        assert f'PROBE path.bundle.{JBROOT} PASS' in r.stdout, r.stdout
        assert 'PROBE path.db_marble PASS hidden' in r.stdout, r.stdout
        assert 'PROBE path.var_jb PASS hidden' in r.stdout, r.stdout
        assert 'PROBE readdir.bundle PASS' in r.stdout, r.stdout
        assert 'PROBE_SUMMARY' in r.stdout and 'fail=0' in r.stdout, r.stdout

        # Mismatched expectations must fail nonzero.
        r = subprocess.run([str(detect), '--expect', 'hidden', '--root', str(visible_root)],
                           capture_output=True, text=True, env=clean_env())
        assert r.returncode != 0, 'hidden expectation passed on visible fixture'
        assert 'FAIL' in r.stdout, r.stdout
        r = subprocess.run([str(detect), '--expect', 'visible', '--root', str(hidden_root)],
                           capture_output=True, text=True, env=clean_env())
        assert r.returncode != 0, 'visible expectation passed on hidden fixture'

        # Tweak probe dylib + injected child.
        dylib = tmp / 'libMarbleProbe.dylib'
        subprocess.run([
            'clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
            '-dynamiclib', '-fPIC', str(TWEAK_SRC), '-o', str(dylib),
        ], check=True)
        child_src = tmp / 'child.c'
        child_src.write_text('#include <stdio.h>\nint main(void){puts("child-ok");return 0;}\n')
        child = tmp / 'child'
        subprocess.run(['clang', '-std=c11', '-O1', str(child_src), '-o', str(child)], check=True)

        log = tmp / 'probe.log'
        r = subprocess.run([str(child)], capture_output=True, text=True,
                           env=clean_env({
                               'DYLD_INSERT_LIBRARIES': str(dylib),
                               'MARBLE_PROBE_LOG': str(log),
                           }))
        assert r.returncode == 0 and 'child-ok' in r.stdout, r.stdout + r.stderr
        data = log.read_text()
        assert 'prog=child' in data, data
        assert 'images=' in data and 'image[0]=' in data, data
        pid_line = next(line for line in data.splitlines() if line.startswith('pid='))
        pid = int(pid_line.split()[0].split('=', 1)[1])
        assert pid > 0, data

        # Marker gating: missing marker suppresses logging; regular marker enables it.
        log2 = tmp / 'probe-marker.log'
        missing = tmp / 'no-such-marker'
        subprocess.run([str(child)], capture_output=True, check=True,
                       env=clean_env({
                           'DYLD_INSERT_LIBRARIES': str(dylib),
                           'MARBLE_PROBE_LOG': str(log2),
                           'MARBLE_PROBE_MARKER': str(missing),
                       }))
        assert not log2.exists(), 'probe logged without required marker'
        marker = tmp / 'marker'
        marker.write_text('ok')
        subprocess.run([str(child)], capture_output=True, check=True,
                       env=clean_env({
                           'DYLD_INSERT_LIBRARIES': str(dylib),
                           'MARBLE_PROBE_LOG': str(log2),
                           'MARBLE_PROBE_MARKER': str(marker),
                       }))
        assert log2.exists() and 'prog=child' in log2.read_text()

        # Default log/marker derivation from __MARBLE_JBROOT.
        jbdir = tmp / 'jbroot-fixture'
        log_dir = jbdir / 'var/mobile/Library/RootHide'
        log_dir.mkdir(parents=True)
        (jbdir / '.marble-roothide').write_text('ok')
        derived_log = log_dir / 'probe.log'
        r = subprocess.run([str(child)], capture_output=True, text=True,
                           env=clean_env({
                               'DYLD_INSERT_LIBRARIES': str(dylib),
                               '__MARBLE_JBROOT': str(jbdir),
                           }))
        assert r.returncode == 0 and 'child-ok' in r.stdout, r.stdout + r.stderr
        assert derived_log.exists(), 'derived jbroot probe log missing'
        data = derived_log.read_text()
        assert 'prog=child' in data and 'marker=1' in data, data

        # __MARBLE_JBROOT without .marble-roothide marker suppresses logging.
        unarmed = tmp / 'jbroot-unarmed'
        (unarmed / 'var/mobile/Library/RootHide').mkdir(parents=True)
        r = subprocess.run([str(child)], capture_output=True, text=True,
                           env=clean_env({
                               'DYLD_INSERT_LIBRARIES': str(dylib),
                               '__MARBLE_JBROOT': str(unarmed),
                           }))
        assert r.returncode == 0 and 'child-ok' in r.stdout, r.stdout + r.stderr
        assert not (unarmed / 'var/mobile/Library/RootHide/probe.log').exists(), \
            'probe logged without jbroot marker'

        # Explicit MARBLE_PROBE_DISABLED=1 still suppresses an explicit log path.
        disabled_log = tmp / 'disabled.log'
        r = subprocess.run([str(child)], capture_output=True, text=True,
                           env=clean_env({
                               'DYLD_INSERT_LIBRARIES': str(dylib),
                               'MARBLE_PROBE_LOG': str(disabled_log),
                               'MARBLE_PROBE_DISABLED': '1',
                           }))
        assert r.returncode == 0 and 'child-ok' in r.stdout, r.stdout + r.stderr
        assert not disabled_log.exists(), 'probe logged despite MARBLE_PROBE_DISABLED=1'

        # --as-mobile parsing: succeeds when running as root or already uid 501.
        if os.getuid() in (0, 501):
            r = subprocess.run([str(detect), '--expect', 'hidden', '--root', str(hidden_root),
                                '--as-mobile'], capture_output=True, text=True, env=clean_env())
            assert r.returncode == 0, r.stdout + r.stderr
            assert 'PROBE_SUMMARY' in r.stdout and 'mode=hidden' in r.stdout, r.stdout
        r = subprocess.run([str(detect), '--as-mobile', '--expect', 'bogus'],
                           capture_output=True, text=True, env=clean_env())
        assert r.returncode == 2, r.stdout + r.stderr
        assert 'bad --expect' in r.stderr, r.stderr

    print('PASS: RootHide detect probe matrix and injected tweak probe')
    print('NOTE: tweak probe child uses non-ASan dylib for DYLD_INSERT_LIBRARIES')


if __name__ == '__main__':
    main()
