import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import adt
import collect_inputs

PROFILE = {'data_logical_bytes': 64 << 30,
           'data_volume_uuid': '01234567-89AB-CDEF-0123-456789ABCDEF',
           'userdata_tail_reserve_bytes': 1 << 20}


class CollectInputsTests(unittest.TestCase):
    def test_board_record_matches_profile_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / 'storage.json'
            profile.write_text(json.dumps(PROFILE))
            record = collect_inputs.board_record(profile)
            self.assertEqual(record, {
                'storage_profile_sha256': hashlib.sha256(profile.read_bytes()).hexdigest(),
                'data_logical_bytes': PROFILE['data_logical_bytes'],
                'data_uuid': PROFILE['data_volume_uuid']})

    def test_board_record_rejects_bad_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / 'storage.json'
            for bad in ({**PROFILE, 'data_logical_bytes': 4095},
                        {**PROFILE, 'data_logical_bytes': True},
                        {**PROFILE, 'data_volume_uuid': 'not-a-uuid'},
                        {**PROFILE, 'data_volume_uuid': PROFILE['data_volume_uuid'].lower()},
                        {**PROFILE, 'data_volume_uuid': PROFILE['data_volume_uuid'].replace('-', '')},
                        {**PROFILE, 'data_volume_uuid': '{' + PROFILE['data_volume_uuid'] + '}'},
                        {**PROFILE, 'userdata_tail_reserve_bytes': 0},
                        {**PROFILE, 'userdata_tail_reserve_bytes': 2 << 20},
                        {k: v for k, v in PROFILE.items() if k != 'userdata_tail_reserve_bytes'}):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    profile.write_text(json.dumps(bad))
                    collect_inputs.board_record(profile)

    def test_identity_tree_round_trip(self):
        seed = 0x0123456789ABCDEF
        tree, _ = adt.read_adt(adt.write_adt(collect_inputs.identity_tree(seed)))
        chosen = next(node[0] for node in tree[1] if node[0]['name'] == b'chosen\0')
        self.assertEqual(chosen['unique-chip-id'], seed.to_bytes(8, 'little'))
        self.assertEqual(list(tree[0]), [])

    def test_seed_parsing(self):
        self.assertEqual(collect_inputs.parse_seed(' 0xAbC \n'), 0xABC)
        self.assertEqual(collect_inputs.parse_seed('1'), 1)
        for text in ('', 'xyz', '0', '10000000000000000', '0x'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                collect_inputs.parse_seed(text)

    def test_identity_cli_never_echoes_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'inputs'
            stdout = io.StringIO()
            with patch('sys.stdin', io.StringIO('cafebabe1234\n')), patch('sys.stdout', stdout):
                collect_inputs.main(['--output-dir', str(out), 'identity'])
            self.assertEqual(stdout.getvalue().strip(), str(out / 'identity.adt'))
            self.assertNotIn('cafebabe', stdout.getvalue())
            self.assertEqual((out / 'identity.adt').stat().st_mode & 0o777, 0o600)
            tree, _ = adt.read_adt((out / 'identity.adt').read_bytes())
            chosen = next(node[0] for node in tree[1] if node[0]['name'] == b'chosen\0')
            self.assertEqual(chosen['unique-chip-id'], (0xCAFEBABE1234).to_bytes(8, 'little'))

    def test_identity_cli_rejects_bad_seed_without_echo(self):
        with tempfile.TemporaryDirectory() as tmp:
            stderr = io.StringIO()
            with patch('sys.stdin', io.StringIO('private-value\n')), patch('sys.stderr', stderr), \
                    self.assertRaises(SystemExit) as error:
                collect_inputs.main(['--output-dir', tmp, 'identity'])
            self.assertEqual(error.exception.code, 2)
            self.assertNotIn('private-value', stderr.getvalue())
            self.assertFalse((Path(tmp) / 'identity.adt').exists())

    def test_cli_reports_unwritable_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            blocked = Path(tmp) / 'file'
            blocked.write_text('')
            stderr = io.StringIO()
            with patch('sys.stderr', stderr), self.assertRaises(SystemExit) as error:
                collect_inputs.main(['--output-dir', str(blocked), 'board'])
            self.assertEqual(error.exception.code, 2)
            self.assertIn(str(blocked), stderr.getvalue())

    def test_board_cli_uses_tracked_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            with patch('sys.stdout', io.StringIO()):
                collect_inputs.main(['--output-dir', tmp, 'board'])
            record = json.loads((out / 'board.json').read_text())
            tracked = Path(__file__).resolve().parents[1] / 'profiles/storage.json'
            self.assertEqual(record, collect_inputs.board_record(tracked))


if __name__ == '__main__':
    unittest.main()
