"""Sealed OS image packing: measured extent, metadata binding and root-hash refusal."""
import hashlib
import json
import struct
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parents[1] / 'shared/source/scripts'))
import pack_device
from unixnu import apfs_codec  # pyright: ignore[reportMissingImports]
from unixnu.devicetree import sealed_volume_properties  # pyright: ignore[reportMissingImports]

BS = 4096
BLOCKS = 64
UUID_TEXT = '27782A6E-E9C7-4C74-8058-3F2BFEBFA48F'
SNAPSHOT = 'com.apple.os.update-1e8'
NAME = SNAPSHOT.encode() + b'\0'
ROOT_OID, IM_OID, SNAP_OID, VOL_OID = 5, 6, 7, 0x402
ROOT_PA, IM_PA, SNAP_PA = 9, 10, 7
ROOT_CONTENT = bytes(range(256)) * 16
ROOT_HASH = hashlib.sha256(ROOT_CONTENT).digest()
BTN_ROOT, BTN_LEAF, BTN_FIXED = 1, 2, 4


def node(records, level, is_root, obj=None, fixed=None, footer=None):
    """Minimal btree_node_phys_t builder for the synthetic fixture."""
    block = bytearray(BS)
    keys_size, vals_size = fixed if fixed else (0, 0)
    toc_size = 4 if fixed else 8
    ts_len = max(64, ((len(records) * toc_size + 63) // 64) * 64) if records else 64
    toc_off = 0x38
    keys_start = toc_off + ts_len
    vals_end = BS - (40 if is_root else 0)
    koff = voff = 0
    for index, (key, value) in enumerate(records):
        block[keys_start + koff:keys_start + koff + len(key)] = key
        voff += len(value)
        at = toc_off + index * toc_size
        if fixed:
            struct.pack_into('<HH', block, at, koff, voff)
        else:
            struct.pack_into('<HHHH', block, at, koff, len(key), voff, len(value))
        block[vals_end - voff:vals_end - voff + len(value)] = value
        koff += len(key)
    flags = (BTN_ROOT if is_root else 0) | (BTN_LEAF if level == 0 else 0) | (BTN_FIXED if fixed else 0)
    struct.pack_into('<HHI', block, 0x20, flags, level, len(records))
    struct.pack_into('<HH', block, 0x28, 0, ts_len)
    struct.pack_into('<HH', block, 0x2c, koff, (vals_end - voff) - (keys_start + koff))
    struct.pack_into('<HH', block, 0x30, 0xffff, 0)
    struct.pack_into('<HH', block, 0x34, 0xffff, 0)
    if is_root:
        info = footer or (0, BS, keys_size, vals_size, keys_size, vals_size, len(records), 1)
        struct.pack_into('<IIIIIIQQ', block, vals_end, *info)
    if obj:
        struct.pack_into('<QQQII', block, 0, 0, obj[0], obj[1], obj[2], obj[3])
        apfs_codec.set_cksum(block)
    return bytes(block)


def omap_tree(oid, xid, entries):
    records = sorted((struct.pack('<QQ', o, x), struct.pack('<IIQ', f, s, p)) for o, x, f, s, p in entries)
    return node(records, 0, True, obj=(oid, xid, 0x40000002, 0x0b), fixed=(16, 16),
                footer=(18, BS, 16, 16, 16, 16, len(records), 1))


def build_image(path, *, sealed=True, volume_uuid=UUID_TEXT, root_hash=ROOT_HASH,
                root_block=ROOT_CONTENT, snapshot_name=NAME):
    """Tiny two-volume-free APFS image: NXSB, container/volume omap, volume sb, root, im, snap."""
    blocks = [bytes(BS) for _ in range(BLOCKS)]
    blocks[0] = apfs_codec.build_nx({'oid': 1, 'xid': 2, 'o_type': 0x80000001,
                                     'nx_magic': b'NXSB', 'nx_block_size': BS,
                                     'nx_block_count': BLOCKS, 'nx_omap_oid': 1,
                                     'nx_max_file_systems': 1, 'fs_oids': [VOL_OID] + [0] * 99})
    blocks[1] = apfs_codec.build_omap({'oid': 1, 'xid': 2, 'o_type': 0x4000000b,
                                       'om_tree_oid': 2})
    blocks[2] = omap_tree(2, 2, [(VOL_OID, 2, 0, BS, 3)])
    blocks[3] = apfs_codec.build_volsb({
        'oid': VOL_OID, 'xid': 2, 'o_type': 0x4000000d, 'apfs_magic': b'APSB',
        'apfs_incompatible_features': 0x28 if sealed else 0x8, 'apfs_fs_index': 0,
        'apfs_root_tree_type': 0x40000002, 'apfs_snap_meta_tree_type': 0x40000002,
        'apfs_fext_tree_type': 0x40000002, 'apfs_omap_oid': 4, 'apfs_root_tree_oid': ROOT_OID,
        'apfs_integrity_meta_oid': IM_OID if sealed else 0,
        'apfs_snap_meta_tree_oid': SNAP_OID if sealed else 0,
        'apfs_vol_uuid': uuid.UUID(volume_uuid).bytes,
        'apfs_num_snapshots': 1 if sealed else 0, 'apfs_role': 1})
    blocks[4] = apfs_codec.build_omap({'oid': 4, 'xid': 2, 'o_type': 0x4000000b,
                                       'om_tree_oid': 8})
    blocks[8] = omap_tree(8, 2, [(ROOT_OID, 2, 0, BS, ROOT_PA), (IM_OID, 2, 0, BS, IM_PA)])
    blocks[ROOT_PA] = root_block
    if sealed:
        blocks[IM_PA] = apfs_codec.build_im(
            {'oid': IM_OID, 'xid': 2, 'o_type': 0x1e, 'im_version': 2, 'im_flags': 0,
             'im_hash_type': 1, 'im_root_hash_offset': 0x80}, root_hash)
        key, value = apfs_codec.build_snap_name({
            'obj_id_and_type': (11 << 60) | 0x0fffffffffffffff,
            'name_len': len(snapshot_name), 'name': snapshot_name, 'snap_xid': 3})
        blocks[SNAP_PA] = node([(key, value)], 0, True,
                               obj=(SNAP_PA, 2, 0x40000002, 0))
    # Nonzero filler outside the fixture objects; blocks 32..47 stay zero for the extent.
    for index in range(BLOCKS):
        if not any(blocks[index]) and not 32 <= index < 48:
            blocks[index] = bytes([0x5a]) * BS
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b''.join(blocks))
    return path


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = build_image(self.root / 'ipsw/os.dmg', sealed=False)
        self.sealed = build_image(self.root / 'ipsw/os.sealed.dmg', sealed=True)
        self.metadata = self.root / 'ipsw/os.sealed.json'
        blob = (struct.pack('<4I', 2, 0, 1, 32) + ROOT_HASH).ljust(208, b'\0')
        self.metadata.write_text(json.dumps({
            'volume_uuid': UUID_TEXT, 'snapshot_name': SNAPSHOT,
            'root_hash_blob_hex': blob.hex()}, indent=1) + '\n')
        measured = pack_device.measure_sealed_image(self.sealed)
        self.item = {
            'path': 'ipsw/os.dmg', 'sha256': self.digest(self.source),
            'bytes': self.source.stat().st_size, 'volume_uuid': UUID_TEXT,
            'sealed': {
                'path': 'ipsw/os.sealed.dmg', 'metadata': 'ipsw/os.sealed.json',
                'sha256': measured['sha256'], 'bytes': measured['bytes'],
                'source_sha256': self.digest(self.source),
                'root_hash': ROOT_HASH.hex(), 'snapshot_name': SNAPSHOT,
                'zero_extent': dict(measured['zero_extent'],
                                    packed_sha256=measured['packed_sha256'])},
        }

    @staticmethod
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def validate(self, item=None):
        return pack_device.sealed_system_image(self.root, 'OS', item or self.item)

    def test_accepts_matching_pair(self):
        record = self.validate()
        assert record is not None
        measured = pack_device.measure_sealed_image(self.sealed)
        self.assertEqual(measured['zero_extent'], {'offset': 32 * BS, 'length': 16 * BS})
        self.assertEqual(record['source'], str(self.sealed))
        self.assertEqual(record['raw_bytes'], measured['bytes'] - 16 * BS)
        self.assertEqual(record['sha256'], measured['packed_sha256'])
        self.assertEqual(record['zero_extent'], self.item['sealed']['zero_extent'])
        self.assertEqual(record['root_hash'], ROOT_HASH.hex())
        properties = dict(sealed_volume_properties(self.metadata, UUID_TEXT))
        self.assertEqual(properties['system-volume-auth-blob'][16:48], ROOT_HASH)
        self.assertEqual(properties['root-snapshot-name'], NAME)
        summary = pack_device.sealed_volume_summary(self.sealed)
        self.assertTrue(summary['ok'], summary['errors'])
        self.assertEqual(summary['snapshot_names'], [SNAPSHOT])
        self.assertEqual(pack_device.sealed_volume_summary(self.source)['volume_uuid'], UUID_TEXT)

    def test_storage_manifest_uses_measured_extent(self):
        record = self.validate()
        assert record is not None
        record.pop('metadata')
        record.pop('root_hash')
        record.pop('snapshot_name')
        seed = self.root / 'KernelSeed.bin'
        seed.write_bytes(b'k' * BS)
        out = self.root / 'out'
        out.mkdir()
        images = [record, {'name': 'KernelSeed', 'source': str(seed), 'format': 'raw',
                           'raw_bytes': BS, 'sha256': self.digest(seed)}]
        pack_device.storage_manifest(images, out)
        header = (out / 'root_manifest.bin').read_bytes()
        at = 24
        self.assertEqual(header[at:at + 3], b'OS\0')
        offset, raw_bytes = struct.unpack_from('<QQ', header, at + 32)
        self.assertEqual(raw_bytes, record['raw_bytes'])
        self.assertEqual(header[at + 56:at + 88].hex(), record['sha256'])
        self.assertEqual(header[at + 88:at + 112],
                         struct.pack('<8sQQ', b'MRBLZ001', 32 * BS, 16 * BS))
        self.assertEqual(json.loads((out / 'storage_images.json').read_text())[0]['zero_extent'],
                         record['zero_extent'])

    def test_refuses_mismatched_pairs(self):
        cases = [
            ('unsealed digest', lambda i: i.update(sha256='0' * 64), 'source record'),
            ('source binding', lambda i: i['sealed'].update(source_sha256='0' * 64), 'source record'),
            ('sealed size', lambda i: i['sealed'].update(bytes=i['sealed']['bytes'] + BS), 'size'),
            ('sealed digest', lambda i: i['sealed'].update(sha256='0' * 64), 'pinned digest'),
            ('old zero extent', lambda i: i['sealed'].update(
                zero_extent={'offset': BS, 'length': 16 * BS, 'packed_sha256': '0' * 64}),
             'zero extent'),
            ('packed digest', lambda i: i['sealed']['zero_extent'].update(packed_sha256='0' * 64),
             'packed digest'),
            ('metadata uuid', lambda i: i.update(volume_uuid='46A109B0-DEAF-4932-98EA-0D9ED8CE2CE1'),
             'root-matching'),
            ('metadata root hash', lambda i: i['sealed'].update(root_hash='0' * 64),
             'root hash differs'),
            ('metadata snapshot', lambda i: i['sealed'].update(snapshot_name='com.apple.os.update-2'),
             'snapshot differs'),
        ]
        for label, change, message in cases:
            with self.subTest(label=label):
                item = json.loads(json.dumps(self.item))
                change(item)
                with self.assertRaisesRegex(ValueError, message):
                    self.validate(item)

    def test_refuses_wrong_root_hash_in_image(self):
        bad_hash = bytes([0xaa]) * 32
        self.sealed = build_image(self.root / 'ipsw/os.sealed.dmg', sealed=True, root_hash=bad_hash)
        measured = pack_device.measure_sealed_image(self.sealed)
        self.item['sealed'].update(sha256=measured['sha256'],
                                   zero_extent=dict(measured['zero_extent'],
                                                    packed_sha256=measured['packed_sha256']),
                                   root_hash=bad_hash.hex())
        blob = (struct.pack('<4I', 2, 0, 1, 32) + bad_hash).ljust(208, b'\0')
        self.metadata.write_text(json.dumps({
            'volume_uuid': UUID_TEXT, 'snapshot_name': SNAPSHOT,
            'root_hash_blob_hex': blob.hex()}, indent=1) + '\n')
        with self.assertRaisesRegex(ValueError, 'root-hash check'):
            self.validate()

    def test_refuses_missing_snapshot_name(self):
        self.sealed = build_image(self.root / 'ipsw/os.sealed.dmg', sealed=True,
                                  snapshot_name=b'com.apple.os.update-ff\0')
        measured = pack_device.measure_sealed_image(self.sealed)
        self.item['sealed'].update(sha256=measured['sha256'],
                                   zero_extent=dict(measured['zero_extent'],
                                                    packed_sha256=measured['packed_sha256']))
        with self.assertRaisesRegex(ValueError, 'snapshot is absent'):
            self.validate()

    def test_refuses_unrelated_unsealed_source(self):
        other = build_image(self.root / 'ipsw/os.dmg', sealed=False,
                            volume_uuid='46A109B0-DEAF-4932-98EA-0D9ED8CE2CE1')
        self.item['sha256'] = self.digest(other)
        self.item['sealed']['source_sha256'] = self.item['sha256']
        with self.assertRaisesRegex(ValueError, 'matching unsealed volume'):
            self.validate()


class Measure(unittest.TestCase):
    def test_largest_zero_run_and_packed_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'image'
            data = (b'\x11' * (4 * BS) + bytes(6 * BS) + b'\x22' * (2 * BS)
                    + bytes(10 * BS) + b'\x33' * (3 * BS))
            path.write_bytes(data)
            measured = pack_device.measure_sealed_image(path)
            self.assertEqual(measured['zero_extent'], {'offset': 12 * BS, 'length': 10 * BS})
            self.assertEqual(measured['sha256'], hashlib.sha256(data).hexdigest())
            packed = data[:12 * BS] + data[22 * BS:]
            self.assertEqual(measured['packed_sha256'], hashlib.sha256(packed).hexdigest())

    def test_leading_zero_run_is_not_an_extent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'image'
            data = bytes(8 * BS) + b'\x44' * (4 * BS)
            path.write_bytes(data)
            measured = pack_device.measure_sealed_image(path)
            self.assertIsNone(measured['zero_extent'])
            self.assertEqual(measured['packed_sha256'], measured['sha256'])

    def test_no_zero_run_is_raw(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'image'
            data = b'\x55' * (4 * BS)
            path.write_bytes(data)
            measured = pack_device.measure_sealed_image(path)
            self.assertIsNone(measured['zero_extent'])
            self.assertEqual(measured['packed_sha256'], measured['sha256'])


class Profile(unittest.TestCase):
    def test_system_profile_pins_the_sealed_os_record(self):
        profile = json.loads((HERE.parents[1] / 'profiles/system.json').read_text())
        os_image = profile['images']['OS']
        sealed = os_image['sealed']
        self.assertEqual(sealed['source_sha256'], os_image['sha256'])
        self.assertEqual(sealed['bytes'], os_image['bytes'])
        self.assertNotEqual(sealed['zero_extent']['offset'], os_image['zero_extent']['offset'])
        for key in ('sha256', 'root_hash'):
            self.assertEqual(len(sealed[key]), 64)
        self.assertEqual(len(sealed['zero_extent']['packed_sha256']), 64)
        self.assertEqual(sealed['snapshot_name'], 'com.apple.os.update-1e8')


if __name__ == '__main__':
    unittest.main()
