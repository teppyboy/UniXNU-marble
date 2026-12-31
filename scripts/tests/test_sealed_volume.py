import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'shared/source/scripts'))
from adt import read_adt
from unixnu.devicetree import Error, generate, sealed_volume_properties  # pyright: ignore[reportMissingImports]

UUID = '27782A6E-E9C7-4C74-8058-3F2BFEBFA48F'
SNAPSHOT = 'com.apple.os.update-marble'
BLOB = struct.pack('<4I', 2, 0, 1, 32) + bytes(range(32)) + bytes(160)


def hardware_fdt():
    names = ['compatible', 'model', '#address-cells', '#size-cells', 'device_type', 'reg',
             'timebase-frequency']
    offsets, strings = {}, b''
    for name in names:
        offsets[name] = len(strings)
        strings += name.encode() + b'\0'

    def prop(name, value):
        return (struct.pack('>III', 3, len(value), offsets[name]) + value
                + bytes(-len(value) % 4))

    structure = struct.pack('>I', 1) + bytes(4)
    structure += prop('compatible', b'test\0')
    structure += prop('model', b'test\0')
    structure += prop('#address-cells', struct.pack('>I', 2))
    structure += prop('#size-cells', struct.pack('>I', 2))
    structure += struct.pack('>I', 1) + b'memory\0\0'
    structure += prop('device_type', b'memory\0')
    structure += prop('reg', struct.pack('>IIII', 0, 0x80000000, 0, 0x40000000))
    structure += struct.pack('>I', 2)
    structure += struct.pack('>I', 1) + b'cpus\0\0\0\0'
    structure += prop('#address-cells', struct.pack('>I', 1))
    structure += prop('#size-cells', struct.pack('>I', 0))
    structure += prop('timebase-frequency', struct.pack('>I', 24000000))
    structure += struct.pack('>I', 1) + b'cpu0\0\0\0\0'
    structure += prop('device_type', b'cpu\0')
    structure += prop('compatible', b'arm\0')
    structure += prop('reg', struct.pack('>I', 0))
    structure += struct.pack('>I', 2)
    structure += struct.pack('>I', 2)
    structure += struct.pack('>I', 2)
    structure += struct.pack('>I', 9)
    header = struct.pack('>10I', 0xd00dfeed, 56 + len(structure) + len(strings), 56,
                         56 + len(structure), 40, 17, 16, 0, len(strings), len(structure))
    return header + bytes(16) + structure + strings


