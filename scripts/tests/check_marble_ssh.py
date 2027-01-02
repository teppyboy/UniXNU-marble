#!/usr/bin/env python3
"""Host unit tests for scripts/marble_ssh.py entitlements and job behavior."""
import hashlib
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import marble_ssh


class FakeNativeMetal:
    def __init__(self):
        self.calls = []
        self.seen_entitlements = []

    def sign_binary(self, target, identifier, pagesize=None, entitlements=None):
        ent_path = Path(entitlements) if entitlements is not None else None
        assert ent_path is not None, 'missing entitlements'
        assert ent_path.is_file(), 'entitlements file not written before signing'
        data = plistlib.loads(ent_path.read_bytes())
        assert data == {'com.apple.private.security.no-container': True}, data
        self.seen_entitlements.append(ent_path)
        self.calls.append((Path(target), identifier, pagesize, ent_path))
        return 'ab' * 20

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestMarbleSsh(unittest.TestCase):
    def test_sign_runtime_binary_passes_and_cleans_entitlements(self):
        fake = FakeNativeMetal()
        with tempfile.TemporaryDirectory() as td:
            binary = Path(td) / 'marble-dropbear'
            binary.write_bytes(b'fake')
            with patch.dict(sys.modules, {'marble_native_metal': fake}):
                cdhash = marble_ssh._sign_runtime_binary(binary, 'org.unixnu.marble-dropbear')
            self.assertEqual(cdhash, 'ab' * 20)
            self.assertEqual(len(fake.calls), 1)
            target, ident, pagesize, ent_path = fake.calls[0]
            self.assertEqual(target, binary)
            self.assertEqual(ident, 'org.unixnu.marble-dropbear')
            self.assertEqual(pagesize, marble_ssh.PAGE_SIZE)
            self.assertFalse(ent_path.exists(), 'entitlements file not removed')

    def test_sign_runtime_binary_cleans_entitlements_on_failure(self):
        class Failing(FakeNativeMetal):
            def sign_binary(self, target, identifier, pagesize=None, entitlements=None):
                assert Path(entitlements).is_file()
                self.seen_entitlements.append(Path(entitlements))
                raise RuntimeError('codesign failed')

        fake = Failing()
        with tempfile.TemporaryDirectory() as td:
            binary = Path(td) / 'marble-ssh-shell'
            binary.write_bytes(b'fake')
            with patch.dict(sys.modules, {'marble_native_metal': fake}):
                with self.assertRaises(RuntimeError):
                    marble_ssh._sign_runtime_binary(binary, 'org.unixnu.marble-ssh-shell')
            self.assertEqual(len(fake.seen_entitlements), 1)
            self.assertFalse(fake.seen_entitlements[0].exists())

    def test_install_ssh_stages_job_and_entitlements(self):
        fake = FakeNativeMetal()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inputs = root / 'inputs'
            ssh = inputs / 'ssh'
            ssh.mkdir(parents=True)
            (ssh / 'id_ed25519.pub').write_text('ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest test@host\n')
            device = root / 'device'
            (device / 'scripts').mkdir(parents=True)
            (device / 'patches').mkdir(parents=True)
            (device / 'package' / 'tools').mkdir(parents=True)
            (device / 'scripts' / 'build_marble_ssh.sh').write_text('#!/bin/sh\n')
            (device / 'patches' / 'dropbear-2025.89-marble.patch').write_text('')
            (device / 'package' / 'tools' / 'marble_ssh_shell.c').write_text('int main(void){return 0;}\n')
            (ssh / 'dropbear.tar.bz2').write_bytes(b'db')
            (ssh / 'dash.tar.gz').write_bytes(b'dash')
            version = hashlib.sha256((
                marble_ssh.IOS_TARGET + ''.join(map(marble_ssh.digest, [
                    device / 'scripts' / 'build_marble_ssh.sh',
                    device / 'patches' / 'dropbear-2025.89-marble.patch',
                    device / 'package' / 'tools' / 'marble_ssh_shell.c',
                    ssh / 'dropbear.tar.bz2', ssh / 'dash.tar.gz']))
            ).encode()).hexdigest()
            build = root / 'build'
            dropbear = build / 'ssh' / version / 'dropbear-2025.89' / 'dropbear'
            dash = build / 'ssh' / version / 'dash-0.5.12' / 'src' / 'dash'
            launcher = build / 'ssh' / version / 'marble-ssh-shell'
            dropbear.parent.mkdir(parents=True)
            dash.parent.mkdir(parents=True)
            dropbear.write_bytes(b'dropbear')
            dash.write_bytes(b'dash')
            launcher.write_bytes(b'launcher')
            files = {}
            cache = {'LaunchDaemons': {}}
            hashes = set()
            with patch.object(marble_ssh, 'INPUTS', inputs), \
                 patch.object(marble_ssh, 'BUILD', build), \
                 patch.object(marble_ssh, 'DEVICE', device), \
                 patch.object(marble_ssh.subprocess, 'run') as run, \
                 patch.dict(sys.modules, {'marble_native_metal': fake}):
                marble_ssh.install_ssh(files, cache, hashes)
            # key validation runs ssh-keygen -lf
            self.assertTrue(any(call.args[0][0] == 'ssh-keygen' for call in run.call_args_list))
            self.assertEqual(len(fake.calls), 3)
            self.assertEqual({c[1] for c in fake.calls},
                             {'org.unixnu.marble-dropbear', 'org.unixnu.marble-ssh-dash', 'org.unixnu.marble-ssh-shell'})
            self.assertTrue(all(c[2] == marble_ssh.PAGE_SIZE for c in fake.calls))
            self.assertTrue(all(not c[3].exists() for c in fake.calls))
            self.assertEqual(hashes, {bytes.fromhex('ab' * 20)})
            self.assertEqual(files['bin/marble-dropbear'], (0o755, b'dropbear'))
            self.assertEqual(files['bin/marble-ssh-dash'], (0o755, b'dash'))
            self.assertEqual(files['bin/marble-ssh-shell'], (0o755, b'launcher'))
            self.assertEqual(files['bin/marble-ssh-keys/authorized_keys'][0], 0o600)
            job = cache['LaunchDaemons']['/System/Library/LaunchDaemons/org.unixnu.marble.ssh.plist']
            self.assertEqual(job['Label'], 'org.unixnu.marble.ssh')
            self.assertEqual(job['UserName'], 'root')
            self.assertTrue(job['RunAtLoad'] and job['KeepAlive'])
            self.assertEqual(job['ProgramArguments'][0], '/usr/libexec/marble-dropbear')
            self.assertIn('-s', job['ProgramArguments'])
            self.assertIn('0.0.0.0:2222', job['ProgramArguments'])
            self.assertEqual(files['daemons/org.unixnu.marble.ssh.plist'][0], 0o644)

    def test_invalid_key_rejected_before_signing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ssh = root / 'inputs' / 'ssh'
            ssh.mkdir(parents=True)
            (ssh / 'id_ed25519.pub').write_text('ssh-rsa AAAA\n')
            with patch.object(marble_ssh, 'INPUTS', root / 'inputs'), \
                 patch.dict(sys.modules, {'marble_native_metal': FakeNativeMetal()}):
                with self.assertRaises(ValueError):
                    marble_ssh.install_ssh({}, {'LaunchDaemons': {}}, set())

    def test_ssh_shell_launcher_discovers_valid_jbroot_and_hops(self):
        import os
        import subprocess
        src = SCRIPTS.parent / 'package/tools/marble_ssh_shell.c'
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            parent = root / 'apps'
            parent.mkdir()
            fallback = root / 'dash'
            fallback.write_text('#!/bin/sh\nprintf "FALLBACK:%s|%s|%s\\n" "$0" "$*" "$PATH"\n')
            fallback.chmod(0o755)
            launcher = root / 'marble-ssh-shell'
            subprocess.run([
                'xcrun', 'clang', '-O2', '-Wall', '-Wextra', '-Werror',
                '-fsanitize=address,undefined',
                f'-DMARBLE_JBROOT_PARENT="{parent}"',
                f'-DMARBLE_FALLBACK_SHELL="{fallback}"',
                '-DMARBLE_EXPECT_JBROOT_UID=-1',
                str(src), '-o', str(launcher),
            ], check=True)
            # 1. Valid checksum jbroot with executable zsh.
            valid_name = '.jbroot-E8E445A591C0D16C'
            jb = parent / valid_name
            (jb / 'bin').mkdir(parents=True)
            zsh = jb / 'bin/zsh'
            zsh.write_text('#!/bin/sh\nprintf "ZSH:%s|%s|%s\\n" "$SHELL" "$TERM" "$PATH"\n')
            zsh.chmod(0o755)
            # Interactive login hops to zsh with jbroot PATH.
            proc = subprocess.run([str(launcher)], executable=str(launcher),
                                  capture_output=True, text=True, check=True,
                                  env={'HOME': str(root), 'PATH': '/usr/bin:/bin'})
            # Note: argv[0] doesn't start with '-' above; test explicit '-marble-ssh-shell'.
            self.assertIn(f'FALLBACK:{fallback}||', proc.stdout)
            proc = subprocess.run(['-marble-ssh-shell'], executable=str(launcher),
                                  capture_output=True, text=True, check=True,
                                  env={'HOME': str(root), 'PATH': '/usr/bin:/bin'})
            self.assertIn(f'ZSH:{zsh}|xterm-256color|{jb}/usr/bin:', proc.stdout)
            # Non-interactive command forwards args to dash with jbroot PATH.
            proc = subprocess.run(['marble-ssh-shell', '-c', 'echo hi'], executable=str(launcher),
                                  capture_output=True, text=True, check=True,
                                  env={'HOME': str(root), 'PATH': '/usr/bin:/bin'})
            self.assertIn(f'FALLBACK:{fallback}|-c echo hi|{jb}/usr/bin:', proc.stdout)
            # 2. Bad checksum directory is ignored (falls back to base PATH + dash).
            zsh.unlink()
            bad = parent / '.jbroot-E8E445A591C0D16D'
            bad.mkdir()
            jb.rename(root / 'saved-jb')
            proc = subprocess.run(['-marble-ssh-shell'], executable=str(launcher),
                                  capture_output=True, text=True, check=True,
                                  env={'HOME': str(root)})
            self.assertNotIn('.jbroot-', proc.stdout)
            self.assertIn(f'FALLBACK:{fallback}||/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin', proc.stdout)
            # 3. Duplicate valid jbroots are rejected.
            (root / 'saved-jb').rename(jb)
            dup = parent / '.jbroot-0102030405060700'
            # Compute valid checksum for 0x01020304050607xx
            csum = 0x01 ^ 0x02 ^ 0x03 ^ 0x04 ^ 0x05 ^ 0x06 ^ 0x07
            dup = parent / f'.jbroot-01020304050607{csum:02X}'
            dup.mkdir()
            proc = subprocess.run(['marble-ssh-shell', '-c', 'id'], executable=str(launcher),
                                  capture_output=True, text=True, check=True,
                                  env={'HOME': str(root)})
            self.assertNotIn('.jbroot-', proc.stdout)
            # 4. Symlink jbroot is ignored.
            dup.rmdir()
            jb.rename(root / 'real-jb')
            os.symlink(root / 'real-jb', jb)
            proc = subprocess.run(['marble-ssh-shell', '-c', 'id'], executable=str(launcher),
                                  capture_output=True, text=True, check=True,
                                  env={'HOME': str(root)})
            self.assertNotIn('.jbroot-', proc.stdout)


if __name__ == '__main__':
    unittest.main(verbosity=2)
