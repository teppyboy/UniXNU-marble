import struct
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
        fs_props, fs_children = next(n for n in parsed[1] if n[0]['name'] == b'filesystems\0')
        self.assertEqual(fs_props['DoNotUseSEP'], (1).to_bytes(4, 'little'))
        self.assertEqual(fs_props['e-apfs'], (1).to_bytes(4, 'little'))
        self.assertEqual(len(fs_children), 1)
        fstab_props, fstab_entries = fs_children[0]
        self.assertEqual(fstab_props['name'], b'fstab\0')
        self.assertEqual(fstab_props['os_env_type'], (1).to_bytes(4, 'little'))
        self.assertEqual(fstab_props['max_fs_entries'], (2).to_bytes(4, 'little'))
        self.assertEqual(len(fstab_entries), 2)

        # Decode emitted entries using 24B119 apfs.kext DT_get_fstab_entries struct edt_fstab layout (0xec bytes).
        entry_props, entry_children = fstab_entries[0]
        self.assertEqual(entry_children, [])
        self.assertEqual(entry_props['name'], b'system-vol\0')
        self.assertEqual(entry_props['vol.fs_name'], b'System\0')
        self.assertEqual(entry_props['vol.fs_mntorder'], (0).to_bytes(4, 'little'))
        self.assertLessEqual(len(entry_props['vol.fs_file']), 0x40)
        self.assertLessEqual(len(entry_props['vol.fs_type']), 0x20)
        self.assertLessEqual(len(entry_props['vol.fs_mntopts']), 0x40)
        self.assertEqual(len(entry_props['vol.fs_passno']), 4)
        self.assertEqual(len(entry_props['vol.fs_role']), 4)

        data_props, data_children = fstab_entries[1]
        self.assertEqual(data_children, [])
        self.assertEqual(data_props['name'], b'data-vol\0')
        self.assertEqual(data_props['vol.fs_name'], b'Data\0')
        self.assertEqual(data_props['vol.fs_file'], b'/private/var\0')
        self.assertEqual(data_props['vol.fs_type'], b'rw\0')
        self.assertEqual(data_props['vol.fs_mntopts'], b'nosuid,nodev\0')
        self.assertEqual(data_props['vol.fs_role'], (0x40).to_bytes(4, 'little'))
        self.assertEqual(data_props['vol.fs_passno'], (2).to_bytes(4, 'little'))
        self.assertEqual(data_props['vol.fs_mntorder'], (3).to_bytes(4, 'little'))

        buf = bytearray(0xec)
        spec = b'/dev/disk3s1'
        buf[0x00:0x00 + len(spec)] = spec
        buf[0x20:0x20 + len(entry_props['vol.fs_file'])] = entry_props['vol.fs_file']
        buf[0x60:0x65] = b'apfs\0'
        mntopts = entry_props['vol.fs_mntopts'].rstrip(b'\0')
        fstype = entry_props['vol.fs_type'].rstrip(b'\0')
        combined = (mntopts + b',' + fstype) if mntopts else fstype
        buf[0x80:0x80 + len(combined)] = combined
        buf[0xc0:0xc0 + len(entry_props['vol.fs_type'])] = entry_props['vol.fs_type']
        buf[0xe4:0xe8] = entry_props['vol.fs_passno']
        role_u16 = struct.unpack_from('<H', entry_props['vol.fs_role'], 0)[0]
        struct.pack_into('<I', buf, 0xe8, role_u16)

        self.assertEqual(len(buf), 236)
        self.assertEqual(buf[0x20:0x22], b'/\0')
        self.assertEqual(buf[0x60:0x65], b'apfs\0')
        self.assertEqual(buf[0x80:0x83], b'ro\0')
        self.assertEqual(buf[0xc0:0xc3], b'ro\0')
        self.assertEqual(struct.unpack_from('<III', buf, 0xe0), (0, 1, 0x1))

        with self.assertRaises(ValueError):
            pack_device.allow_unencrypted_data(tree)


class BluetoothAdtNode(unittest.TestCase):
    def test_bluetooth_node_roundtrip_and_uniqueness(self):
        armio = ({'name': b'arm-io\0'}, [])
        tree = ({'name': b'device-tree\0'}, [armio])
        mac = bytes([0x02, 0x11, 0x22, 0x33, 0x44, 0x55])
        pack_device.add_bluetooth_node(armio, mac)
        raw = write_adt(tree)
        parsed, end = read_adt(raw)
        self.assertEqual(end, len(raw))
        parsed_armio = next(node for node in parsed[1] if node[0]['name'] == b'arm-io\0')
        bt = next(props for props, _ in parsed_armio[1] if props['name'] == b'bluetooth\0')
        self.assertEqual(bt['compatible'], b'qcom,wcn6855-bt\0')
        self.assertEqual(bt['status'], b'okay\0')
        self.assertEqual(bt['transport-encoding'], (1).to_bytes(4, 'little'))
        self.assertEqual(bt['transport-speed'], (3000000).to_bytes(4, 'little'))
        self.assertEqual(bt['local-mac-address'], mac)
        with self.assertRaises(ValueError):
            pack_device.add_bluetooth_node(armio, mac)
        with self.assertRaises(ValueError):
            pack_device.add_bluetooth_node(({'name': b'arm-io\0'}, []), b'\x02\x01')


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
