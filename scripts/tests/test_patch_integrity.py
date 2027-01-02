"""Validate unified-diff hunk line counts for the XNU board patch series.

A miscounted hunk header makes ``git apply`` abort with "corrupt patch", which
would break the kernel replay before any compilation starts.
"""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import replay_marble  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
HUNK = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')


def hunk_errors(text: str) -> list[str]:
    errors = []
    lines = text.splitlines()
    index = 0
    while index < len(lines):
        match = HUNK.match(lines[index])
        if not match:
            index += 1
            continue
        header = lines[index]
        old_expected = int(match.group(2)) if match.group(2) is not None else 1
        new_expected = int(match.group(4)) if match.group(4) is not None else 1
        old_count = new_count = 0
        index += 1
        while index < len(lines) and not lines[index].startswith(('@@', 'diff --git')):
            line = lines[index]
            if line.startswith('--- ') and index + 1 < len(lines) and lines[index + 1].startswith('+++ '):
                break
            if line.startswith('\\'):
                index += 1
                continue
            if line.startswith('+'):
                new_count += 1
            elif line.startswith('-'):
                old_count += 1
            elif line.startswith(' ') or line == '':
                old_count += 1
                new_count += 1
            else:
                break
            index += 1
        if (old_count, new_count) != (old_expected, new_expected):
            errors.append(f'{header}: counted old={old_count} new={new_count}, '
                          f'expected old={old_expected} new={new_expected}')
    return errors


class PatchIntegrityTests(unittest.TestCase):
    def test_series_patch_hunks_are_well_formed(self):
        failures = {}
        for relative in replay_marble.startup_patches() + replay_marble.board_patches():
            path = ROOT / relative
            errors = hunk_errors(path.read_text())
            if errors:
                failures[relative] = errors
        self.assertEqual(failures, {})

    def test_inject_patch_exec_gate_is_present(self):
        text = (ROOT / 'patches/xnu-12377/apple-auth-store-inject.patch').read_text()
        self.assertIn('csvnode_get_blob(imgp->ip_vp', text)
        self.assertIn('csblob_get_platform_binary(exec_blob)', text)
        self.assertIn('want_lib != NULL && platform_binary', text)

    def test_hunk_checker_detects_miscount(self):
        good = 'diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,2 +1,3 @@\n a\n-b\n+c\n+d\n'
        self.assertEqual(hunk_errors(good), [])
        bad = good.replace('+1,3', '+1,4')
        self.assertEqual(len(hunk_errors(bad)), 1)


if __name__ == '__main__':
    unittest.main()
