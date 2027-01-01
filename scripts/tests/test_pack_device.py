import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pack_device
from adt import read_adt, write_adt


class UnencryptedDataFlag(unittest.TestCase):
    def test_filesystems_property_added_once(self):
        tree = ({'name': b'device-tree\0'}, [({'name': b'chosen\0'}, [])])
        pack_device.allow_unencrypted_data(tree)
        raw = write_adt(tree)
        parsed, end = read_adt(raw)
        self.assertEqual(end, len(raw))
        node = next(props for props, _ in parsed[1] if props['name'] == b'filesystems\0')
        self.assertEqual(node['DoNotUseSEP'], (1).to_bytes(4, 'little'))
        self.assertEqual(node['e-apfs'], (1).to_bytes(4, 'little'))
        with self.assertRaises(ValueError):
            pack_device.allow_unencrypted_data(tree)


class Report(unittest.TestCase):
    def test_invalid_report_names_path(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'report.json'
            for data in (None, b'\xff', b'{', b'[]', b'{}', b'{"build":null}',
                         b'{"build":"a","build":"b"}', b'{"build":"a","x":NaN}'):
                with self.subTest(data=data):
                    if data is not None:
                        path.write_bytes(data)
                    with self.assertRaises(ValueError) as failure:
                        pack_device.read_report(path, build=str)
                    self.assertIn(str(path), str(failure.exception))
            path.write_text('{"build":"24C101"}')
            self.assertEqual(pack_device.read_report(path, build=str)['build'], '24C101')


class EfiVolume(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.efi = root / 'EFI'
        payloads = self.efi / 'UniXNU/Payloads'
        payloads.mkdir(parents=True)
        (payloads / 'kernel.macho.adt').write_bytes(b'adt')
        (payloads.parent / 'unixnu.toml').write_text('version = 1')
        self.volume = root / 'volume.img'
        with self.volume.open('wb') as stream:
            stream.truncate(4 << 20)
        subprocess.run(['mformat', '-i', self.volume, '::'], check=True)
        subprocess.run(['mcopy', '-i', self.volume, '-s', '-Q', self.efi, '::/'], check=True)

    def test_nested_files(self):
        pack_device.verify_efi_volume(self.volume, self.efi)

    def test_omitted_file(self):
        (self.efi / 'UniXNU/Payloads/unixnu.toml').write_text('missing')
        with self.assertRaisesRegex(ValueError, 'EFI/UniXNU/Payloads/unixnu.toml'):
            pack_device.verify_efi_volume(self.volume, self.efi)

    def test_listing_failure(self):
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            pack_device.verify_efi_volume(self.volume.with_suffix('.missing'), self.efi)
        self.assertEqual(failure.exception.cmd[0], 'mdir')


if __name__ == '__main__':
    unittest.main()
