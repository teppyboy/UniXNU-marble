# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Host unit tests for scripts/build_roothide_bundle.py helpers."""
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_roothide_bundle as brb
from build_roothide_tweak_fixture import build_ar


def make_test_deb(deb_path: Path, control_text: str, files: dict[str, bytes]) -> None:
    with tempfile.TemporaryDirectory(prefix='mkdeb-') as td:
        tmp = Path(td)
        (tmp / 'debian-binary').write_bytes(b'2.0\n')
        cdir = tmp / 'ctrl'
        cdir.mkdir()
        (cdir / 'control').write_text(control_text)
        ddir = tmp / 'data'
        ddir.mkdir()
        for rel, body in files.items():
            target = ddir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        with tarfile.open(tmp / 'control.tar.gz', 'w:gz') as tf:
            tf.add(cdir / 'control', arcname='./control')
        with tarfile.open(tmp / 'data.tar.gz', 'w:gz') as tf:
            for rel in sorted(files):
                tf.add(ddir / rel, arcname='./' + rel)
        deb_path.write_bytes(build_ar([
            ('debian-binary', b'2.0\n'),
            ('control.tar.gz', (tmp / 'control.tar.gz').read_bytes()),
            ('data.tar.gz', (tmp / 'data.tar.gz').read_bytes()),
        ]))


class ExtractDebDpkgTests(unittest.TestCase):
    def test_registers_package_in_status_and_list_idempotently(self):
        with tempfile.TemporaryDirectory(prefix='rh-dpkg-') as td:
            root = Path(td)
            deb = root / 'sample.deb'
            dest = root / 'jbroot'
            dest.mkdir()
            (dest / 'Library/dpkg/info').mkdir(parents=True)
            (dest / 'Library/dpkg/status').write_text(
                'Package: apt\nVersion: 2.9.4-1\nStatus: install ok installed\n'
            )
            make_test_deb(
                deb,
                'Package: org.example.tweak\nVersion: 1.0\nArchitecture: iphoneos-arm64e\nDescription: test\n',
                {'usr/lib/TweakInject/sample.dylib': b'stub'},
            )
            brb.extract_deb(deb, dest)
            brb.extract_deb(deb, dest)

            self.assertEqual((dest / 'usr/lib/TweakInject/sample.dylib').read_bytes(), b'stub')
            status = (dest / 'Library/dpkg/status').read_text()
            stanzas = [s for s in status.split('\n\n') if s.strip()]
            self.assertEqual(len(stanzas), 2)
            self.assertIn('Package: org.example.tweak', stanzas[1])
            self.assertIn('Status: install ok installed', stanzas[1])
            pkg_list = (dest / 'Library/dpkg/info/org.example.tweak.list').read_text().splitlines()
            self.assertEqual(pkg_list, ['/usr/lib/TweakInject/sample.dylib'])


class PasswdDbTests(unittest.TestCase):
    def test_normalize_and_generate_passwd_dbs(self):
        with tempfile.TemporaryDirectory(prefix='rh-passwd-') as td:
            prim = Path(td)
            (prim / 'etc').mkdir()
            (prim / 'etc/master.passwd').write_text(
                'nobody:*:-2:-2::0:0:Unprivileged User:/var/empty:/usr/bin/false\n'
                'root:!:0:0::0:0:System Administrator:/var/root:/usr/bin/zsh\n'
                'mobile:$6$hash:501:501::0:0:Mobile User:/var/mobile:/usr/bin/zsh\n'
                '_apt:*:1001:4294967295::0:0:User &:/var/empty:/usr/sbin/nologin\n'
            )
            (prim / 'etc/passwd').write_text(
                'nobody:*:4294967294:4294967294:Unprivileged User:/var/empty:/usr/bin/false\n'
                'root:!:0:0:System Administrator:/var/root:/usr/bin/zsh\n'
                'mobile:$6$hash:501:501:Mobile User:/var/mobile:/usr/bin/zsh\n'
            )
            (prim / 'etc/group').write_text('nogroup:*:4294967295:_apt\n')
            brb.normalize_passwd_files(prim)
            assert '4294967294' not in (prim / 'etc/passwd').read_text()
            assert '-1' in (prim / 'etc/group').read_text()
            brb.generate_passwd_dbs(prim)
            for name, mode in (('pwd.db', 0o644), ('spwd.db', 0o600)):
                path = prim / 'etc' / name
                self.assertTrue(path.is_file(), name)
                self.assertGreater(path.stat().st_size, 0)
                self.assertEqual(path.stat().st_mode & 0o777, mode)


if __name__ == '__main__':
    unittest.main()
