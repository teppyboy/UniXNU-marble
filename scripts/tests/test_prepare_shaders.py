import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import prepare_shaders as shaders

QUARTZ = 'System/Library/Frameworks/QuartzCore.framework/default.metallib'


class PrepareShaders(unittest.TestCase):
    def test_clean_build_creates_the_runtime_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            top = Path(tmp)
            library = top / 'os' / QUARTZ
            library.parent.mkdir(parents=True)
            library.write_bytes(b'metallib')
            compiler = top / 'compiler'
            compiler.write_bytes(b'cc')
            root = top / 'build/runtime'

            def run(command, **kwargs):
                if '--out' in command:
                    Path(command[command.index('--out') + 1]).write_bytes(b'pack')
                return subprocess.CompletedProcess(command, 0, json.dumps({'cache_stores': 1}) + '\n', '')

            with patch.object(shaders, 'OS_VOLUME', top / 'os'), patch.object(shaders, 'INPUTS', top), \
                    patch.object(shaders.subprocess, 'run', side_effect=run):
                output = shaders.prepare(root, compiler)
            self.assertEqual(output.read_bytes(), b'pack')
            self.assertTrue((root / 'air-cache-system.json').is_file())


if __name__ == '__main__':
    unittest.main()
