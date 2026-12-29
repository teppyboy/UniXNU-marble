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
                self.assertNotIn('build-boot-runtime.py', result.stderr)
                for loader in ('UniXNU.efi', 'DarwinBoot.efi', 'MarbleBootstrap.efi'):
                    self.assertIn('firmware/uefi/' + loader, result.stderr)

    def test_runtime_helpers(self):
        import runpy
        from target import boot_runtime_script
        with tempfile.TemporaryDirectory() as tmp:
            sdk = Path(tmp)
            helpers = runpy.run_path(str(boot_runtime_script(sdk)))
            self.assertTrue(callable(helpers['verified_cdhash']))
            self.assertTrue(callable(helpers['merge_launchd_cache']))
            local = sdk/'tree/scripts/build-boot-runtime.py'
            local.parent.mkdir(parents=True)
            local.touch()
            self.assertEqual(boot_runtime_script(sdk), local)

    def test_reject_host_only_toolchain(self):
        from marble import build_tool_errors
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('codesign', 'xcrun'):
                tool = root/name
                tool.write_text('#!/bin/sh\nexit 0\n')
                tool.chmod(0o755)
            with patch.dict(os.environ, PATH=tmp):
                errors = build_tool_errors()
                self.assertIn('iphoneos SDK: Foundation.framework', errors)
                self.assertIn('codesign: accepted unsigned input', errors)
                (root/'codesign').unlink()
                (root/'xcrun').unlink()
                self.assertEqual(build_tool_errors(), ['xcrun --sdk iphoneos', 'codesign: unavailable'])
                header = root/'System/Library/Frameworks/Foundation.framework/Headers/Foundation.h'
                header.parent.mkdir(parents=True)
                header.touch()
                (root/'xcrun').write_text('#!/bin/sh\necho "' + tmp + '"\n')
                (root/'codesign').write_text('#!/bin/sh\nexit 1\n')
                for name in ('xcrun', 'codesign'):
                    (root/name).chmod(0o755)
                self.assertEqual(build_tool_errors(), [])
