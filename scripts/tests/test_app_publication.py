#!/usr/bin/env python3
"""Host checks for the LaunchServices rebuild policy in MarbleAppPublication.c."""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_device as build

REPO = Path(__file__).resolve().parents[2]
SOURCE = (REPO / 'package/MarbleAppPublication.c').read_text()
DEVICE = (REPO / 'scripts/build_device.py').read_text()


class LaunchServicesPolicy(unittest.TestCase):
    def test_reuse_marker_requires_an_existing_database(self):
        """A fresh Data volume must not latch the reuse marker."""
        marker_write = SOURCE.index("vnode_open(ls_marker, O_CREAT")
        guard = SOURCE.rindex("if (looked || removed)", 0, marker_write)
        self.assertLess(guard, marker_write)
        self.assertIn("if (looked || removed) {", SOURCE[guard:guard + 30])

    def test_first_boot_semaphore_is_created_on_both_paths(self):
        """lsd skips its container cleanup only when the semaphore exists."""
        calls = [m.start() for m in re.finditer(r'createFirstBootSem\(process, scratch\)', SOURCE)]
        self.assertEqual(len(calls), 2, 'semaphore must be created on the reuse and rebuild paths')
        self.assertIn('"com.apple.lsd.firstboot"', SOURCE)

    def test_diagnostics_reach_the_kernel_log(self):
        """Kernel printf is a no-op; the policy diagnostics must use IOLog."""
        self.assertNotRegex(SOURCE, r'(?<![A-Za-z_])printf\("MarbleApps')
        self.assertIn('IOLog("MarbleApps: LaunchServices reused', SOURCE)
        self.assertIn('IOLog("MarbleApps: LaunchServices databases=', SOURCE)

    def test_marker_version_matches_the_kernel_rewrite(self):
        source_marker = re.search(r'"/private/var/db/\.marble-ls-bindfs-(v\d+)"', SOURCE).group(1)
        self.assertIn(f"/private/var/db/.marble-ls-bindfs-{source_marker}".encode(), DEVICE.encode())
        rewrite = re.search(r"old\.replace\(b'(v\d+)',\s*b'(v\d+)'\)", DEVICE)
        self.assertIsNotNone(rewrite, 'marker rewrite missing from build_device.py')
        self.assertEqual(rewrite.group(1), source_marker)
        self.assertEqual(len(rewrite.group(1)), len(rewrite.group(2)),
                         'the in-place kernel rewrite needs equal-length markers')

    def test_placeholder_pruning_protects_hidden_dirs_and_rebuilds_ls(self):
        """Stale placeholder stubs are pruned without touching .jbroot or real apps."""
        self.assertIn('"/private/var/db/.marble-placeholders-pruned-v1"', SOURCE)
        self.assertIn('if (uuids[u][0] == \'.\') continue;', SOURCE)
        self.assertIn('PlaceholderEntitlements.plist', SOURCE)
        self.assertIn('/Applications/%s/Info.plist', SOURCE)
        self.assertIn('if (pathExists(probe, NULL) != ENOENT) continue;', SOURCE)
        self.assertIn('VNODE_LOOKUP_NOFOLLOW', SOURCE)
        self.assertIn('if (pruned > 0) force_rebuild = 1;', SOURCE)
        prune_call = SOURCE.index('prunePlaceholderContainers(process, scratch, force_rebuild, &prune_error)')
        reuse_check = SOURCE.index('if (!force_rebuild)')
        self.assertLess(prune_call, reuse_check)

    def test_app_placeholders_masked_after_metal_posters(self):
        """AppPlaceholders is hidden only after real apps and poster masks are mounted."""
        sys_os = (REPO / 'package/MarbleSystemOS.c').read_text()
        self.assertIn('"/System/Library/AppPlaceholders"', sys_os)
        self.assertIn('if (marble_app_union_status || (marble_app_union_visible & 0x0fU) != 0x0fU) return;', sys_os)
        metal_call = sys_os.index('error = native_marble_metal_prepare(process, scratch);')
        mask_call = sys_os.index('maskAppPlaceholders(process, scratch);')
        self.assertLess(metal_call, mask_call)


if __name__ == '__main__':
    unittest.main()
