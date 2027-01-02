#!/usr/bin/env python3
"""Host ASan/UBSan tests for package/tools/marble_jbroot_setup.c."""
import os
import stat
import subprocess
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SOURCE = REPO / 'package/tools/marble_jbroot_setup.c'
PRIMARY = 'private/var/containers/Bundle/Application'
SECONDARY = 'private/var/mobile/Containers/Shared/AppGroup'
DB = 'private/var/db'


def valid_name(hi: int) -> str:
    val = hi << 8
    csum = 0
    for shift in range(8, 64, 8):
        csum ^= (val >> shift) & 0xFF
    val |= csum
    return f'.jbroot-{val:016X}'


NAME_A = valid_name(0x11223344556677)
NAME_B = valid_name(0x0A1B2C3D4E5F60)


def make_root(tmp: Path, name: str, primary=(), secondary=()):
    root = tmp / name
    (root / PRIMARY).mkdir(parents=True, exist_ok=True)
    (root / SECONDARY).mkdir(parents=True, exist_ok=True)
    (root / DB).mkdir(parents=True, exist_ok=True)
    for entry in primary:
        (root / PRIMARY / entry).mkdir()
    for entry in secondary:
        (root / SECONDARY / entry).mkdir()
    return root


def run_setup(binary: Path, root: Path):
    return subprocess.run([str(binary), '--root', str(root)],
                          capture_output=True, text=True)


def assert_success(binary: Path, root: Path, name: str):
    r = run_setup(binary, root)
    assert r.returncode == 0, r.stdout + r.stderr
    marble = root / DB / 'marble'
    assert marble.is_dir() and not marble.is_symlink()
    assert stat.S_IMODE(marble.stat().st_mode) == 0o700
    jbrand = marble / 'jbrand'
    assert jbrand.is_file() and not jbrand.is_symlink()
    assert stat.S_IMODE(jbrand.stat().st_mode) == 0o600
    assert jbrand.read_bytes() == (name[8:] + '\n').encode(), jbrand.read_bytes()
    link = marble / 'jbroot'
    assert link.is_symlink()
    assert os.readlink(link) == f'/private/var/containers/Bundle/Application/{name}'
    assert f'jbrand={name[8:]}' in r.stdout, r.stdout
    return jbrand.stat().st_ino


def main():
    with tempfile.TemporaryDirectory(prefix='jbroot-setup-test-') as td:
        tmp = Path(td)
        binary = tmp / 'marble-jbroot-setup'
        subprocess.run([
            'clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
            '-fsanitize=address,undefined', str(SOURCE), '-o', str(binary),
        ], check=True)

        # Valid primary + secondary with matching brand.
        root = make_root(tmp, 'ok', primary=(NAME_A,), secondary=(NAME_A,))
        inode = assert_success(binary, root, NAME_A)
        r = run_setup(binary, root)
        assert r.returncode == 0, r.stdout + r.stderr
        assert (root / DB / 'marble/jbrand').stat().st_ino == inode, 'idempotent rerun rewrote jbrand'

        # Zero valid containers.
        root = make_root(tmp, 'zero')
        assert run_setup(binary, root).returncode != 0
        # Invalid checksum/name only.
        root = make_root(tmp, 'invalid', primary=('.jbroot-2B41EA74649BD4DE',), secondary=(NAME_A,))
        assert run_setup(binary, root).returncode != 0
        # Duplicate primary.
        root = make_root(tmp, 'duplicate', primary=(NAME_A, NAME_B), secondary=(NAME_A,))
        assert run_setup(binary, root).returncode != 0
        # Mismatched brand.
        root = make_root(tmp, 'mismatch', primary=(NAME_A,), secondary=(NAME_B,))
        assert run_setup(binary, root).returncode != 0

        # Existing wrong jbrand content is replaced atomically with 0600.
        root = make_root(tmp, 'rewrite', primary=(NAME_A,), secondary=(NAME_A,))
        marble = root / DB / 'marble'
        marble.mkdir(mode=0o755)
        jbrand = marble / 'jbrand'
        jbrand.write_bytes(b'stale\n')
        jbrand.chmod(0o644)
        assert_success(binary, root, NAME_A)

        # Symlink at jbrand is rejected and the target is untouched.
        root = make_root(tmp, 'jbrand-symlink', primary=(NAME_A,), secondary=(NAME_A,))
        marble = root / DB / 'marble'
        marble.mkdir(mode=0o700)
        outside = tmp / 'outside-jbrand'
        outside.write_bytes((NAME_A[8:] + '\n').encode())
        (marble / 'jbrand').symlink_to(outside)
        assert run_setup(binary, root).returncode != 0
        assert (marble / 'jbrand').is_symlink()
        assert outside.read_bytes() == (NAME_A[8:] + '\n').encode()

        # Symlink at the marble directory is rejected and never followed.
        root = make_root(tmp, 'dir-symlink', primary=(NAME_A,), secondary=(NAME_A,))
        outside_dir = tmp / 'outside-dir'
        outside_dir.mkdir()
        (root / DB / 'marble').symlink_to(outside_dir)
        assert run_setup(binary, root).returncode != 0
        assert not (outside_dir / 'jbrand').exists()

        # Existing wrong jbroot symlink is corrected; regular file is rejected.
        root = make_root(tmp, 'relink', primary=(NAME_A,), secondary=(NAME_A,))
        assert_success(binary, root, NAME_A)
        link = root / DB / 'marble/jbroot'
        link.unlink()
        link.symlink_to('/tmp/wrong')
        assert_success(binary, root, NAME_A)
        link.unlink()
        link.write_text('not a symlink')
        assert run_setup(binary, root).returncode != 0

    print('PASS: jbroot setup discovery, jbrand persistence and symlink safety')


if __name__ == '__main__':
    main()
