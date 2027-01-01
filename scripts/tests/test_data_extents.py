import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from install_system import check_data_extents
from mkapfs import BS, EPHEMERAL, PHYSICAL, T_CIB, T_SPACEMAN, seal


class DataExtents(unittest.TestCase):
    def setUp(self):
        self.nx = bytearray(BS)
        struct.pack_into('<Q', self.nx, 120, 2)
        struct.pack_into('<Q', self.nx, 152, 42)
        sm = bytearray(BS)
        struct.pack_into('<QQIIQI', sm, 48, 16, 1, 1, 0, 9, 512)
        struct.pack_into('<Q', sm, 512, 4)
        seal(sm, 42, EPHEMERAL | T_SPACEMAN)
        cib = bytearray(BS)
        struct.pack_into('<IIQQIIQ', cib, 32, 0, 1, 1, 0, 16, 9, 5)
        seal(cib, 4, PHYSICAL | T_CIB)
        self.blocks = {3: sm, 4: cib, 5: b'\x3f\x80'.ljust(BS, b'\0')}
        self.valid = [[0, 6 * BS], [15 * BS, BS]]

    def block(self, at):
        return self.blocks[at]

    def check(self, ranges):
        check_data_extents(self, self.nx, 16 * BS, ranges)

    def test_sparse(self):
        self.check(self.valid)

    def test_cross_chunk_and_unmapped_tail(self):
        width = BS * 8
        total = 3 * width
        sm, cib = self.blocks[3], self.blocks[4]
        struct.pack_into('<QQIIQ', sm, 48, total, 3, 1, 0, total - width - 1)
        seal(sm, 42, EPHEMERAL | T_SPACEMAN)
        struct.pack_into('<II', cib, 32, 0, 3)
        for i, (used, addr) in enumerate(((width, 5), (1, 6), (0, 0))):
            struct.pack_into('<QQIIQ', cib, 40 + 32 * i, 1, i * width, width, width - used, addr)
        seal(cib, 4, PHYSICAL | T_CIB)
        self.blocks[5] = b'\xff' * BS
        self.blocks[6] = b'\x01'.ljust(BS, b'\0')
        check_data_extents(self, self.nx, total * BS, [[0, (width + 1) * BS]])
        with self.assertRaises(ValueError):
            check_data_extents(self, self.nx, total * BS, [[0, width * BS], [(width + 1) * BS, BS]])

    def test_invalid(self):
        for ranges in (None, [], [None], [[0]], [[False, BS]], [[0, float(BS)]],
                       [[0, 0]], [[0, BS - 1]], [[0, 17 * BS]], self.valid[::-1],
                       self.valid[:1], [[0, 5 * BS], self.valid[1]], [[0, 16 * BS]],
                       [[0, 5 * BS], [4 * BS, BS], self.valid[1]]):
            with self.subTest(ranges=ranges), self.assertRaises(ValueError):
                self.check(ranges)
