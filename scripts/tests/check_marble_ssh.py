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
            (device / 'package' / 'ssh').mkdir(parents=True)
            (device / 'scripts' / 'build_marble_ssh.sh').write_text('#!/bin/sh\n')
            (device / 'patches' / 'dropbear-2025.89-marble.patch').write_text('')
            ssh_sources = {}
            for name in ('MarbleSshShell.c', 'MarbleSftpServer.c',
                         'zshrc', 'zprofile', 'profile', 'bashrc'):
                path = device / 'package' / 'ssh' / name
                path.write_bytes(('source-' + name).encode())
                ssh_sources[name] = path
            (ssh / 'dropbear.tar.bz2').write_bytes(b'db')
            (ssh / 'dash.tar.gz').write_bytes(b'dash')
            version = hashlib.sha256((
                marble_ssh.IOS_TARGET + ''.join(map(marble_ssh.digest, [
                    device / 'scripts' / 'build_marble_ssh.sh',
                    device / 'patches' / 'dropbear-2025.89-marble.patch',
                    ssh / 'dropbear.tar.bz2', ssh / 'dash.tar.gz',
                    *[ssh_sources[n] for n in
                      ('MarbleSshShell.c', 'MarbleSftpServer.c',
                       'zshrc', 'zprofile', 'profile', 'bashrc')]]))
            ).encode()).hexdigest()
            build = root / 'build'
            dropbear = build / 'ssh' / version / 'dropbear-2025.89' / 'dropbear'
            dash = build / 'ssh' / version / 'dash-0.5.12' / 'src' / 'dash'
            shell = build / 'ssh' / version / 'ssh-shell' / 'marble-ssh-shell'
            sftp = build / 'ssh' / version / 'sftp-server' / 'sftp-server'
            for path, data in ((dropbear, b'dropbear'), (dash, b'dash'),
                               (shell, b'shell'), (sftp, b'sftp')):
                path.parent.mkdir(parents=True)
                path.write_bytes(data)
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
            self.assertEqual(len(fake.calls), 4)
            self.assertEqual({c[1] for c in fake.calls},
                             {'org.unixnu.marble-dropbear', 'org.unixnu.marble-ssh-shell',
                              'org.unixnu.marble-ssh-dash', 'org.unixnu.sftp-server'})
            self.assertTrue(all(c[2] == marble_ssh.PAGE_SIZE for c in fake.calls))
            self.assertTrue(all(not c[3].exists() for c in fake.calls))
            self.assertEqual(hashes, {bytes.fromhex('ab' * 20)})
            self.assertEqual(files['bin/marble-dropbear'], (0o755, b'dropbear'))
            self.assertEqual(files['bin/marble-ssh-shell'], (0o755, b'shell'))
            self.assertEqual(files['bin/marble-ssh-dash'], (0o755, b'dash'))
            self.assertEqual(files['bin/sftp-server'], (0o755, b'sftp'))
            self.assertEqual(files['bin/marble-ssh-keys/authorized_keys'][0], 0o600)
            for staged in ('.zshrc', '.zprofile', 'profile', 'bashrc'):
                self.assertEqual(files['bin/marble-ssh/' + staged][0], 0o644)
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


if __name__ == '__main__':
    unittest.main(verbosity=2)
