import struct
import sys
import unittest
import zlib
from pathlib import Path
from unittest.mock import MagicMock, patch

with patch.dict(sys.modules, {name: MagicMock() for name in (
        'usb', 'usb.backend', 'usb.backend.libusb1', 'usb.core', 'usb.util')}):
    import root_control as root


def frame(width=2, height=2, stride=6, size=12, magic=b'ROOTRGB1'):
    return struct.pack('<8sIIIIQ', magic, width, height, stride, size, 0)


class FirmwareScreen(unittest.TestCase):
    def screen(self, data):
        with patch.object(root, 'RootUsb') as usb, patch('builtins.print'), \
                patch.object(sys, 'argv', ['root_control', 'screen', '--output', 'screen.png']):
            usb.return_value.read_back.return_value = bytes(root.LOG_BYTES) + data
            root.main()

    @patch.object(Path, 'write_bytes')
    def test_packed_rows(self, write):
        pixels = bytes(range(12))
        self.screen(frame() + pixels + b'trailing mailbox bytes')
        png, = write.call_args.args
        self.assertEqual(struct.unpack_from('>II', png, 16), (2, 2))
        self.assertEqual(zlib.decompress(png[41:]), b'\0' + pixels[:6] + b'\0' + pixels[6:])

    @patch.object(Path, 'write_bytes')
    @patch.object(zlib, 'compress')
    def test_reject_before_png(self, compress, write):
        for name, data in {
            'header': frame()[:-1],
            'magic': frame(magic=b'INVALID!') + bytes(12),
            'width': frame(0, 2, 0, 0),
            'height': frame(2, 0, 6, 0),
            'short row': frame(2, 1, 3, 3) + bytes(3),
            'padded row': frame(2, 1, 8, 8) + bytes(8),
            'size': frame(size=11) + bytes(12),
            'payload': frame() + bytes(11),
            'capacity': frame(1024, 320, 3072, 983040) + bytes(983040),
        }.items():
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                self.screen(data)
        compress.assert_not_called()
        write.assert_not_called()


if __name__ == '__main__':
    unittest.main()
