import json
import re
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

    def test_symlinked_destination_directory_rejected_for_file(self):
        source = self.root / 'shared/sources/demo'
        outside = self.root / 'outside'
        outside.mkdir()
        (source / 'dir').mkdir()
        (source / 'dir/file.txt').write_text('source')
        (outside / 'file.txt').write_text('outside')
        link = self.dest / 'dir'
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, re.escape(str(link))):
            sources.copy_sources(source, self.dest)
        self.assertEqual((outside / 'file.txt').read_text(), 'outside')
        self.assertTrue(link.is_symlink())

    def test_symlinked_destination_directory_rejected_for_source_symlink(self):
        source = self.root / 'shared/sources/demo'
        outside = self.root / 'outside'
        outside.mkdir()
        (source / 'dir').mkdir()
        (source / 'target').write_text('target')
        (source / 'dir/link').symlink_to(source / 'target')
        victim = outside / 'link'
        victim.write_text('outside')
        link = self.dest / 'dir'
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, re.escape(str(link))):
            sources.copy_sources(source, self.dest)
        self.assertEqual(victim.read_text(), 'outside')
        self.assertTrue(link.is_symlink())

    def test_nested_symlinked_destination_directory_rejected(self):
        source = self.root / 'shared/sources/demo'
        outside = self.root / 'outside'
        outside.mkdir()
        (source / 'deep/branch').mkdir(parents=True)
        (source / 'deep/branch/file.txt').write_text('source')
        (self.dest / 'deep').mkdir()
        link = self.dest / 'deep/branch'
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, re.escape(str(link))):
            sources.copy_sources(source, self.dest)
        self.assertFalse((outside / 'file.txt').exists())
        self.assertTrue(link.is_symlink())

    def test_validation_precedes_destination_mutation(self):
        source = self.root / 'shared/sources/demo'
        outside = self.root / 'outside'
        outside.mkdir()
        (source / 'target').write_text('target')
        (source / 'keep-link').symlink_to(source / 'target')
        (source / 'new.txt').write_text('new')
        (source / 'dir').mkdir()
        (source / 'dir/file.txt').write_text('source')
        existing = self.dest / 'keep-link'
        existing.write_text('existing')
        link = self.dest / 'dir'
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, re.escape(str(link))):
            sources.copy_sources(source, self.dest)
        self.assertEqual(existing.read_text(), 'existing')
        self.assertFalse((self.dest / 'new.txt').exists())
        self.assertFalse((outside / 'file.txt').exists())

    def test_source_symlinks_stage_and_restage(self):
        source = self.root / 'shared/sources/demo'
        (source / 'real').mkdir()
        (source / 'real/file.txt').write_text('data')
        (source / 'linkdir').symlink_to('real', target_is_directory=True)
        (source / 'file-link.txt').symlink_to('real/file.txt')
        for _ in range(2):
            sources.copy_sources(source, self.dest)
            self.assertTrue((self.dest / 'linkdir').is_symlink())
            self.assertEqual((self.dest / 'linkdir').readlink(), Path('real'))
            self.assertTrue((self.dest / 'file-link.txt').is_symlink())
            self.assertEqual((self.dest / 'real/file.txt').read_text(), 'data')
