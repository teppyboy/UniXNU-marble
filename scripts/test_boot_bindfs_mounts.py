#!/usr/bin/env python3
"""Board bindfs mounts at boot must use thread-scoped atomic boot-mount ownership."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / 'package/MarbleSystemOS.c').read_text()
METAL_SOURCE = (ROOT / 'package/MarbleMetal.c').read_text()
BINDFS_PATCH = (ROOT / 'patches/xnu-11417/marble-bindfs-lowerrootvp.patch').read_text()

WRAP_PATTERN = (
    r'__atomic_store_n\(&native_bindfs_boot_thread, current_thread\(\), __ATOMIC_RELEASE\);\s*'
    r'__atomic_store_n\(&native_bindfs_boot_mount, 1, __ATOMIC_RELEASE\);\s*'
    r'error = mount\((?:process|p), &request, &result\);\s*'
    r'__atomic_store_n\(&native_bindfs_boot_mount, 0, __ATOMIC_RELEASE\);\s*'
    r'__atomic_store_n\(&native_bindfs_boot_thread, THREAD_NULL, __ATOMIC_RELEASE\);'
)


def body(text, name):
    start = text.index(name + '(')
    return text[start:text.index('\n}\n', start)]


class BootBindfsMountsTest(unittest.TestCase):
    def test_uses_kernel_flag(self):
        self.assertNotIn('bootBindMount', SOURCE)
        self.assertNotIn('native_marble_bindfs_allowed', SOURCE)
        self.assertNotIn('native_marble_bindfs_allowed', METAL_SOURCE)

    def test_bind_mounts_are_wrapped(self):
        for name in ('preparePreboot', 'bindCryptex', 'publishSystemApps'):
            with self.subTest(function=name):
                text = body(SOURCE, name)
                self.assertRegex(text, WRAP_PATTERN)
                self.assertEqual(len(re.findall(r'__atomic_store_n\(&native_bindfs_boot_mount, 1, __ATOMIC_RELEASE\);', text)), 1)
                self.assertNotRegex(text, r'\bnative_bindfs_boot_mount\s*=')

    def test_metal_bind_mount_is_wrapped(self):
        text = body(METAL_SOURCE, 'native_gpu_addon_mount_flags')
        self.assertRegex(text, WRAP_PATTERN)
        self.assertEqual(len(re.findall(r'__atomic_store_n\(&native_bindfs_boot_mount, 1, __ATOMIC_RELEASE\);', text)), 1)
        self.assertNotRegex(METAL_SOURCE, r'\bnative_bindfs_boot_mount\s*=')

    def test_patch_enforces_strict_thread_scope(self):
        added = '\n'.join(line[1:] for line in BINDFS_PATCH.splitlines() if line.startswith('+') and not line.startswith('+++'))
        self.assertNotIn('boot_thr == THREAD_NULL', added)
        self.assertNotIn('THREAD_NULL ||', added)
        self.assertNotIn('|| boot_thr', added)
        self.assertNotIn('if (native_bindfs_boot_mount)', added)
        self.assertNotRegex(added, r'\bnative_bindfs_boot_mount\s*=\s*[01]\b')
        self.assertIn('__atomic_load_n(&native_bindfs_boot_mount, __ATOMIC_ACQUIRE)', added)
        self.assertIn('__atomic_load_n(&native_bindfs_boot_thread, __ATOMIC_ACQUIRE) == current_thread()', added)
        self.assertEqual(len(re.findall(r'__atomic_store_n\(&native_bindfs_boot_mount, 1, __ATOMIC_RELEASE\);', added)), 2)
        self.assertEqual(len(re.findall(r'__atomic_store_n\(&native_bindfs_boot_thread, current_thread\(\), __ATOMIC_RELEASE\);', added)), 2)
        self.assertEqual(len(re.findall(r'__atomic_store_n\(&native_bindfs_boot_mount, 0, __ATOMIC_RELEASE\);', added)), 2)
        self.assertEqual(len(re.findall(r'__atomic_store_n\(&native_bindfs_boot_thread, THREAD_NULL, __ATOMIC_RELEASE\);', added)), 2)

    def test_only_bind_mounts_are_wrapped(self):
        for name in ('prepareData', 'native_marble_prepare_systemos'):
            self.assertNotIn('native_bindfs_boot_mount', body(SOURCE, name))


if __name__ == '__main__':
    unittest.main()
