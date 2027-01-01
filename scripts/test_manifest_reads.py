import json
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import marble_xigua
import target
import update_upstream


class ManifestReads(unittest.TestCase):
    def test_system(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(target.marble_workspace, 'DEVICE', Path(tmp)):
            (Path(tmp) / 'board.toml').write_text('')
            with self.assertRaisesRegex(RuntimeError, 'system.json'):
                runpy.run_path(target.__file__)

    def test_storage(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(target, 'INPUTS', Path(tmp)), \
                patch.object(target, 'STORAGE', Path(tmp) / 'storage.json'):
            board = Path(tmp) / 'board.json'
            board.write_bytes(b'\xff')
            with self.assertRaisesRegex(RuntimeError, 'board.json'):
                target.storage()
            board.write_text('{}')
            with self.assertRaisesRegex(RuntimeError, 'storage.json'):
                target.storage()
            profile = Path(tmp) / 'storage.json'
            profile.write_text(json.dumps({'build': '24C101', 'data_logical_bytes': 68719476736,
                                           'data_volume_uuid': '01234567-89AB-CDEF-0123-456789ABCDEF',
                                           'userdata_tail_reserve_bytes': 1 << 20}))
            record = {'storage_profile_sha256': target.digest(profile), 'data_logical_bytes': 68719476736,
                      'data_uuid': '01234567-89ab-cdef-0123-456789abcdef'}
            board.write_text(json.dumps(record))
            with self.assertRaisesRegex(ValueError, 'Data identity'):
                target.storage()
            record['data_uuid'] = '01234567-89AB-CDEF-0123-456789ABCDEF'
            board.write_text(json.dumps(record))
            self.assertEqual(target.storage()['data_logical_bytes'], 68719476736)

    def test_xigua(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(marble_xigua, 'MANIFEST', root / 'UPSTREAM.json'), \
                    self.assertRaisesRegex(RuntimeError, 'UPSTREAM.json'):
                marble_xigua.stage_xigua(root, root)
            self.assertFalse((root / 'xigua').exists())

    def test_upstream(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(sys, 'argv', ['update_upstream']), \
                patch.object(update_upstream, 'DEVICE', Path(tmp)), patch.object(update_upstream, 'OUTPUT', Path(tmp)):
            registry = Path(tmp) / 'upstream_revisions.json'
            registry.write_text('{')
            with self.assertRaisesRegex(RuntimeError, registry.name):
                update_upstream.main()
            registry.write_text('{"repositories": []}')
            (Path(tmp) / 'source_origins.json').write_text('{')
            with self.assertRaisesRegex(RuntimeError, 'source_origins.json'):
                update_upstream.main()
