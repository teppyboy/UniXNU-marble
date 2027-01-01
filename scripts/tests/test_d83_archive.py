import json
import os
import subprocess
import unittest
from pathlib import Path

from scripts import d83_archive as archive


@unittest.skipUnless(os.getenv('D83_BUILD'), 'set D83_BUILD to the private evidence build directory')
class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.build = Path(os.environ['D83_BUILD'])

    def test_real_members(self):
        for profile, count in [('probe', 25), ('probe-bt', 32)]:
            a, b = [archive.generate(self.build, profile) for _ in range(2)]
            self.assertEqual(a.read_bytes(), b.read_bytes())
            manifest = json.loads(a.with_suffix('.json').read_text())
            names = [row['member'] for row in manifest['members']]
            self.assertEqual(len(names), count)
            self.assertIn('VtParavirt.late.o', names)
            self.assertNotIn('VtParavirt.o', names)
            listed = subprocess.check_output(['ar', 't', a], text=True).splitlines()
            self.assertIn(listed, [names, ['__.SYMDEF', *names]])
            for row in manifest['members']:
                data = subprocess.check_output(['ar', 'p', a, row['member']])
                self.assertEqual(data, (self.build/'boot-archive'/profile/'build/kernel'/row['member']).read_bytes())

    def test_reject_donors(self):
        rows = archive.inventory(self.build, 'probe')
        for invalid in [rows[::-1], rows + rows[:1], rows[:-1],
                        [dict(rows[0], object_sha256=rows[1]['object_sha256']), *rows[1:]],
                        archive.inventory(self.build, 'probe-bt')]:
            with self.assertRaises(ValueError):
                archive.validate('probe', invalid)
        with self.assertRaises(ValueError):
            archive.inventory(self.build, 'iPhone12,1')
