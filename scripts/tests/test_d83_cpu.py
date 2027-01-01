import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.d83_cpu import (
    CPU_SHA,
    REQUIRED_SYSTEM_DIRS,
    REQUIRED_SYSTEM_FILES,
    gate,
    pinned,
    resolve_system_root,
    validate_system_root,
)


def _make_system_root(base, build='24C101', version='27.3.1'):
    root = Path(base) / 'os'
    for rel in REQUIRED_SYSTEM_DIRS:
        (root / rel).mkdir(parents=True, exist_ok=True)
    plist = root / 'System/Library/CoreServices/SystemVersion.plist'
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps({'ProductBuildVersion': build, 'ProductVersion': version}))
    launchd = root / 'System/Library/xpc/launchd.plist'
    launchd.parent.mkdir(parents=True, exist_ok=True)
    launchd.write_bytes(plistlib.dumps({'LaunchDaemons': {}}))
    return root


class ReplayTests(unittest.TestCase):
    def test_raw_gate_rejects_equal_but_wrong_objects(self):
        good = {'cpu': CPU_SHA, 'objects': {'MarbleCpu.o': CPU_SHA}, 'failed': []}
        self.assertEqual(gate(good, good), [])
        for bad in (dict(good, cpu='wrong'), dict(good, objects={'MarbleCpu.o': 'wrong'})):
            self.assertIn('Raw CPU SHA mismatch', gate(bad, bad))
        self.assertIn('Independent outputs differ', gate(good, dict(good, inputs={'a': 'b'})))
        failed = dict(good, failed=['MarbleDisplay.cpp'])
        self.assertEqual(gate(failed, failed), ['MarbleDisplay.cpp'])

    def test_changed_recipe_rejected_before_parse(self):
        with self.assertRaisesRegex(ValueError, 'Input changed'):
            pinned(Path(__file__), '0' * 64)

    def test_offline_system_root_accepted_without_mount(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_system_root(tmp)
            self.assertFalse(root.resolve().is_mount())
            validated = validate_system_root(root, expected_build='24C101', expected_version='27.3.1')
            self.assertEqual(validated, root.resolve())

    def test_resolve_system_root_default_and_override(self):
        build = Path('/example/outputs/UniXNU_marble/build')
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_system_root(build), build.parent / 'inputs/system/os')
        with mock.patch.dict(os.environ, {'MARBLE_SYSTEM_ROOT': '/custom/24C101/os'}, clear=True):
            self.assertEqual(resolve_system_root(build), Path('/custom/24C101/os'))

    def test_system_root_rejects_missing_and_broken_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / 'does-not-exist'
            with self.assertRaisesRegex(ValueError, 'Missing 24C101 system directory'):
                validate_system_root(missing)
            link = Path(tmp) / 'broken'
            link.symlink_to(Path(tmp) / 'target-missing')
            with self.assertRaisesRegex(ValueError, 'Missing 24C101 system directory'):
                validate_system_root(link)

    def test_system_root_rejects_invalid_or_wrong_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _make_system_root(tmp, build='24B119', version='27.2')
            with self.assertRaisesRegex(ValueError, 'Expected 24C101 system'):
                validate_system_root(root, expected_build='24C101', expected_version='27.3.1')

            root2 = _make_system_root(Path(tmp) / 'ver', build='24C101', version='27.2')
            with self.assertRaisesRegex(ValueError, 'Expected iOS 27.3.1'):
                validate_system_root(root2, expected_build='24C101', expected_version='27.3.1')

            plist = root2 / 'System/Library/CoreServices/SystemVersion.plist'
            plist.write_bytes(plistlib.dumps(['not-a-dict']))
            with self.assertRaisesRegex(ValueError, 'Expected 24C101 system'):
                validate_system_root(root2)

            plist.write_bytes(b'not-a-plist')
            with self.assertRaisesRegex(ValueError, 'Invalid SystemVersion.plist'):
                validate_system_root(root2)

            plist.unlink()
            with self.assertRaisesRegex(ValueError, 'Missing SystemVersion.plist'):
                validate_system_root(root2)

    def test_system_root_rejects_incomplete_tree(self):
        for rel in REQUIRED_SYSTEM_FILES:
            if rel.endswith('SystemVersion.plist'):
                continue
            with tempfile.TemporaryDirectory() as tmp:
                root = _make_system_root(tmp)
                (root / rel).unlink()
                with self.assertRaisesRegex(ValueError, 'Missing required 24C101 system file'):
                    validate_system_root(root)
        for rel in REQUIRED_SYSTEM_DIRS:
            with tempfile.TemporaryDirectory() as tmp:
                root = _make_system_root(tmp)
                (root / rel).rmdir()
                with self.assertRaisesRegex(ValueError, 'Missing required 24C101 system directory'):
                    validate_system_root(root)
