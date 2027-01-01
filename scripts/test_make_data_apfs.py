"""Tests for the offline Data APFS container creator (scripts/make_data_apfs.py).

The checks read the image back with shared/source/scripts/unixnu (apfs_verify, apfs_codec), the
independent parsers of Apple's on-disk structures, never with mkapfs's own bookkeeping.
"""
import json
import os
import plistlib
import random
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'shared/source/scripts'))
import data_template  # noqa: E402
import make_data_apfs  # noqa: E402
import mkapfs  # noqa: E402
from unixnu import apfs_codec as C  # noqa: E402
from unixnu import apfs_verify as V  # noqa: E402

BS = 4096
GIB = 1 << 30
UUID = uuid.UUID('01234567-89ab-cdef-0123-456789abcdef')
J_INODE, J_DIR_REC = 3, 9


def jtype(key):
    return struct.unpack_from('<Q', key)[0] >> 60


def joid(key):
    return struct.unpack_from('<Q', key)[0] & ((1 << 60) - 1)


class OutputTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.image = Path(work.name) / 'out.img'
        self.record = self.image.with_suffix('.json')

    def refuse(self):
        argv = ['make_data_apfs.py', '--out', str(self.image), '--gib', '3', '--json', str(self.record)]
        with mock.patch.object(sys, 'argv', argv), mock.patch('sys.stderr'), self.assertRaises(SystemExit) as error:
            make_data_apfs.main()
        self.assertEqual(error.exception.code, 2)

    def test_alias(self):
        self.record = self.image
        self.refuse()
        self.assertFalse(self.image.exists())

    def test_existing_record(self):
        self.record.write_bytes(b'keep')
        self.refuse()
        self.assertEqual(self.record.read_bytes(), b'keep')
        self.assertFalse(self.image.exists())

    def test_dangling_links(self):
        target = self.image.with_name('missing')
        for path in (self.image, self.record):
            with self.subTest(path=path):
                path.symlink_to(target)
                self.refuse()
                self.assertFalse(target.exists())
                path.unlink()

    def test_racing_creator(self):
        layout = mkapfs.Container.layout
        for path in (self.image, self.record):
            def race(container, path=path):
                layout(container)
                with path.open('xb') as stream:
                    stream.write(b'keep')
            with self.subTest(path=path), mock.patch.object(mkapfs.Container, 'layout', race), \
                    mock.patch.object(mkapfs.Container, 'write') as write:
                self.refuse()
                write.assert_not_called()
                with path.open('rb') as stream:
                    self.assertEqual(stream.read(4), b'keep')
                path.unlink()


class DataContainerTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.dir = Path(work.name)
        self.path = self.dir / 'data.img'
        self.record = make_data_apfs.make(self.path, 3, UUID, None, 1700000000)
        self.image = V.Image(str(self.path))
        self.addCleanup(self.image.close)
        self.nx = C.parse_nx(self.image.block(0))

    def volume(self):
        """The container's only volume, found through the container object map."""
        errors = []
        omap, _ = V.load_omap(self.image, self.nx['nx_omap_oid'], errors, 'nx')
        self.assertEqual(errors, [])
        self.assertEqual(list(omap), self.nx['fs_oids'][:1])
        return self.image.block(omap[self.nx['fs_oids'][0]][3])

    def fs_records(self, vsb):
        """Every record of the volume's file-system tree."""
        errors = []
        omap, _ = V.load_omap(self.image, C.parse_volsb(vsb)['apfs_omap_oid'], errors, 'vol')
        self.assertEqual(errors, [])
        node = V.parse_node(self.image.block(omap[C.parse_volsb(vsb)['apfs_root_tree_oid']][3]), None)
        self.assertTrue(node['is_leaf'])
        return node['entries']

    def test_container_geometry_is_the_data_window(self):
        self.assertEqual(os.path.getsize(self.path), 3 * GIB)
        self.assertEqual((self.nx['nx_block_size'], self.nx['nx_block_count']), (BS, 3 * GIB // BS))
        self.assertTrue(V.obj_checksum_ok(self.image.block(0)))
        self.assertEqual(self.record['logical_bytes'], 3 * GIB)
        # the container superblock's copy in the checkpoint ring agrees with block 0
        self.assertEqual(self.image.block(self.nx['nx_xp_desc_base'] + 1), self.image.block(0))

    def test_every_object_of_the_minimum_set_is_present_and_sealed(self):
        cpm = C.parse_cpm(self.image.block(self.nx['nx_xp_desc_base']))
        self.assertTrue(V.obj_checksum_ok(self.image.block(self.nx['nx_xp_desc_base'])))
        paddr = {m['cpm_oid']: m['cpm_paddr'] for m in cpm['cpm_map']}
        for oid in (self.nx['nx_spaceman_oid'], self.nx['nx_reaper_oid']):
            self.assertIn(oid, paddr)
            self.assertTrue(V.obj_checksum_ok(self.image.block(paddr[oid])), oid)
        sm = C.Spaceman(self.image.block(paddr[self.nx['nx_spaceman_oid']]))
        self.assertEqual(sm.dev[0]['sm_block_count'], self.nx['nx_block_count'])
        self.assertEqual(sm.dev[0]['sm_free_count'], self.record['free_blocks'])
        self.assertEqual(self.nx['nx_block_count'] - sm.dev[0]['sm_free_count'],
                         sum(length // BS for _, length in self.record['extents']))

    def test_volume_is_an_unencrypted_case_sensitive_data_volume(self):
        vsb = self.volume()
        self.assertTrue(V.obj_checksum_ok(vsb))
        vol = V.parse_volume_sb(vsb)
        self.assertEqual((vol['name'], vol['role']), ('Data', 0x40))
        self.assertEqual(vol['incompat'], 0x8)          # normalization-insensitive, case-sensitive
        self.assertEqual(vol['ro_compat'], 0)
        parsed = C.parse_volsb(vsb)
        self.assertEqual(parsed['apfs_vol_uuid'], UUID.bytes)
        self.assertEqual(parsed['apfs_fs_flags'], 1)    # APFS_FS_UNENCRYPTED
        self.assertEqual(parsed['apfs_meta_crypto'][:2], b'\x05\x00')
        self.assertEqual(self.record['volume_uuid'], str(UUID).upper())

    def test_root_has_the_directories_the_first_boot_expects(self):
        entries = self.fs_records(self.volume())
        names = {}
        modes = {}
        for key, value in entries:
            if jtype(key) == J_DIR_REC and joid(key) == 2:      # entries of the volume root
                names[key[12:].split(b'\0')[0].decode()] = struct.unpack_from('<Q', value)[0]
            elif jtype(key) == J_INODE:
                modes[joid(key)] = struct.unpack('<QQQQQQQiIIIIIHHQ', value[:92])[13]
        for name in ('mobile', 'tmp', 'run', 'keybags', 'containers'):
            self.assertIn(name, names)
        self.assertEqual(modes[names['tmp']], stat.S_IFDIR | 0o1777)
        self.assertEqual(modes[names['mobile']], stat.S_IFDIR | 0o755)
        self.assertEqual(modes[2], stat.S_IFDIR | 0o755)   # the volume root

    def test_extents_are_the_used_blocks_and_the_image_is_sparse(self):
        size = os.path.getsize(self.path)
        ranges = [(offset, offset + length) for offset, length in self.record['extents']]
        for offset, length in self.record['extents']:
            self.assertEqual(offset % BS, 0)
            self.assertEqual(length % BS, 0)
            self.assertLessEqual(offset + length, size)
        self.assertEqual(ranges[0][0], 0)
        # every nonzero block is inside a listed range: nothing outside them carries data
        with open(self.path, 'rb') as stream:
            position = 0
            while chunk := stream.read(1 << 20):
                for at in range(0, len(chunk), BS):
                    if any(chunk[at:at + BS]):
                        block = position + at
                        self.assertTrue(any(low <= block < high for low, high in ranges), block)
                position += len(chunk)
        allocated = os.stat(self.path).st_blocks * 512
        self.assertLess(allocated, size // 16)

    def test_a_root_directory_is_copied_in(self):
        root = self.dir / 'var'
        (root / 'db').mkdir(parents=True)
        (root / 'db' / 'marker').write_bytes(b'x' * 5000)
        (root / 'link').symlink_to('db/marker')
        image = self.dir / 'copied.img'
        make_data_apfs.make(image, 3, UUID, root, 1700000000)
        self.image.close()
        self.image = V.Image(str(image))
        self.nx = C.parse_nx(self.image.block(0))
        names = {key[12:].split(b'\0')[0].decode(): struct.unpack_from('<Q', value)[0]
                 for key, value in self.fs_records(self.volume()) if jtype(key) == J_DIR_REC}
        self.assertIn('db', names)
        self.assertIn('link', names)
        self.assertIn('marker', {key[12:].split(b'\0')[0].decode()
                                 for key, value in self.fs_records(self.volume())
                                 if jtype(key) == J_DIR_REC and joid(key) == names['db']})

    def os_image(self, compress):
        """A small OS volume with a /private/var of known owners."""
        source = self.dir / f'os-{compress}'
        var = source / 'private/var'
        (var / 'mobile/Library/Preferences').mkdir(parents=True)
        (var / 'root/Library/Preferences').mkdir(parents=True)
        (var / 'staged_system_apps/Large.app').mkdir(parents=True)
        (var / 'db/timezone').mkdir(parents=True)
        (var / 'db/timezone/localtime').symlink_to('/usr/share/zoneinfo/UTC')
        content = random.Random(1).randbytes(20000) + bytes(150000)
        (var / 'db/blob').write_bytes(content)
        (var / 'db/empty').write_bytes(b'')
        (var / 'mobile/Library/Preferences/.GlobalPreferences.plist').write_bytes(plistlib.dumps({'Kept': 1}))
        tree = mkapfs.read_tree(source)
        manifest = self.dir / f'owners-{compress}'
        manifest.write_text('40755\t0\t0\tprivate/var\n'
                            '40711\t501\t501\tprivate/var/mobile\n'
                            '40755\t501\t501\tprivate/var/mobile/Library\n'
                            '100600\t64\t65\tprivate/var/db/blob\n')
        mkapfs.apply_manifest(tree, manifest)
        image = self.dir / f'os-{compress}.img'
        with tempfile.TemporaryFile() as spool:
            container = mkapfs.Container([mkapfs.Volume(0, 'OS', tree, compress, 10**18, spool)], 256, 'os')
            container.layout()
            container.write(str(image))
        return image, content

    def test_the_os_template_keeps_contents_modes_and_owners(self):
        for compress in (False, True):
            with self.subTest(compress=compress):
                image, content = self.os_image(compress)
                root, manifest = self.dir / f'var-{compress}', self.dir / f'manifest-{compress}'
                root.mkdir()
                data_template.extract(image, root, manifest)
                out = self.dir / f'data-{compress}.img'
                make_data_apfs.make(out, 3, UUID, root, 1700000000, manifest)
                built = V.Image(str(out))
                self.addCleanup(built.close)
                volume = data_template.Volume(built)

                def owner(path, volume=volume):
                    return volume.owner(volume.lookup(path))
                self.assertEqual(volume.owner(2), (0o40755, 0, 0))
                self.assertEqual(owner('mobile'), (0o40711, 501, 501))
                self.assertEqual(owner('db/blob'), (0o100600, 64, 65))
                self.assertEqual(volume.read(volume.lookup('db/blob')), content)
                self.assertEqual(volume.read(volume.lookup('db/empty')), b'')
                self.assertEqual(volume.xattr(volume.lookup('db/timezone/localtime'), 'com.apple.fs.symlink'),
                                 b'/usr/share/zoneinfo/UTC\0')
                # the staged apps come from the OS template; new directories follow their parent's owner
                self.assertEqual(sorted(volume.children[volume.lookup('staged_system_apps')]), ['Large.app'])
                self.assertEqual(owner('mobile/tmp'), (0o40755, 501, 501))
                self.assertEqual(owner('containers/Bundle'), (0o40755, 0, 0))
                self.assertEqual(owner('tmp'), (0o41777, 0, 0))
                # display preferences are added without losing Apple's own keys
                name = 'mobile/Library/Preferences/.GlobalPreferences.plist'
                self.assertEqual(plistlib.loads(volume.read(volume.lookup(name))),
                                 {'Kept': 1, **data_template.DISPLAY})
                self.assertEqual(owner('mobile/Library/Preferences/backboardd.plist'), (0o100644, 501, 501))

    def test_the_os_template_refuses_a_damaged_image(self):
        image, _ = self.os_image(False)
        source = V.Image(str(image))
        node = data_template.Volume(source)
        block = next(entry[3] for entry in node.omap.values())
        source.close()
        with image.open('r+b') as stream:
            stream.seek(block * BS + 100)
            stream.write(b'\xff' * 8)
        root = self.dir / 'damaged'
        root.mkdir()
        with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            data_template.extract(image, root, self.dir / 'damaged-manifest')

    def test_both_layout_sizes_are_sparse_and_keep_their_metadata_low(self):
        # 64 GiB is the dual layout (Android keeps 25.03 GiB); 89 GiB is the most the iOS-only
        # layout can give (the whole userdata is 112,774,328,320 bytes).
        for gib in (64, 89):
            with self.subTest(gib=gib):
                image = self.dir / f'large-{gib}.img'
                record = make_data_apfs.make(image, gib, UUID, None, 1700000000)
                self.assertEqual(os.path.getsize(image), gib * GIB)
                self.assertEqual(record['block_count'], gib * GIB // BS)
                # every block the installer has to write is in the first 128 MiB of the window
                self.assertLess(max(offset + length for offset, length in record['extents']), 128 << 20)
                self.assertLess(os.stat(image).st_blocks * 512, 32 << 20)
                big = V.Image(str(image))
                self.addCleanup(big.close)
                nx = C.parse_nx(big.block(0))
                self.assertEqual(nx['nx_block_count'], gib * GIB // BS)
                cpm = C.parse_cpm(big.block(nx['nx_xp_desc_base']))
                paddr = {m['cpm_oid']: m['cpm_paddr'] for m in cpm['cpm_map']}
                sm = C.Spaceman(big.block(paddr[nx['nx_spaceman_oid']]))
                self.assertEqual(sm.dev[0]['sm_chunk_count'], -(-gib * GIB // BS // (BS * 8)))
                self.assertEqual(sm.dev[0]['sm_free_count'], record['free_blocks'])
                self.assertEqual(nx['nx_block_count'] - sm.dev[0]['sm_free_count'],
                                 sum(length // BS for _, length in record['extents']))
                image.unlink()

    def test_size_limits_and_the_command_line_record(self):
        with self.assertRaisesRegex(ValueError, r'--gib must be in 3\.\.1024'):
            make_data_apfs.make(self.dir / 'too-small.img', 2, UUID)
        out = self.dir / 'cli.img'
        record = self.dir / 'cli.json'
        subprocess.run([sys.executable, '-B', str(HERE / 'make_data_apfs.py'), '--out', str(out),
                        '--gib', '3', '--uuid', '01234567-89AB-CDEF-0123-456789ABCDEF',
                        '--time', '1700000000', '--json', str(record)], check=True,
                       stdout=subprocess.DEVNULL)
        loaded = json.loads(record.read_text())
        self.assertEqual(loaded['volume_uuid'], '01234567-89AB-CDEF-0123-456789ABCDEF')
        self.assertEqual(loaded['extents'], self.record['extents'])
        again = subprocess.run([sys.executable, '-B', str(HERE / 'make_data_apfs.py'),
                                '--out', str(out), '--gib', '3'], capture_output=True, text=True)
        self.assertNotEqual(again.returncode, 0)
        self.assertIn('refuse to overwrite', again.stderr)


if __name__ == '__main__':
    unittest.main()
