"""Copy the Data volume template, /private/var, out of an unsealed iOS OS image without mounting it."""
import os
import plistlib
import stat
import struct
import sys
import zlib
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'shared/source/scripts'))
from unixnu import apfs_codec as codec
from unixnu import apfs_verify as apfs

OID = (1 << 60) - 1
INODE, XATTR, EXTENT, DIR_REC = 3, 4, 8, 9
STREAM = 1                                      # XATTR_DATA_STREAM
# The staged system apps live on Data like the rest of /private/var: on the sealed OS
# volume their decmpfs xattr dstreams fail apfs_get_verification_info (EINVAL).
EMPTY = set()
DISPLAY = {'CAEnableDeepFramebuffer': False, 'CAEnableFramebufferCompression': False,
           'CAEnableIOSurfaceCompression': False}


class Volume:
    """The first volume of an unsealed container, indexed by one walk of its file-system tree."""

    def __init__(self, image):
        self.image, errors = image, []
        nx = codec.parse_nx(image.block(0))
        container = apfs.load_omap(image, nx['nx_omap_oid'], errors, 'container')[0]
        sb = image.block(container[nx['fs_oids'][0]][3])
        if not apfs.obj_checksum_ok(sb):
            raise ValueError('volume superblock checksum mismatch')
        sb = codec.parse_volsb(sb)
        self.uuid = sb['apfs_vol_uuid']
        self.omap = apfs.load_omap(image, sb['apfs_omap_oid'], errors, 'volume')[0]
        if errors:
            raise ValueError(errors[0])
        self.inodes, self.children = {}, defaultdict(dict)
        self.extents, self.xattrs = defaultdict(list), defaultdict(dict)
        self.walk(sb['apfs_root_tree_oid'])

    def walk(self, oid):
        block = self.image.block(self.omap[oid][3])
        if not apfs.obj_checksum_ok(block):
            raise ValueError(f'file-system node {oid:#x} checksum mismatch')
        node = apfs.parse_node(block, None)
        for key, value in node['entries']:
            if not node['is_leaf']:
                self.walk(struct.unpack_from('<Q', value)[0])
                continue
            head = struct.unpack_from('<Q', key)[0]
            kind, oid = head >> 60, head & OID
            if kind == INODE:
                self.inodes[oid] = value
            elif kind == DIR_REC:
                name = key[12:].split(b'\0')[0].decode()
                self.children[oid][name] = struct.unpack_from('<Q', value)[0]
            elif kind == EXTENT:
                length, block_number = struct.unpack_from('<QQ', value)
                self.extents[oid].append((struct.unpack_from('<Q', key, 8)[0],
                                          length & ((1 << 56) - 1), block_number))
            elif kind == XATTR:
                flags, length = struct.unpack_from('<HH', value)
                self.xattrs[oid][key[10:].split(b'\0')[0].decode()] = flags, value[4:4 + length]

    def lookup(self, path):
        oid = 2
        for part in path.split('/'):
            oid = self.children[oid][part]
        return oid

    def owner(self, oid):
        """(mode, uid, gid)"""
        uid, gid, mode = struct.unpack_from('<IIH', self.inodes[oid], 72)
        return mode, uid, gid

    def stream(self, oid, size):
        data = bytearray(size)
        for at, length, block_number in self.extents[oid]:
            length = min(length, size - at)
            if length > 0:
                data[at:at + length] = self.image.read(block_number * apfs.BS, length)
        return bytes(data)

    def xattr(self, oid, name):
        flags, data = self.xattrs[oid][name]
        return self.stream(*struct.unpack_from('<QQ', data)) if flags & STREAM else data

    def read(self, oid):
        if 'com.apple.decmpfs' in self.xattrs[oid]:
            header = self.xattr(oid, 'com.apple.decmpfs')
            kind, size = struct.unpack_from('<IQ', header, 4)
            if kind == 4:
                return apfs.decode_rsrc_zlib(self.xattr(oid, 'com.apple.ResourceFork'), size)
            if kind == 3:
                data = header[17:] if header[16] & 15 == 15 else zlib.decompress(header[16:])
                if len(data) == size:
                    return data
            if kind == 9 and len(header) == 17 + size:
                return header[17:]
            raise ValueError(f'inode {oid:#x}: unsupported compression type {kind} or size')
        value = self.inodes[oid]
        size = apfs.parse_inode_xfields(value, 92).get(8)
        return self.stream(struct.unpack_from('<Q', value, 8)[0],
                           struct.unpack_from('<Q', size[0])[0]) if size else b''


