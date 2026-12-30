import json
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

    def test_invalid_resigned_hash(self):
        old = 'CDHash=' + 'a' * 40 + '\nIdentifier=test\nPage size=4096'
        files = {'addon': (0o755, b'\xcf\xfa\xed\xfe')}
        with tempfile.TemporaryDirectory() as root, patch.object(build, 'runtime', Path(root)), \
                patch.object(build.subprocess, 'run') as run:
            for suffix in ('', '\nCDHash=bad'):
                run.side_effect = [Mock(stderr=old), Mock(stdout=b''), None, None,
                                   Mock(stderr='Page size=16384' + suffix)]
                with self.assertRaisesRegex(RuntimeError, 'CDHash.*addon'):
                    build.resign_addon_binaries(files, {}, 16384)
