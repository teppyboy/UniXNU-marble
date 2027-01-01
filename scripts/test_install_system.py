import contextlib
import hashlib
import io
import json
import os
import struct
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

import install_system
import make_combined_apfs
import pack_device
sys_tests = str(Path(__file__).resolve().parent / 'tests')
import sys
if sys_tests not in sys.path:
    sys.path.insert(0, sys_tests)
import test_combined_apfs

MIB = 1 << 20
SIZE = 64 << 20
UUID = '01234567-89AB-CDEF-0123-456789ABCDEF'


class Device(install_system.Recovery):
    """A sparse file standing in for the unixnu partition; can lose power before a given write."""

    def __init__(self, path, size):
        self.serial, self.size, self.writes = 'test', size, []
        self.fail_at = -1
        self.file = path.open('w+b')
        self.file.truncate(size)

    def shell(self, cmd):
        assert cmd.startswith('blockdev --getsize64'), cmd
        return str(self.size)

    def page(self, at):
        return os.pread(self.file.fileno(), 4096, at)

    def checksum(self, at, length):
        return hashlib.sha256(os.pread(self.file.fileno(), length, at)).hexdigest()

    def put(self, at, raw):
        if self.fail_at == len(self.writes):
            raise OSError('power loss')
        self.writes.append(at)
        os.pwrite(self.file.fileno(), raw, at)


class InstallTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.dir = Path(work.name)
        self.package = self.dir / 'package'
        self.package.mkdir()
        self.profile = {
            'combined_logical_bytes': SIZE,
            'data_logical_bytes': SIZE,
            'data_volume_uuid': UUID,
            'userdata_tail_reserve_bytes': MIB,
        }
        mail = bytearray(MIB)
        struct.pack_into('<8sII', mail, 0, b'ROOTLOG1', 1, 0)
        struct.pack_into('<Q', mail, 56, SIZE)
        mail[64:100] = UUID.encode()
        contents = {'SystemOS': b'S' * MIB, 'KernelSeed': b'K' * MIB + mail}
        images = []
        for name, raw in contents.items():
            source = self.dir / name
            source.write_bytes(raw)
            images.append({'name': name, 'source': str(source), 'raw_bytes': len(raw),
                           'sha256': hashlib.sha256(raw).hexdigest()})
        pack_device.storage_manifest(images, self.package)
        os_fixture_dir = self.dir / 'os-fixture'
        os_fixture_dir.mkdir()
        self.sealed_os, _, self.os_meta = test_combined_apfs.make_sealed_os_fixture(os_fixture_dir)
        self.data_src = self.dir / 'data-src'
        test_combined_apfs.populate_data_dir(self.data_src)
        system = {'build': '24C101', 'images': {
            'OS': {'sealed': {'root_hash': self.os_meta['root_hash']}, 'sha256': images[0]['sha256']},
            'Cryptex1,SystemOS': {'sha256': images[0]['sha256']}}}
        boot = self.dir / 'boot.img'
        boot.write_bytes(b'boot')
        (self.dir / 'image.json').write_text(json.dumps({
            'system_build': '24C101', 'data_logical_bytes': SIZE, 'data_uuid': UUID, 'image': str(boot),
            'image_sha256': hashlib.sha256(b'boot').hexdigest(), 'ram_seed_sha256': images[1]['sha256']}))
        for name, value in (('OUTPUT', self.dir), ('BUILD', self.dir), ('SYSTEM', system),
                            ('storage', lambda: self.profile)):
            patcher = patch.object(install_system, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.new_data = self.data('combined', UUID)
        self.boundary = 64 * MIB
        self.device = Device(self.dir / 'partition', self.boundary + SIZE + MIB)
        self.addCleanup(self.device.file.close)
        # An Android partition starts with encrypted data, not zeroes.
        os.pwrite(self.device.file.fileno(), b'\xa5' * 4096, 0)
        os.pwrite(self.device.file.fileno(), b'\xa5' * 4096, self.boundary)

    def data(self, name, identity):
        image, record = self.dir / f'{name}.img', self.dir / f'{name}.json'
        res = make_combined_apfs.build_combined(
            str(self.sealed_os),
            target_blocks=SIZE // 4096,
            data_uuid=identity,
            out_path=str(image),
            data_dir=str(self.data_src),
            when=1700000000,
        )
        record.write_text(json.dumps(res))
        return image, record

    def install(self, write=True, new_data=None):
        with contextlib.redirect_stdout(io.StringIO()):
            install_system.install(self.device, self.package, write, new_data)

    def test_first_install_writes_data_first_and_the_manifest_last(self):
        self.install(new_data=self.new_data)
        self.assertEqual(self.device.writes[0], self.boundary)
        self.assertEqual(self.device.writes[-1], 0)
        self.assertEqual(self.device.page(0), (self.package / 'root_manifest.bin').read_bytes())
        for offset, length in json.loads(self.new_data[1].read_text())['flash_extents']:
            with self.new_data[0].open('rb') as stream:
                stream.seek(offset)
                self.assertEqual(self.device.checksum(self.boundary + offset, length),
                                 hashlib.sha256(stream.read(length)).hexdigest())

    def test_an_update_after_the_first_install_keeps_data_and_clock(self):
        self.install(new_data=self.new_data)
        header = bytearray(self.device.page(0))
        header[1024:1048] = b'clock calibration bytes!'
        header[4064:] = hashlib.sha256(header[:4064]).digest()
        os.pwrite(self.device.file.fileno(), header, 0)
        self.device.writes.clear()
        self.install()
        self.assertEqual(self.device.page(0)[1024:1048], b'clock calibration bytes!')
        self.assertTrue(all(at < self.boundary for at in self.device.writes))

    def test_dry_run_writes_nothing(self):
        self.install(write=False, new_data=self.new_data)
        self.assertEqual(self.device.writes, [])

    def test_an_interrupted_first_install_is_not_bootable_and_can_be_repeated(self):
        extents = json.loads(self.new_data[1].read_text())['flash_extents']
        total_steps = len(extents) + 3  # extents + SystemOS + KernelSeed + manifest
        for step in range(total_steps):
            with self.subTest(step=step):
                (self.package / 'install-progress.json').unlink(missing_ok=True)
                self.device.writes.clear()
                self.device.fail_at = step
                with self.assertRaises(OSError):
                    self.install(new_data=self.new_data)
                self.assertNotEqual(self.device.page(0)[:8], b'SHNGROOT')
        # The last attempt stopped before the manifest: only Data and the manifest are written again.
        self.device.writes.clear()
        self.device.fail_at = -1
        self.install(new_data=self.new_data)
        self.assertEqual(self.device.writes, [self.boundary + off for off, _ in extents] + [0])
        self.assertEqual(self.device.page(0)[:8], b'SHNGROOT')

    def test_first_install_refuses_an_existing_installation(self):
        self.install(new_data=self.new_data)
        self.device.writes.clear()
        with self.assertRaisesRegex(ValueError, 'already installed'):
            self.install(new_data=self.new_data)
        self.assertEqual(self.device.writes, [])

    def test_an_update_refuses_an_empty_partition(self):
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(self.device.writes, [])

    def test_first_install_refuses_another_volume_or_bad_extents(self):
        other = self.data('other', 'FFFFFFFF-89AB-CDEF-0123-456789ABCDEF')
        with self.assertRaisesRegex(ValueError, 'storage/system profile'):
            self.install(new_data=other)
        record = json.loads(self.new_data[1].read_text())
        for bad_record in (
            {**record, 'logical_bytes': SIZE + 4096},
            {**record, 'volume0': {**record['volume0'], 'root_hash': '00' * 32}},
            {**record, 'volume1': {**record['volume1'], 'role': 0x1}},
        ):
            bad = self.dir / 'bad.json'
            bad.write_text(json.dumps(bad_record))
            with self.subTest(bad_record=bad_record['logical_bytes']), self.assertRaises(ValueError):
                self.install(new_data=(self.new_data[0], bad))
        self.assertEqual(self.device.writes, [])


if __name__ == '__main__':
    unittest.main()
