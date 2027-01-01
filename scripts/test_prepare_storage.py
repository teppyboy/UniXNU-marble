import io
import json
import struct
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import prepare_storage

MIB = 1 << 20
GIB = 1 << 30


class StoragePreflightTests(unittest.TestCase):
    def setUp(self):
        self.storage = {'data_logical_bytes': GIB - 12*MIB,
                        'userdata_tail_reserve_bytes': MIB}
        self.system = {'images': {
            name: {'bytes': 2*MIB + 4096, 'zero_extent': {'length': MIB}}
            for name in ('OS', 'Cryptex1,SystemOS')
        }}
        profiles = {'storage.json': self.storage, 'system.json': self.system}
        self.enterContext(patch.object(Path, 'read_text', autospec=True,
                                       side_effect=lambda path, **kwargs: json.dumps(profiles[path.name])))
        for owner, method in ((Path, 'mkdir'), (Path, 'open'), (Path, 'write_bytes'),
                              (prepare_storage.subprocess, 'Popen')):
            self.enterContext(patch.object(owner, method, side_effect=AssertionError(method)))
        self.enterContext(patch('sys.stderr', new_callable=io.StringIO))

    def test_malformed_profile_stops_before_side_effects(self):
        with patch.object(Path, 'read_text', return_value='{'), self.assertRaisesRegex(
                RuntimeError, r'storage\.json: cannot read JSON'):
            prepare_storage.parse_args(['--serial', 'dummy', '--cache', 'synthetic', '--size-gib', '1'])

    def test_each_packed_window_rounds_up_independently(self):
        # Combined container places OS inside Data; SHNGROOT holds SystemOS + KernelSeed only.
        # Header (1 MiB), SystemOS (2 MiB rounded), KernelSeed (2 MiB), clearance (4 MiB), tail (1 MiB) = 10 MiB.
        self.assertEqual(prepare_storage.minimum_bytes(self.storage, self.system), GIB - 2*MIB)
        self.system['images']['Cryptex1,SystemOS']['bytes'] -= 4096
        self.assertEqual(prepare_storage.minimum_bytes(self.storage, self.system), GIB - 3*MIB)

    def test_sealed_os_record_sets_the_packed_size(self):
        self.system['images']['OS'] = {
            'bytes': 4*MIB, 'sha256': 'unsealed',
            'zero_extent': {'offset': MIB, 'length': MIB},
            'sealed': {'bytes': 4*MIB, 'sha256': 'sealed',
                       'zero_extent': {'offset': 2*MIB, 'length': 2*MIB}},
        }
        # Combined container uses combined_logical_bytes when present; OS size does not add a SHNGROOT window.
        self.storage['combined_logical_bytes'] = GIB - 10*MIB
        self.assertEqual(prepare_storage.minimum_bytes(self.storage, self.system), GIB)

    def test_sealed_record_without_zero_extent(self):
        self.system['images']['Cryptex1,SystemOS'] = {
            'bytes': 4*MIB, 'sha256': 'sysos', 'zero_extent': None}
        # SystemOS full 4 MiB + 8 MiB header/KernelSeed/clearance/tail + Data (GIB - 12 MiB) = GIB.
        self.assertEqual(prepare_storage.minimum_bytes(self.storage, self.system), GIB)

    def test_exact_fit_and_one_block_short(self):
        argv = ['--serial', 'dummy', '--cache', 'synthetic', '--size-gib', '1']
        self.storage['combined_logical_bytes'] = GIB - 10*MIB
        self.assertEqual(prepare_storage.parse_args(argv).size_gib, 1)
        self.storage['combined_logical_bytes'] += 4096
        with self.assertRaises(SystemExit) as error:
            prepare_storage.parse_args(argv)
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(prepare_storage.parse_args(argv[:-1] + ['2']).size_gib, 2)

    def test_missing_or_invalid_arguments(self):
        cache = ['--cache', 'synthetic']
        device = ['--serial', 'dummy']
        size = ['--size-gib', '1']
        for argv in (cache + size, device + size, cache + device,
                     cache + size + ['--serial', ' '],
                     cache + device + ['--size-gib', '0'],
                     cache + device + ['--size-gib', '-1']):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as error:
                prepare_storage.parse_args(argv)
            self.assertEqual(error.exception.code, 2)

    def test_main_stops_at_preflight(self):
        self.storage['combined_logical_bytes'] = GIB - 10*MIB + 4096
        argv = ['prepare_storage.py', '--serial', 'dummy', '--cache', 'synthetic', '--size-gib', '1']
        with patch('sys.argv', argv), self.assertRaises(SystemExit) as error:
            prepare_storage.main()
        self.assertEqual(error.exception.code, 2)