def merge(path, values):
    """Add preferences to a plist; True when the file is new."""
    new = not path.exists()
    content = {} if new else plistlib.loads(path.read_bytes())
    path.write_bytes(plistlib.dumps(content | values, fmt=plistlib.FMT_BINARY))
    return new


def is_placeholder_container(volume, oid):
    """True when a Bundle/Application/<UUID> directory holds only a binary-less placeholder stub."""
    children = volume.children.get(oid, {})
    for name, child in children.items():
        if not name.endswith('.app') or len(name) <= 4:
            continue
        if not stat.S_ISDIR(volume.owner(child)[0]):
            continue
        app_entries = volume.children.get(child, {})
        if 'PlaceholderEntitlements.plist' not in app_entries:
            continue
        executable = name[:-4]
        if 'Info.plist' in app_entries:
            try:
                info = plistlib.loads(volume.read(app_entries['Info.plist']))
                if isinstance(info, dict) and isinstance(info.get('CFBundleExecutable'), str) and info['CFBundleExecutable']:
                    executable = info['CFBundleExecutable']
            except Exception:
                pass
        if executable not in app_entries:
            return True
    return False


def extract(image_path, root, manifest):
    """Write /private/var below root, and its modes and owners as a mkapfs manifest."""
    image = apfs.Image(str(image_path))
    try:
        volume, rows = Volume(image), {}

        var = volume.lookup('private/var')
        if volume.owner(var) != (stat.S_IFDIR | 0o755, 0, 0):
            raise ValueError('private/var must be a directory with mode 0755 and uid/gid 0')
        if root.is_symlink() or any(root.iterdir()):
            raise ValueError('template destination must be an empty directory, not a link')

        def copy(oid, path):
            expected = set()
            for name, child in volume.children[oid].items():
                if name in ('', '.', '..') or any(c in name for c in '/\0\t\r\n'):
                    raise ValueError(f'invalid template name: {name!r}')
                relative = f'{path}{name}'
                if path == 'containers/Bundle/Application/' and not name.startswith('.'):
                    mode_check = volume.owner(child)[0]
                    if stat.S_ISDIR(mode_check) and is_placeholder_container(volume, child):
                        continue
                expected.add(name)
                mode, uid, gid = rows[relative] = volume.owner(child)
                target = root / relative
                if stat.S_ISDIR(mode):
                    target.mkdir()
                    if relative not in EMPTY:
                        copy(child, relative + '/')
                elif stat.S_ISREG(mode):
                    with target.open('xb') as stream:
                        stream.write(volume.read(child))
                elif stat.S_ISLNK(mode):
                    os.symlink(volume.xattr(child, 'com.apple.fs.symlink').split(b'\0')[0], os.fsencode(target))
                else:
                    raise ValueError(f'{relative}: unsupported file type {mode:o}')

            # mkapfs resolves manifest components by exact spelling from os.listdir.
            if expected != set(os.listdir(root / path)):
                raise ValueError(f'unresolved template entries under private/var/{path}')

        copy(var, '')
    finally:
        image.close()
    # backboardd reads these before any of our code can run, so the volume has to carry them.
    for home in ('root', 'mobile'):
        for directory in (home, f'{home}/Library', f'{home}/Library/Preferences'):
            if directory not in rows or not stat.S_ISDIR(rows[directory][0]):
                raise ValueError(f'expected template directory: {directory}')
        for name in ('backboardd', '.GlobalPreferences'):
            relative = f'{home}/Library/Preferences/{name}.plist'
            target = root / relative
            if relative in rows:
                if not stat.S_ISREG(rows[relative][0]):
                    raise ValueError(f'expected regular preference file: {relative}')
            elif os.path.lexists(target):
                raise ValueError(f'aliased preference path: {relative}')
            if merge(target, DISPLAY):
                rows[relative] = (stat.S_IFREG | 0o644, *rows[home][1:])
    manifest.write_text(''.join(f'{mode:o}\t{uid}\t{gid}\t{path}\n' for path, (mode, uid, gid) in rows.items()))
