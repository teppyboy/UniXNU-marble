import subprocess
import tempfile
import unittest
from pathlib import Path

import build_firmware


class ApplyPatchTests(unittest.TestCase):
    def test_patch_inside_git_checkout(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo = root / 'repo'
        stage = repo / 'stage'
        stage.mkdir(parents=True)
        (stage / 'file.txt').write_text('before\n')
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        patch = root / 'change.patch'
        patch.write_text('--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-before\n+after\n')
        build_firmware.apply_patch(stage, patch)
        self.assertEqual((stage / 'file.txt').read_text(), 'after\n')
