from pathlib import Path
import tempfile
import unittest

from pack_device import static_first


class TrustOrderTest(unittest.TestCase):
    def test_static_module_leads(self):
        with tempfile.TemporaryDirectory() as tmp:
            def im4p(name, kind):
                path = Path(tmp) / name
                path.write_bytes(b'\x30\x82\x01\x00\x16\x04IM4P\x16\x04' + kind + b'\x16\x011')
                return path
            cryptex, static = im4p('a', b'trcs'), im4p('b', b'trst')
            for order in ([cryptex, static], [static, cryptex]):
                self.assertEqual(static_first(order), [static, cryptex])
            for bad in ([cryptex], [static, im4p('c', b'trst')], []):
                with self.assertRaises(ValueError):
                    static_first(bad)


if __name__ == '__main__':
    unittest.main()
