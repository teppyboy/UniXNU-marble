import plistlib
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import marble_native_metal as metal


class BundleTests(unittest.TestCase):
    def test_build_plugin_writes_bundle_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mesa_src, mesa_bld = root / 'mesa-source', root / 'mesa-build'
            mesa_src.mkdir()
            for rel in metal.MESA_LIBS:
                path = mesa_bld / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            commands = []

            def run(args):
                commands.append(args)
                if '-o' in args:
                    out = Path(args[args.index('-o') + 1])
                    out.write_bytes(struct.pack('<3I', 0xfeedfacf, 0x100000c, 2) + bytes(32))

            with patch.object(metal, 'MESA_SRC', mesa_src), patch.object(metal, 'MESA_BLD', mesa_bld), \
                    patch.object(metal, 'build_rust_ffi', return_value=root / 'ffi.a'), \
                    patch.object(metal, 'compile_cpp_objects', return_value=[]), \
                    patch.object(metal, 'run', side_effect=run), \
                    patch.object(metal.subprocess, 'check_output',
                                 side_effect=[str(root / 'sdk'), 'otool -L:\n']):
                bundle = metal.build_plugin(root / 'out')
            info = plistlib.loads((bundle / 'Info.plist').read_bytes())
            self.assertEqual(info, {
                'CFBundleIdentifier': 'org.blu-sharky.NativeAdrenoMetal',
                'CFBundleExecutable': 'NativeAdrenoMetal',
                'CFBundlePackageType': 'BNDL',
                'CFBundleVersion': '1',
                'CFBundleShortVersionString': '1',
                'NSPrincipalClass': 'NativeAdrenoMetalDevice',
                'MinimumOSVersion': '27.0',
            })
            self.assertTrue(any('-o' in args and Path(args[args.index('-o') + 1]).name == 'NativeAdrenoMetal'
                                for args in commands))


if __name__ == '__main__':
    unittest.main()
