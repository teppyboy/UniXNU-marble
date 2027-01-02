import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_device as build


class BuildParsing(unittest.TestCase):
    def test_invalid_bindings_identify_source(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'test.json'
            path.write_text('{\n!')
            with self.assertRaises(json.JSONDecodeError) as error:
                build.stock_bindings(SimpleNamespace(RECORDS=path.parent), 'test')
            self.assertIn(str(path), str(error.exception))
            self.assertEqual((error.exception.lineno, error.exception.colno), (2, 1))

    def test_boot_archive_without_seed(self):
        with tempfile.TemporaryDirectory() as root:
            inputs, work = Path(root) / 'inputs', Path(root) / 'work'
            (inputs / 'kernel').mkdir(parents=True)
            work.mkdir()
            stale = work / 'libMarbleBoot.a'
            stale.write_bytes(b'stale')
            stage = work / 'stage'
            stage.mkdir()
            with patch.object(build, 'INPUTS', inputs), patch.object(build, 'work', work):
                build._seed_archives()
                self.assertEqual(stale.read_bytes(), b'stale')
                staged = build._prepare_staged_archive('libMarbleBoot.a', stage)
                self.assertFalse(staged.exists())
                obj = work / 'unit.o'
                subprocess.run(['cc', '-x', 'c', '-c', '-', '-o', obj], input=b'int unit;', check=True)
                build.board.archive_replace(staged, [obj])
                members = subprocess.check_output(['ar', 't', staged], text=True).splitlines()
                self.assertIn('unit.o', members)

    def test_boot_seed_resets_archive(self):
        with tempfile.TemporaryDirectory() as root:
            inputs, work = Path(root) / 'inputs', Path(root) / 'work'
            (inputs / 'kernel').mkdir(parents=True)
            work.mkdir()
            seed = inputs / 'kernel/libMarbleBoot.a'
            seed.write_bytes(b'seed')
            target = work / 'libMarbleBoot.a'
            target.write_bytes(b'stale')
            stage = work / 'stage'
            stage.mkdir()
            with patch.object(build, 'INPUTS', inputs), patch.object(build, 'work', work):
                build._seed_archives()
                self.assertEqual(target.read_bytes(), b'stale')
                staged = build._prepare_staged_archive('libMarbleBoot.a', stage)
            self.assertEqual(staged.read_bytes(), b'seed')

    def test_invalid_resigned_hash(self):
        old = 'CDHash=' + 'a' * 40 + '\nIdentifier=test\nPage size=4096'
        files = {'addon': (0o755, b'\xcf\xfa\xed\xfe')}
        with tempfile.TemporaryDirectory() as root, patch.object(build, 'runtime', Path(root)), \
                patch.object(build.subprocess, 'run') as run:
            for suffix in ('', '\nCDHash=bad'):
                run.side_effect = [Mock(returncode=0, stderr=old), Mock(returncode=0, stdout=b''),
                                   Mock(returncode=0), Mock(returncode=0),
                                   Mock(returncode=0, stderr='Page size=16384' + suffix)]
                with self.assertRaisesRegex(RuntimeError, 'CDHash.*addon'):
                    build.resign_addon_binaries(files, {}, 16384)
