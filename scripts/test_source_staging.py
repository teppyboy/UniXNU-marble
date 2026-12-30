import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import marble_sources as sources


class StagingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(sources, 'DEVICE', self.root))
        (self.root / 'shared/sources/demo').mkdir(parents=True)
        (self.root / 'profiles').mkdir()
        self.dest = self.root / 'stage'
        self.dest.mkdir()
        self.inventory = self.root / '.stage.source-files.json'

    def test_inputs(self):
        for name, call in [('source_origins.json', sources.build_source_revision),
                           ('profiles/references.json', lambda: sources.stage_shared_stack(self.dest))]:
            path = self.root / name
            for data in (None, b'{', b'\xff', b'[]', b'{}', b'{"sources":[null]}'):
                if data is not None:
                    path.write_bytes(data)
                with self.subTest(name=name, data=data), self.assertRaisesRegex(RuntimeError, name):
                    call()
        (self.root / 'source_origins.json').write_text(json.dumps({
            'sources': [{'name': 'shared-build', 'upstream_commit': 'a' * 40}]}))
        self.assertEqual(sources.build_source_revision(), 'a' * 40)
        with self.assertRaisesRegex(RuntimeError, 'missing'):
            sources.source_revision('missing')

    def test_invalid_revisions(self):
        (self.root / 'source_origins.json').write_text(
            '{"sources":[{"name":"shared-build","upstream_commit":"abc"}]}')
        with self.assertRaisesRegex(RuntimeError, 'source_origins.json'):
            sources.build_source_revision()
        (self.root / 'profiles/references.json').write_text('{"xnu":["url","not-a-pin"]}')
        with self.assertRaisesRegex(RuntimeError, 'references.json'):
            sources.stage_shared_stack(self.dest)

    def test_inventory_validation_precedes_deletion(self):
        outside = self.root / 'outside'
        outside.touch()
        stale = self.dest / 'stale'
        stale.touch()
        (self.dest / 'link').symlink_to(self.root)
        for data in ['{', '{}', '[1]', '["."]', '["stale", "../outside"]',
                     '["link/outside"]', json.dumps([str(outside)])]:
            self.inventory.write_text(data)
            with self.subTest(data=data), self.assertRaisesRegex(RuntimeError, 'source-files.json'):
                sources.stage_shared('demo', self.dest)
            self.assertTrue(outside.exists() and stale.exists())
            self.assertEqual(self.inventory.read_text(), data)

    def test_destination_symlink(self):
        alias = self.root / 'alias'
        alias.symlink_to(self.dest)
        (self.root / '.alias.source-files.json').write_text('["victim"]')
        victim = self.dest / 'victim'
        victim.touch()
        with self.assertRaisesRegex(RuntimeError, 'source-files.json'):
            sources.stage_shared('demo', alias)
        self.assertTrue(victim.exists())

    def test_inventory_symlink(self):
        self.inventory.symlink_to(self.root / 'missing')
        with self.assertRaisesRegex(RuntimeError, 'source-files.json'):
            sources.stage_shared('demo', self.dest)

    def test_cleanup_unlinks_only_leaf(self):
        target = self.root / 'target'
        target.touch()
        leaf = self.dest / 'leaf'
        leaf.symlink_to(target)
        self.inventory.write_text('["leaf"]')
        sources.stage_shared('demo', self.dest)
        self.assertFalse(leaf.is_symlink())
        self.assertTrue(target.exists())
        self.assertEqual(self.inventory.read_text(), '[]\n')
