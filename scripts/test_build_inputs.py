"""The build CLI should report missing local inputs together, before loading the SDK."""
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class BuildInputsTests(unittest.TestCase):
    def test_board_preflight(self):
        from unittest.mock import patch

        import marble
        import target
        with tempfile.TemporaryDirectory() as tmp, patch.object(target, 'INPUTS', Path(tmp)), \
                patch.object(target, 'STORAGE', Path(tmp) / 'storage.json'), \
                patch.object(marble, 'build_tool_errors', return_value=[]), \
                patch.object(marble, 'system_volume_errors', return_value=[]):
            target.STORAGE.write_text('{}')
            for data in ('{', '{}', '{"storage_profile_sha256":"stale"}'):
                with self.subTest(data=data):
                    (Path(tmp) / 'board.json').write_text(data)
                    with self.assertRaises(SystemExit) as error:
                        marble.check_build_inputs()
                    self.assertIn('board.json:', str(error.exception))
                    self.assertIn('identity.adt', str(error.exception))

    def test_partial_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            inputs = Path(tmp)/'inputs'
            (inputs/'system/os').mkdir(parents=True)
            (inputs/'system/ipsw').mkdir()
            (inputs/'identity.adt').mkdir()  # A directory is not a valid identity file.
            (inputs/'system/cryptex').symlink_to('missing-volume')
            for flags in ([], ['--bluetooth']):
                result = subprocess.run([sys.executable, Path(__file__).with_name('marble.py'),
                                         'build', *flags], env=dict(os.environ, MARBLE_OUTPUT=tmp),
                                        text=True, capture_output=True, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn('Traceback', result.stderr)
                for name in ('sdk/marble-boot/obj/MarbleCpu.command.json', 'identity.adt',
                             'sdk/kernelcache.decompressed', 'system/ipsw/DeviceTree.d83ap.im4p',
                             'system/ipsw/141-82131-106.dmg', 'system/ipsw/141-81313-113.dmg',
                             'system/cryptex', 'runtime/runtime.gpuaddon', 'firmware/slpi2.mbn'):
                    self.assertIn(name, result.stderr)
                self.assertNotIn('kernel/libMarbleBoot.a', result.stderr)
                self.assertIn('system/os/System/Library/CoreServices/SystemVersion.plist', result.stderr)
                self.assertNotIn('build-boot-runtime.py', result.stderr)
                for loader in ('UniXNU.efi', 'DarwinBoot.efi', 'MarbleBootstrap.efi'):
                    self.assertNotIn('firmware/uefi/' + loader, result.stderr)

    def test_symlinked_system_volumes(self):
        from marble import system_volume_errors
        from target import SYSTEM
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('os', 'cryptex'):
                (root/name).mkdir()
                (root/(name + '-link')).symlink_to(root/name)
            os_volume = root/'os-link'
            cache = root/'cryptex-link/System/Library/Caches/com.apple.dyld'
            self.assertEqual(len(system_volume_errors(os_volume, cache)), 2)
            plist = os_volume/'System/Library/CoreServices/SystemVersion.plist'
            plist.parent.mkdir(parents=True)
            plist.write_bytes(b'invalid')
            cache.mkdir(parents=True)
            base = cache/'dyld_shared_cache_arm64e'
            base.touch()
            (cache/(base.name + '.symbols')).write_bytes(b'symbols')
            self.assertEqual(len(system_volume_errors(os_volume, cache)), 2)
            base.write_bytes(b'dyld_v1  arm64e\0')
            expected = {'ProductVersion': SYSTEM['version'], 'ProductBuildVersion': SYSTEM['build']}
            for key in expected:
                plist.write_bytes(plistlib.dumps({**expected, key: 'wrong'}))
                errors = system_volume_errors(os_volume, cache)
                self.assertEqual(len(errors), 1)
                self.assertIn('wrong', errors[0])
            plist.write_bytes(plistlib.dumps(expected))
            self.assertEqual(system_volume_errors(os_volume, cache), [])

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
        from unittest.mock import patch

        from marble import build_tool_errors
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
