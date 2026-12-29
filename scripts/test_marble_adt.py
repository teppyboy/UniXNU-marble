"""Exercise the boot packer's actual IM4P and compressed ADT input path."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from adt import write_adt
from pack_device import original_apple_adt


class DeviceTreeTests(unittest.TestCase):
    def test_compressed_tree_and_identity(self):
        tree = ({'model': b'marble-test\0'}, [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'ipsw').mkdir()
            lzfse = Path(os.environ.get('UNIXNU_TOOLCHAIN', '/opt/unixnu-linux'))/'bin/lzfse'
            encode = [lzfse, '-encode'] if lzfse.exists() else ['/usr/bin/compression_tool', '-encode', '-a', 'lzfse']
            payload = subprocess.check_output(encode, input=write_adt(tree))
            body = b'\x16\x04IM4P\x16\x04dtre\x16\x01a\x04' + bytes([len(payload)]) + payload
            self.assertLess(len(body), 128)
            blob = b'\x30' + bytes([len(body)]) + body
            name = 'DeviceTree.test.im4p'
            (root/'ipsw'/name).write_bytes(blob)
            spec = {'product': 'marble-test', 'sha256': {name: hashlib.sha256(blob).hexdigest()}}
            self.assertEqual(original_apple_adt(root, {'ipsw': spec}), tree)
            spec['product'] = 'other'
            with self.assertRaisesRegex(ValueError, 'identity'):
                original_apple_adt(root, {'ipsw': spec})
            (root/'ipsw'/name).write_bytes(blob + b'x')
            with self.assertRaisesRegex(ValueError, 'digest'):
                original_apple_adt(root, {'ipsw': spec})


if __name__ == '__main__':
    unittest.main()
