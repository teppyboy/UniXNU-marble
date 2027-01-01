import struct
import unittest
import zlib
from unittest.mock import Mock

import capture_resident


class DisplaySnapshot(unittest.TestCase):
    def snapshot(self, stride, capacity, raw, width=1080, height=2, pixels=100):
        symbols = {'_marble_display_geometry': 1, '_marble_display_bytes': 2, '_marble_display_pixels': 3}
        fields = {1: struct.pack('<3I', width, height, stride), 2: struct.pack('<Q', capacity),
                  3: struct.pack('<Q', pixels)}

        def read(address, count):
            if address == pixels:
                self.assertIsNotNone(raw, 'invalid metadata reached pixel read')
                self.assertLessEqual(count, capacity)
                return raw[:count]
            return fields[address][:count]

        return capture_resident.display_png(Mock(read=read), symbols)

    def test_pitch_and_packed_gop_fallback(self):
        for stride, pitch in ((4320, 4320), (4352, 4352), (4352, 4320)):
            with self.subTest(stride=stride, pitch=pitch):
                raw = bytearray(pitch * 2)
                raw[pitch:pitch + 4] = b'\x01\x02\x03\xff'
                png = self.snapshot(stride, len(raw), raw)
                rows = zlib.decompress(png[png.index(b'IDAT') + 4:])
                self.assertEqual(rows[3241:3245], b'\0\x03\x02\x01')

    def test_invalid_metadata_before_read(self):
        for stride, capacity, width, height, pixels in (
            (4316, 8640, 1080, 2, 100), (4352, 8639, 1080, 2, 100),
            (4352, 8703, 1080, 2, 100), (4320, 8640, 0, 2, 100),
            (4320, 8640, 1080, 0, 100), (4320, 8640, 1080, 2, 0),
        ):
            with self.subTest(stride=stride, capacity=capacity), self.assertRaises(ValueError):
                self.snapshot(stride, capacity, None, width, height, pixels)

    def test_short_read(self):
        with self.assertRaises(OSError):
            self.snapshot(4352, 8704, bytes(8703))


if __name__ == '__main__':
    unittest.main()
