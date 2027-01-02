#!/usr/bin/env python3
"""Host checks for scripts/probe_apple_auth.py parsing and secret redaction."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import probe_apple_auth as probe


class AppleAuthProbeTest(unittest.TestCase):
    def test_parse_and_redact_sections(self):
        sample = """=== http://127.0.0.1:6969/health ===
{"status":"ok","sap_ready":true,"x_token":"secret123","account_email":"user@example.com"}
=== http://127.0.0.1:8099/health ===
{"ok":true,"stub":true}
=== sysctl ===
kern.unixnu_fp_stats: 0 0 0
=== auth_db ===
-rw------- 1 501 501 2048 Jan 1 00:00 apns_identity.p12
"""
        parsed = probe.parse_sections(sample)
        health = parsed['http://127.0.0.1:6969/health']
        self.assertTrue(health['sap_ready'])
        self.assertEqual(health['x_token'], '<redacted>')
        self.assertEqual(health['account_email'], '<redacted>')
        self.assertEqual(parsed['http://127.0.0.1:8099/health']['stub'], True)
        self.assertIn('kern.unixnu_fp_stats', parsed['sysctl'])
        self.assertEqual(parsed['auth_db'], ['-rw------- 501 501 2048 apns_identity.p12'])


if __name__ == '__main__':
    unittest.main()
