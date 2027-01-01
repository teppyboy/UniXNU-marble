import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_marble_haptics as haptics


class BuildFlagTests(unittest.TestCase):
    def command(self, diagnostics=None, env=None):
        with tempfile.TemporaryDirectory() as temporary, \
                patch.dict('os.environ', env or {}, clear=True), \
                patch.object(haptics.subprocess, 'run') as run, \
                patch.object(haptics.plistlib, 'dumps', return_value=b'plist'):
            haptics.compile_driver(Path(temporary), Path('/ios'), Path('/mac'), diagnostics)
            return run.call_args.args[0]

    def test_diagnostics_off_by_default(self):
        command = self.command()
        self.assertIn('-DMARBLE_VIRTUAL_ACTUATOR=1', command)
        self.assertNotIn('-DMARBLE_HAPTIC_SERVER_DIAGNOSTICS', command)

    def test_diagnostics_flag_opt_in(self):
        self.assertIn('-DMARBLE_HAPTIC_SERVER_DIAGNOSTICS', self.command(True))
        self.assertIn('-DMARBLE_HAPTIC_SERVER_DIAGNOSTICS',
                      self.command(env={'MARBLE_HAPTIC_SERVER_DIAGNOSTICS': '1'}))
        self.assertNotIn('-DMARBLE_HAPTIC_SERVER_DIAGNOSTICS',
                         self.command(False, {'MARBLE_HAPTIC_SERVER_DIAGNOSTICS': '1'}))
