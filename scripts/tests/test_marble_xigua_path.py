import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import marble_xigua


class SdxSourcePath(unittest.TestCase):
    def test_default_sdx_source_is_in_the_workspace(self):
        calls = []

        def stop(args, **kwargs):
            calls.append(args)
            raise RuntimeError('stop')

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('MARBLE_SDX70', None)
            with patch.object(marble_xigua, 'stage_xigua', lambda *args: None), \
                    patch.object(marble_xigua.subprocess, 'check_output', stop), \
                    self.assertRaisesRegex(RuntimeError, 'stop'):
                marble_xigua.prepare_bridge(Path('/nonexistent/qcom'), Path('/nonexistent/out'))
        self.assertEqual(calls[0][:2], ['git', '-C'])
        self.assertEqual(str(calls[0][2]),
                         str(marble_xigua.WORKSPACE / 'work/upstream/QcomSdx70Baseband'))


if __name__ == '__main__':
    unittest.main()
