import io
import json
import unittest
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
        # Header, two 2 MiB windows, rounded KernelSeed, clearance and tail total 12 MiB.
        self.assertEqual(prepare_storage.minimum_bytes(self.storage, self.system), GIB)
        self.system['images']['OS']['bytes'] -= 4096
        self.assertEqual(prepare_storage.minimum_bytes(self.storage, self.system), GIB - MIB)

    def test_exact_fit_and_one_block_short(self):
        argv = ['--serial', 'dummy', '--cache', 'synthetic', '--size-gib', '1']
        self.assertEqual(prepare_storage.parse_args(argv).size_gib, 1)
        self.storage['data_logical_bytes'] += 4096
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
        self.storage['data_logical_bytes'] += 4096
        argv = ['prepare_storage.py', '--serial', 'dummy', '--cache', 'synthetic', '--size-gib', '1']
        with patch('sys.argv', argv), self.assertRaises(SystemExit) as error:
            prepare_storage.main()
        self.assertEqual(error.exception.code, 2)


if __name__ == '__main__':
    unittest.main()
