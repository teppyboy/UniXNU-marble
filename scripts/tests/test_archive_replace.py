import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_board


class ArchiveReplace(unittest.TestCase):
    def test_duplicate_seed_is_rejected_before_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root/'seed.a'
            obj = root/'unit.o'
            subprocess.run(['cc', '-x', 'c', '-c', '-', '-o', obj], input=b'int unit;', check=True)
            subprocess.run(['ar', 'qc', archive, obj, obj], check=True)
            before = archive.read_bytes()
            obj.write_bytes(b'replacement')
            with self.assertRaisesRegex(ValueError, 'Duplicate archive member'):
                build_board.archive_replace(archive, [obj])
            self.assertEqual(archive.read_bytes(), before)
