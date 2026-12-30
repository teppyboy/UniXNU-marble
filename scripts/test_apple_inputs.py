import hashlib
import tempfile
import unittest
from pathlib import Path

from prepare_apple_inputs import install


class AppleInputsTests(unittest.TestCase):
    def test_pin_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)/'download'
            dest = Path(tmp)/'inputs/file'
            src.write_bytes(b'correct')
            pin = hashlib.sha256(b'correct').hexdigest()
            with self.assertRaises(ValueError):
                install(src, dest, '0'*64)
            self.assertFalse(dest.exists())
            install(src, dest, pin)
            install(src, dest, pin)
            self.assertEqual(dest.read_bytes(), b'correct')
            dest.write_bytes(b'local')
            with self.assertRaises(ValueError):
                install(src, dest, pin)
            self.assertEqual(dest.read_bytes(), b'local')
            self.assertEqual(src.read_bytes(), b'correct')
