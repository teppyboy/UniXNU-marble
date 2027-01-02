#!/usr/bin/env python3
"""Host self-test for package/tools/marble_probe_app/main.c.

Compiles the probe with ASan/UBSan, builds hidden/visible simulated roots,
and checks hidden/visible passes, mismatch failures, fork, csops informational
pass, tweak marker handling, and log append.
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
MAIN_C = REPO / 'package' / 'tools' / 'marble_probe_app' / 'main.c'
JBROOT = '.jbroot-E8E445A591C0D16C'

CONTAINER_DIRS = [
    'private/var/containers/Bundle/Application',
    'private/var/mobile/Containers/Shared/AppGroup',
]
SENSITIVE_PATHS = [
    'private/var/db/marble',
    'private/var/ngpu/jbroot',
    'var/jb',
    'private/var/jb',
    'tmp/bin',
    'tmp/usr/bin',
]


def run_probe(binary, args, env_extra=None):
    env = {
        'PATH': os.environ.get('PATH', '/usr/bin:/bin'),
        'HOME': os.environ.get('HOME', '/tmp'),
    }
    if env_extra:
        env.update(env_extra)
    return subprocess.run([str(binary)] + args, capture_output=True, text=True, env=env)


def make_root(root: Path, visible: bool):
    for d in CONTAINER_DIRS:
        p = root / d
        p.mkdir(parents=True, exist_ok=True)
        if visible:
            (p / JBROOT).mkdir()
    for s in SENSITIVE_PATHS:
        if visible:
            (root / s).mkdir(parents=True, exist_ok=True)


def main():
    if not MAIN_C.is_file():
        print(f'FAIL: missing {MAIN_C}', file=sys.stderr)
        return 1
    clang = shutil.which('clang')
    if not clang:
        print('FAIL: clang not found', file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory(prefix='marble-probe-host-test-') as td:
        tmp = Path(td)
        binary = tmp / 'probe-app'
        cc = subprocess.run([
            clang, '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
            '-fsanitize=address,undefined', str(MAIN_C), '-o', str(binary),
        ], capture_output=True, text=True)
        if cc.returncode != 0:
            print(f'FAIL: compile failed:\n{cc.stdout}{cc.stderr}', file=sys.stderr)
            return 1

        hidden_root = tmp / 'hidden-root'
        visible_root = tmp / 'visible-root'
        make_root(hidden_root, visible=False)
        make_root(visible_root, visible=True)

        tweak_log = tmp / 'tweak.log'
        tweak_log.write_text('TWEAK loaded test-marker\n')

        failures = []

        def check(label, cond, detail=''):
            if cond:
                print(f'ok   {label}')
            else:
                print(f'FAIL {label} {detail}')
                failures.append(label)

        # 1. Hidden fixture passes in hidden mode.
        log1 = tmp / 'probe.log'
        r = run_probe(binary, ['--expect', 'hidden', '--root', str(hidden_root),
                               '--out', str(log1)])
        check('hidden mode passes', r.returncode == 0, r.stdout + r.stderr)
        check('hidden summary', 'PROBE_SUMMARY pass=' in r.stdout and
              'fail=0 mode=hidden' in r.stdout, r.stdout)
        check('csops host informational', 'PROBE csops.self PASS' in r.stdout, r.stdout)
        check('fork check pass', 'PROBE fork.waitpid PASS' in r.stdout, r.stdout)
        check('tweak absent skip', 'PROBE tweak.marker SKIP absent' in r.stdout, r.stdout)
        check('log appended matches stdout', log1.is_file() and
              log1.read_text().splitlines() == r.stdout.strip().splitlines(),
              log1.read_text() if log1.is_file() else 'missing')

        # 2. Visible fixture passes in visible mode.
        r = run_probe(binary, ['--expect', 'visible', '--root', str(visible_root),
                               '--out', str(tmp / 'probe2.log')],
                      env_extra={'MARBLE_TWEAK_LOG': str(tweak_log)})
        check('visible mode passes', r.returncode == 0, r.stdout + r.stderr)
        check('visible summary', 'fail=0 mode=visible' in r.stdout, r.stdout)
        check('tweak marker present', 'PROBE tweak.marker PASS present:TWEAK loaded test-marker'
              in r.stdout, r.stdout)

        # 3. Mismatched expectations fail nonzero.
        r = run_probe(binary, ['--expect', 'visible', '--root', str(hidden_root),
                               '--out', str(tmp / 'probe3.log')])
        check('hidden fixture fails visible expectation', r.returncode != 0, r.stdout)
        r = run_probe(binary, ['--expect', 'hidden', '--root', str(visible_root),
                               '--out', str(tmp / 'probe4.log')])
        check('visible fixture fails hidden expectation', r.returncode != 0, r.stdout)

        # 4. --expect-tweak fails when marker absent.
        r = run_probe(binary, ['--expect', 'hidden', '--root', str(hidden_root),
                               '--expect-tweak', '--out', str(tmp / 'probe5.log')])
        check('expect-tweak absent fails', r.returncode != 0, r.stdout)

        # 5. Usage error exits 2.
        r = run_probe(binary, ['--bogus'])
        check('usage error exits 2', r.returncode == 2, f'rc={r.returncode}')

        # 6. Unwritable log path must not fail the run.
        r = run_probe(binary, ['--expect', 'hidden', '--root', str(hidden_root),
                               '--out', '/dev/null/cannot-create'])
        check('unwritable log does not fail', r.returncode == 0, r.stdout + r.stderr)

        if failures:
            print(f'FAILED: {", ".join(failures)}')
            return 1
        print('ALL HOST PROBE CHECKS PASSED')
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
