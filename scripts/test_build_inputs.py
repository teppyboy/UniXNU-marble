"""The build CLI should report missing local inputs together, before loading the SDK."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class BuildInputsTests(unittest.TestCase):
    def test_partial_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            inputs = Path(tmp)/'inputs'
            (inputs/'system/os').mkdir(parents=True)
            (inputs/'identity.adt').mkdir()  # A directory is not a valid identity file.
            (inputs/'system/cryptex').symlink_to('missing-volume')
            for flags in ([], ['--bluetooth']):
                result = subprocess.run([sys.executable, Path(__file__).with_name('marble.py'),
                                         'build', *flags], env=dict(os.environ, MARBLE_OUTPUT=tmp),
                                        text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('Traceback', result.stderr)
                for name in ('sdk/marble-boot/obj/MarbleCpu.command.json', 'identity.adt',
                             'system/cryptex', 'runtime/runtime.gpuaddon', 'firmware/slpi2.mbn'):
                    self.assertIn(name, result.stderr)
                self.assertNotIn('system/os', result.stderr)
