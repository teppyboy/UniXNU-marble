#!/usr/bin/env python3
"""Board bindfs mounts at boot must use the kernel's own boot-mount window."""
import re
import unittest
from pathlib import Path

SOURCE = (Path(__file__).resolve().parents[1] / 'package/MarbleSystemOS.c').read_text()


def body(name):
    start = SOURCE.index(name + '(')
    return SOURCE[start:SOURCE.index('\n}\n', start)]


class BootBindfsMountsTest(unittest.TestCase):
    def test_uses_kernel_flag(self):
        self.assertNotIn('bootBindMount', SOURCE)
        self.assertNotIn('native_marble_bindfs_allowed', SOURCE)

    def test_bind_mounts_are_wrapped(self):
        for name in ('preparePreboot', 'bindCryptex', 'publishSystemApps'):
            with self.subTest(function=name):
                text = body(name)
                self.assertRegex(text, r'native_bindfs_boot_mount = 1;\s*error = mount\(process, &request, &result\);\s*native_bindfs_boot_mount = 0;')
                self.assertEqual(len(re.findall(r'native_bindfs_boot_mount = 1;', text)), 1)

    def test_only_bind_mounts_are_wrapped(self):
        for name in ('prepareData', 'native_marble_prepare_systemos'):
            self.assertNotIn('native_bindfs_boot_mount', body(name))


if __name__ == '__main__':
    unittest.main()