class StoragePlanTests(unittest.TestCase):
    # Measured 128 GB phone geometry: userdata 3,107,328..30,640,122, 27,532,795 blocks.
    FIRST = 3107328
    LAST = 30640122
    OLD_BLOCKS = 112774328320 // 4096

    def test_128gb_profile_fits_after_userdata(self):
        floor = 16188*MIB + 64*GIB
        self.assertEqual(prepare_storage.check_device_fit(self.FIRST, self.LAST, floor), 112774328320)
        with self.assertRaisesRegex(RuntimeError, 'exceeds the space after Android userdata'):
            prepare_storage.check_device_fit(self.FIRST, self.LAST, 274672386048)

    def test_80gib_plan_leaves_25gib_android_userdata(self):
        plan = prepare_storage.plan_allocation(self.FIRST, self.LAST, self.LAST, 80,
                                               self.OLD_BLOCKS, 2048, 16188*MIB + 64*GIB)
        self.assertEqual(plan, {
            'f2fs_old_blocks': self.OLD_BLOCKS, 'f2fs_request_blocks': 6557696,
            'f2fs_new_blocks': 6559227, 'userdata_first': self.FIRST,
            'userdata_old_last': self.LAST, 'userdata_new_last': 9666559,
            'unixnu_first': 9666560, 'unixnu_last': self.LAST, 'unixnu_bytes': 85907714048})
        self.assertEqual((plan['userdata_new_last'] + 1 - self.FIRST) * 4096, 26866614272)

    def test_ios_only_plan_covers_the_whole_userdata_range(self):
        plan = prepare_storage.plan_ios_only(
            self.FIRST, self.LAST, self.LAST, 16188*MIB + 64*GIB)
        self.assertEqual(plan, {
            'mode': 'ios-only', 'userdata_first': self.FIRST,
            'userdata_old_last': self.LAST, 'unixnu_first': self.FIRST,
            'unixnu_last': self.LAST, 'unixnu_bytes': 112774328320})
        with self.assertRaisesRegex(RuntimeError, 'below the profile lower bound'):
            prepare_storage.plan_ios_only(self.FIRST, self.LAST, self.LAST, 112774328321)

    def test_ios_only_parse_args_needs_no_size(self):
        argv = ['--serial', 'dummy', '--cache', 'synthetic', '--mode', 'ios-only']
        self.assertEqual(prepare_storage.parse_args(argv).mode, 'ios-only')
        with self.assertRaises(SystemExit) as error:
            prepare_storage.parse_args(argv + ['--size-gib', '80'])
        self.assertEqual(error.exception.code, 2)
        with self.assertRaises(SystemExit) as error:
            prepare_storage.parse_args(['--serial', 'dummy', '--cache', 'synthetic'])
        self.assertEqual(error.exception.code, 2)

    def test_512_byte_sector_plan_uses_the_device_block_size(self):
        # The same 512-byte-sector disk: 8x as many blocks for the same bytes.
        first, last = self.FIRST * 8, (self.LAST + 1) * 8 - 1
        # old_blocks and section stay F2FS 4 KiB blocks, as read from the superblock.
        self.assertEqual(prepare_storage.check_device_fit(
            first, last, 64*GIB, 512), 112774328320)
        plan = prepare_storage.plan_allocation(
            first, last, last, 80, self.OLD_BLOCKS, 512, 16188*MIB + 64*GIB, 512)
        self.assertEqual(plan['unixnu_bytes'], (plan['unixnu_last'] - plan['unixnu_first'] + 1) * 512)
        self.assertEqual(plan['unixnu_bytes'] // GIB, 80)
        self.assertEqual(plan['unixnu_first'] % (MIB // 512), 0)
        self.assertEqual((plan['userdata_new_last'] + 1) % (MIB // 512), 0)
        # Same bytes as the 4096-byte plan for the same disk.
        base = prepare_storage.plan_allocation(
            self.FIRST, self.LAST, self.LAST, 80, self.OLD_BLOCKS, 512, 16188*MIB + 64*GIB, 4096)
        self.assertEqual(plan['unixnu_bytes'], base['unixnu_bytes'])
        self.assertEqual(plan['f2fs_new_blocks'], base['f2fs_new_blocks'])
        self.assertEqual(plan['unixnu_first'], base['unixnu_first'] * 8)

    def test_plan_rejects_unallocatable_or_undersized_partitions(self):
        with self.assertRaisesRegex(RuntimeError, 'exceeds the space'):
            prepare_storage.plan_allocation(self.FIRST, self.LAST, self.LAST, 120,
                                            self.OLD_BLOCKS, 2048, MIB)
        with self.assertRaisesRegex(RuntimeError, 'below the profile lower bound'):
            prepare_storage.plan_allocation(self.FIRST, self.LAST, self.LAST, 80,
                                            self.OLD_BLOCKS, 2048, 85907714049)
        with self.assertRaisesRegex(RuntimeError, 'must shrink'):
            prepare_storage.plan_allocation(self.FIRST, self.LAST, self.LAST, 1,
                                            1024, 2048, MIB)


class GptPatchTests(unittest.TestCase):
    SECTOR = 4096
    COUNT = 64

    def build(self):
        blocks = prepare_storage.gpt_blocks(self.SECTOR, self.COUNT * 128)
        primary = bytearray((2 + blocks) * self.SECTOR)
        backup = bytearray((1 + blocks) * self.SECTOR)
        for data, at in ((primary, self.SECTOR), (backup, blocks * self.SECTOR)):
            struct.pack_into('<8sIIIIQQQQ16sQIII', data, at, b'EFI PART', 0x10000, 92, 0, 0,
                             1, 0, 6, 100, bytes(16), 2, self.COUNT, 128, 0)
        entries = bytearray(self.COUNT * 128)
        entries[:16] = b'\x01' * 16
        entries[16:32] = b'\x02' * 16
        struct.pack_into('<QQ', entries, 32, 3107328, 30640122)
        return blocks, bytes(primary), bytes(backup), entries

    def test_identity_accepts_a_slice_of_the_mutable_entry_table(self):
        guid = bytes(range(16))
        self.assertEqual(prepare_storage.device_identity(guid, 4096, 4096, 6, bytearray(guid)),
                         prepare_storage.device_identity(guid, 4096, 4096, 6, guid))

    def test_gpt_region_size_follows_the_sector_size(self):
        self.assertEqual(prepare_storage.gpt_blocks(4096, 64 * 128), 4)
        self.assertEqual(prepare_storage.gpt_blocks(512, 64 * 128), 32)

    def test_patch_places_both_copies_and_recomputes_the_crcs(self):
        blocks, primary, backup, entries = self.build()
        new_primary, new_backup = prepare_storage.patch_gpt(
            primary, backup, self.SECTOR, entries, 0, 1, 999, 1000, 2000, True)
        table = bytes(entries)
        self.assertEqual(len(new_primary), (2 + blocks) * self.SECTOR)
        self.assertEqual(len(new_backup), (1 + blocks) * self.SECTOR)
        self.assertEqual(new_primary[2 * self.SECTOR:2 * self.SECTOR + len(table)], table)
        self.assertEqual(new_backup[:len(table)], table)
        self.assertEqual(new_primary[:self.SECTOR], primary[:self.SECTOR])
        for region, at in ((new_primary, self.SECTOR), (new_backup, blocks * self.SECTOR)):
            self.assertEqual(struct.unpack_from('<I', region, at + 88)[0], zlib.crc32(table))
            check = bytearray(region[at:at + 92])
            struct.pack_into('<I', check, 16, 0)
            self.assertEqual(struct.unpack_from('<I', region, at + 16)[0], zlib.crc32(check))
        self.assertEqual(struct.unpack_from('<Q', table, 40)[0], 999)
        self.assertEqual(struct.unpack_from('<QQ', table, 128 + 32), (1000, 2000))
        self.assertEqual(table[128 + 56:128 + 68], 'unixnu'.encode('utf-16le'))


if __name__ == '__main__':
    unittest.main()