class SealedVolume(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.metadata = self.root / 'sealed-volume.json'
        self.dtb = self.root / 'hardware.dtb'
        self.dtb.write_bytes(hardware_fdt())

    def write_metadata(self, **changes):
        data = {
            'volume_uuid': UUID,
            'snapshot_name': SNAPSHOT,
            'root_hash_blob_hex': BLOB.hex(),
            'sealed_image': {'path': str(self.root / 'os.img'), 'size': 1, 'sha256': '0' * 64},
            'zero_extents': [[0, 4096]],
        }
        data.update(changes)
        self.metadata.write_text(json.dumps(data))
        return self.metadata

    def generate(self, **options):
        config = {'payload': {'adt': options}, 'adt': {}}
        return read_adt(generate(self.dtb, config))[0]

    def chosen(self, **options):
        tree = self.generate(root_match_volume_uuid=UUID, **options)
        return next(node[0] for node in tree[1] if node[0]['name'] == b'chosen\0')

    def test_valid_emission(self):
        path = self.write_metadata()
        self.assertEqual(sealed_volume_properties(path, UUID),
                         [('system-volume-auth-blob', BLOB), ('root-snapshot-name', SNAPSHOT.encode() + b'\0')])
        chosen = self.chosen(sealed_volume_metadata=str(path))
        self.assertEqual(chosen['system-volume-auth-blob'], BLOB)
        self.assertEqual(chosen['root-snapshot-name'], SNAPSHOT.encode() + b'\0')
        self.assertIn('root-matching', chosen)

    def test_uuid_mismatch_rejected(self):
        path = self.write_metadata(volume_uuid='46A109B0-DEAF-4932-98EA-0D9ED8CE2CE1')
        with self.assertRaisesRegex(Error, 'root-matching'):
            sealed_volume_properties(path, UUID)
        with self.assertRaisesRegex(Error, 'root-matching'):
            self.chosen(sealed_volume_metadata=str(path))

    def test_wrong_blob_length_rejected(self):
        for size in (207, 209):
            with self.subTest(size=size):
                blob = (BLOB + b'\0')[:size]
                path = self.write_metadata(root_hash_blob_hex=blob.hex())
                with self.assertRaisesRegex(Error, '208 bytes'):
                    sealed_volume_properties(path, UUID)

    def test_wrong_blob_header_rejected(self):
        path = self.write_metadata(root_hash_blob_hex=(struct.pack('<4I', 2, 0, 2, 32) + BLOB[16:]).hex())
        with self.assertRaisesRegex(Error, 'header'):
            sealed_volume_properties(path, UUID)

    def test_blob_hash_slots_preserved(self):
        slots = (bytes(range(1, 33)) + b'\xaa' * 32
                 + bytes(range(33, 65)) + b'\xbb' * 32
                 + bytes(range(65, 97)) + b'\xcc' * 32)
        blob = struct.pack('<4I', 2, 0, 1, 32) + slots
        self.assertEqual(len(blob), 208)
        path = self.write_metadata(root_hash_blob_hex=blob.hex())
        props = sealed_volume_properties(path, UUID)
        self.assertEqual(props[0], ('system-volume-auth-blob', blob))
        for offset in (0x10, 0x50, 0x90):
            self.assertEqual(props[0][1][offset:offset + 4], slots[offset - 0x10:offset - 0x10 + 4])

    def test_snapshot_name_length_boundaries(self):
        props = sealed_volume_properties(self.write_metadata(snapshot_name='a' * 255), UUID)
        self.assertEqual(props[1], ('root-snapshot-name', b'a' * 255 + b'\0'))
        self.assertEqual(len(props[1][1]), 256)
        self.assertEqual(sealed_volume_properties(self.write_metadata(snapshot_name='\u00e9' * 127), UUID)[1][1],
                         '\u00e9'.encode() * 127 + b'\0')
        for name in ('a' * 256, '\u00e9' * 128, 'a\0b'):
            with self.subTest(bytes=len(name.encode())):
                with self.assertRaisesRegex(Error, 'snapshot_name'):
                    sealed_volume_properties(self.write_metadata(snapshot_name=name), UUID)

    def test_volume_uuid_case_insensitive(self):
        props = sealed_volume_properties(self.write_metadata(volume_uuid=UUID.lower()), UUID)
        self.assertEqual([key for key, _ in props], ['system-volume-auth-blob', 'root-snapshot-name'])

    def test_missing_metadata_is_not_emitted(self):
        chosen = self.chosen()
        self.assertNotIn('system-volume-auth-blob', chosen)
        self.assertNotIn('root-snapshot-name', chosen)

    def test_missing_metadata_file_rejected(self):
        with self.assertRaisesRegex(Error, 'cannot read sealed volume metadata'):
            self.chosen(sealed_volume_metadata=str(self.root / 'missing.json'))

    def test_missing_metadata_field_rejected(self):
        for key in ('volume_uuid', 'snapshot_name', 'root_hash_blob_hex'):
            with self.subTest(key=key):
                data = json.loads(self.write_metadata().read_text())
                del data[key]
                self.metadata.write_text(json.dumps(data))
                with self.assertRaisesRegex(Error, key):
                    sealed_volume_properties(self.metadata, UUID)

    def test_metadata_without_root_matching_rejected(self):
        path = self.write_metadata()
        with self.assertRaisesRegex(Error, 'root-matching'):
            self.generate(sealed_volume_metadata=str(path))


if __name__ == '__main__':
    unittest.main()
