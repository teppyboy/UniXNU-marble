import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_marble_mesa as mesa


class HostToolchain(unittest.TestCase):
    def test_native_file_uses_macos_sdk_and_reports_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            host = Path(tmp) / 'mesa-host'
            with patch.object(mesa, 'xcrun', side_effect=lambda *args, sdk: f'/{sdk}/{args[-1]}'):
                path, changed = mesa.host_native_file(host)
                self.assertTrue(changed)
                self.assertEqual(mesa.host_native_file(host), (path, False))
            text = path.read_text()
            self.assertIn("cpp = '/macosx/clang++'", text)
            self.assertIn("cpp_link_args = ['-isysroot', '/macosx/--show-sdk-path']", text)
            with patch.object(mesa, 'xcrun', side_effect=lambda *args, sdk: f'/other/{args[-1]}'):
                self.assertEqual(mesa.host_native_file(host), (path, True))


if __name__ == '__main__':
    unittest.main()
