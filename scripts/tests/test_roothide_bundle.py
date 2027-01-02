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


if __name__ == '__main__':
    unittest.main()
