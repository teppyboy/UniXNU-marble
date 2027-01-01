"""Check fresh volume accounting from serialized blocks, not formatter state."""
import stat
import tempfile
import unittest
from pathlib import Path
from struct import unpack_from

from scripts import mkapfs


class AllocationTest(unittest.TestCase):
    def test_fresh_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'payload'
            source.write_bytes(b'x' * 4097)
            image = Path(tmp) / 'fixture.img'
            for count in (0, 128):
                with self.subTest(files=count):
                    root = mkapfs.Node('', stat.S_IFDIR | 0o755)
                    for i in range(count):
                        name = f'file{i}'
                        root.children[name] = mkapfs.Node(name, stat.S_IFREG | 0o644, source)
                    volume = mkapfs.Volume(0, 'Test', root, False, 1)
                    container = mkapfs.Container([volume], slack=16, uuid_seed='test')
                    container.layout()
                    container.write(image)
                    with image.open('rb') as stream:
                        self.check_blocks(list(iter(lambda: stream.read(4096), b'')), count)

    def check_blocks(self, blocks, count):
        sb, = (b for b in blocks if b[32:36] == b'APSB')
        # The single-volume container has its own OMAP object and one root.
        nx_map, = unpack_from('<Q', blocks[0], 160)
        nx_root, = unpack_from('<Q', blocks[nx_map], 48)
        volume_map, = unpack_from('<Q', sb, 0x80)
        self.assertEqual(unpack_from('<H', blocks[volume_map], 24), (0xb,))
        trees = {0xb: [], 0xe: [], 0xf: [], 0x10: []}
        lengths = []
        for address, block in enumerate(blocks):
            kind, subtype = unpack_from('<H2xI', block, 24)
            if address == nx_root or kind not in (2, 3) or subtype not in trees:
                continue
            trees[subtype].append(block)
            flags, level, keys = unpack_from('<HHI', block, 32)
            if subtype == 0xf and level == 0:
                end = 4096 - (40 if flags & 1 else 0)
                for i in range(keys):
                    offset, = unpack_from('<H', block, 60 + 8 * i)
                    value, = unpack_from('<Q', block, end - offset)
                    lengths.append(value & ((1 << 60) - 1))

        self.assertEqual(lengths, [2] * count)
        for subtype, nodes in trees.items():
            root, = (b for b in nodes if unpack_from('<H', b, 24) == (2,))
            self.assertEqual(unpack_from('<Q', root, -8), (len(nodes),))
            if count and subtype in (0xe, 0xf):
                self.assertGreater(unpack_from('<H', root, 34)[0], 0)
        # Charge the standalone volume map once, but not the APSB itself.
        expected = sum(lengths) + 1 + sum(map(len, trees.values()))
        self.assertEqual(unpack_from('<Q', sb, 0x58), (expected,))
        self.assertEqual(unpack_from('<QQ', sb, 0xe0), (sum(lengths), 0))
