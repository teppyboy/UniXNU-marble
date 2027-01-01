#!/usr/bin/env python3
"""Create the iOS Data APFS container offline: one unencrypted volume named Data.

usage: make_data_apfs.py --out IMAGE --gib N [--uuid UUID] [--os-image DMG] [--time SECONDS] [--json FILE]

The first boot takes this container as the whole Data window: NXSB in block 0 with
nx_block_size 4096 and nx_block_count == bytes/4096 (scripts/install_system.py), and one
volume whose UUID the kernel matches against the 36-character string in the KernelSeed mailbox
(package/MarbleRootDisk.cpp:511-514,411-414). No other check touches the Data volume.

The container is built with scripts/mkapfs.py, the layout of which follows apfsprogs' mkapfs.
Only the blocks that carry data are written, so the image is sparse and its nonzero ranges are
listed (--json) for a copy that leaves the rest of the window alone.

The volume root is the OS image's /private/var with Apple's modes and owners (--os-image, the
unsealed restore image; see data_template.py), plus the directories that only exist after a
first boot. Without --os-image it has only those directories, which is enough for tests.

There is no resize: every structure follows the block count, so a new size is a new, empty
container. prepare_storage.py checks that the size fits the phone.

Verification: apfsck (user space) reports the container clean. unixnu/apfs_verify.py is a
sealed-volume verifier and reports 'volume oid 0x404 is not sealed (no
APFS_INCOMPAT_SEALED_VOLUME)' for a Data volume by design (apfs_verify.py:2,338); it still
parses the container and lists the volume.
"""
import argparse
import json
import os
import stat
import sys
import tempfile
import time
import uuid
from contextlib import nullcontext
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import data_template
import mkapfs

BS = mkapfs.BS
GIB = 1 << 30
ROLE_DATA = 0x40                                # APFS_VOL_ROLE_DATA
REQUIRED_DIRS = ('keybags', 'mobile/tmp', 'tmp', 'run', 'containers/Bundle',
                 'containers/Data/System', 'containers/Shared/SystemGroup', 'containers/Temp')


def ensure_dirs(root):
    """Add the missing first-boot directories; each belongs to its parent's owner."""
    for path in REQUIRED_DIRS:
        node = root
        for part in path.split('/'):
            child = node.children.get(part)
            if child is None:
                child = node.children[part] = mkapfs.Node(part, stat.S_IFDIR | 0o755)
                child.uid, child.gid = node.uid, node.gid
            elif not stat.S_ISDIR(child.mode):
                raise ValueError(f'{path}: exists and is not a directory')
            node = child
    root.children['tmp'].mode = stat.S_IFDIR | 0o1777


def make(out, gib, volume_uuid, root_dir=None, when=None, manifest=None, *, record_path=None):
    """Write the container to `out` and return its record."""
    if not 3 <= gib <= 1024:
        raise ValueError('--gib must be in 3..1024')
    blocks = gib * GIB // BS
    root = mkapfs.read_tree(root_dir) if root_dir else mkapfs.Node('', stat.S_IFDIR | 0o755)
    if root is None:
        raise ValueError(f'{root_dir}: not a directory')
    root.mode = stat.S_IFDIR | 0o755
    if manifest:
        mkapfs.apply_manifest(root, manifest)
    ensure_dirs(root)
    volume = mkapfs.Volume(0, 'Data', root, False, (when if when is not None else int(time.time())) * 1000000000,
                           role=ROLE_DATA, volume_uuid=volume_uuid.bytes)
    container = mkapfs.Container([volume], 256, str(volume_uuid), blocks=blocks)
    container.layout()
    with open(out, 'xb') as image, (record_path.open('x') if record_path else nullcontext()) as stream:
        # Container.write opens in wb mode and closes its argument; never reopen the path.
        free = container.write(os.dup(image.fileno()))
        record = {'output': str(out), 'logical_bytes': blocks * BS, 'block_size': BS,
                  'block_count': blocks, 'free_blocks': free, 'volume_uuid': str(volume_uuid).upper(),
                  'role': ROLE_DATA, 'extents': container.ranges}
        if stream:
            stream.write(json.dumps(record, indent=2) + '\n')
        return record


def main():
    ap = argparse.ArgumentParser(description='Create the iOS Data APFS container offline: one unencrypted volume named Data.')
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--gib', type=int, required=True)
    ap.add_argument('--uuid', help='the volume UUID; default: a new random one')
    ap.add_argument('--os-image', type=Path, help='unsealed OS restore image that supplies /private/var')
    ap.add_argument('--time', type=int, help='every timestamp, in seconds; default: now')
    ap.add_argument('--json', type=Path, help='write the record here')
    args = ap.parse_args()
    for path in (args.out, args.json):
        if path is not None and os.path.lexists(path):
            ap.error('refuse to overwrite ' + str(path))
    if args.json and args.out.resolve() == args.json.resolve():
        ap.error('--out and --json must be distinct')
    try:
        volume_uuid = uuid.UUID(args.uuid) if args.uuid else uuid.uuid4()
    except ValueError as error:
        ap.error(f'invalid --uuid: {error}')
    if args.os_image is not None and not args.os_image.is_file():
        ap.error(f'not a file: {args.os_image}')
    with tempfile.TemporaryDirectory(prefix='marble-data-') as work:
        root = manifest = None
        if args.os_image:
            root, manifest = Path(work) / 'var', Path(work) / 'manifest'
            root.mkdir()
            data_template.extract(args.os_image, root, manifest)
        try:
            record = make(args.out, args.gib, volume_uuid, root, args.time, manifest, record_path=args.json)
        except FileExistsError as error:
            ap.error('refuse to overwrite ' + str(error.filename))
    print(f"make_data_apfs.py: {record['output']}: {record['block_count']} blocks of "
          f"{record['block_size']} bytes, {record['free_blocks']} free, volume UUID "
          f"{record['volume_uuid']}, {len(record['extents'])} written ranges")


if __name__ == '__main__':
    main()
