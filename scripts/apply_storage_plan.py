#!/usr/bin/env python3
"""Apply the storage plan written by prepare_storage.py, or restore the saved GPT."""
import argparse
import hashlib
import json
import os
import struct
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

DEVICE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DEVICE / 'shared/source/scripts'))
from dual_sys.gpt import GPT, require  # noqa: E402
from dual_sys.gpt import header as gpt_header  # noqa: E402
from prepare_storage import device_identity  # noqa: E402

PLAN_FILES = ('sda_gpt_primary.bin', 'sda_gpt_backup.bin',
              'sda_gpt_primary_new.bin', 'sda_gpt_backup_new.bin')
F2FS_MAGIC = 0xf2f52010
SECTOR = 4096
USERDATA = '/dev/block/by-name/userdata'


def disk_identity(gpt, total_bytes, sector):
    """Hash of the disk GUID, size and sector size; unchanged by any plan."""
    return hashlib.sha256(f'{uuid.UUID(bytes_le=gpt.h["guid"])} {total_bytes} {sector}'.encode()).hexdigest()


def gpt_identity(gpt, total_bytes, sector):
    users = [e for e in gpt.entries if e['name'] == 'userdata']
    require(len(users) == 1, 'expected exactly one userdata partition')
    return device_identity(gpt.h['guid'], total_bytes, sector,
                           users[0]['start'], uuid.UUID(users[0]['guid']).bytes_le)


def gpt_regions(blocks, sector, total_sectors):
    """(primary offset, primary length, backup offset, backup length) in bytes."""
    return 0, (2 + blocks) * sector, (total_sectors - 1 - blocks) * sector, (1 + blocks) * sector


class ImageDisk:
    """A raw disk image file. Used by the tests and for offline checks."""

    def __init__(self, path, total_bytes, sector):
        self.path, self.total_bytes, self.sector = Path(path), total_bytes, sector
        require(self.path.stat().st_size == total_bytes, 'image size differs from the plan')
        self.stream = self.path.open('r+b')

    def read(self, offset, length):
        self.stream.seek(offset)
        data = self.stream.read(length)
        require(len(data) == length, 'short read from disk image')
        return data

    def write(self, offset, data):
        require(offset % self.sector == 0 and len(data) % self.sector == 0, 'unaligned write')
        require(offset >= 0 and offset + len(data) <= self.total_bytes, 'write outside the disk')
        self.stream.seek(offset)
        self.stream.write(data)
        self.stream.flush()
        os.fsync(self.stream.fileno())

    def close(self):
        self.stream.close()


class AdbDisk:
    """The phone's disk through a rooted recovery ADB connection."""

    def __init__(self, serial, disk, sector):
        self.adb = ['adb', '-s', serial]
        self.disk, self.sector = disk, sector
        self.verify_recovery()
        self.total_bytes = int(self.shell(f'blockdev --getsize64 {disk}'))

    def shell(self, command):
        return subprocess.check_output([*self.adb, 'shell', command], text=True).strip()

    def verify_recovery(self):
        """Only the marble OrangeFox recovery (as install_system.py), with userdata not mounted."""
        require(self.shell('id -u') == '0', 'ADB shell is not root; use the OrangeFox recovery')
        require(self.shell('getprop ro.product.device') == 'marble'
                and self.shell('getprop ro.product.name') == 'fox_marble',
                'not the marble OrangeFox recovery')
        require(self.shell('getprop sys.boot_completed') != '1',
                'Android is running; boot the recovery instead')
        # A decrypted userdata is mounted through its device-mapper holder, not as sda33.
        userdata = self.shell('readlink -f ' + USERDATA)
        require(userdata.startswith('/dev/block/'), 'cannot resolve the userdata partition')
        holders = self.shell(f'ls /sys/class/block/{Path(userdata).name}/holders').split()
        busy = {USERDATA, '/dev/block/mapper/userdata', *('/dev/block/' + name for name in holders)}
        mounts = [line.split()[:2] for line in self.shell('cat /proc/mounts').splitlines()]
        require(not any(source in busy or source.startswith('/dev/block/sda') or target == '/data'
                        for source, target in mounts),
                'the disk or userdata is mounted; unmount it before writing')

    def read(self, offset, length):
        require(offset % self.sector == 0 and length % self.sector == 0, 'unaligned read')
        data = subprocess.check_output([*self.adb, 'exec-out',
            f'dd if={self.disk} bs={self.sector} skip={offset // self.sector} '
            f'count={length // self.sector} status=none'])
        require(len(data) == length, 'short read from ' + self.disk)
        return data

    def write(self, offset, data):
        require(offset % self.sector == 0 and len(data) % self.sector == 0, 'unaligned write')
        require(offset >= 0 and offset + len(data) <= self.total_bytes, 'write outside the disk')
        self.verify_recovery()
        with tempfile.NamedTemporaryFile() as local:
            local.write(data)
            local.flush()
            remote = '/tmp/marble-gpt-' + Path(local.name).name  # noqa: S108 - device staging path
            try:
                subprocess.run([*self.adb, 'push', '-Z', local.name, remote],
                               check=True, stdout=subprocess.DEVNULL)
                require(int(self.shell(f'stat -c %s {remote}')) == len(data), 'short staging transfer')
                self.shell(f'dd if={remote} of={self.disk} bs={self.sector} '
                           f'seek={offset // self.sector} count={len(data) // self.sector} '
                           'conv=notrunc,fsync status=none')
            finally:
                self.shell(f'rm -f {remote}')

    def close(self):
        pass


def load(cache):
    cache = Path(cache)
    plan_path = cache / 'storage_plan.json'
    require(plan_path.is_file(), 'missing plan: ' + str(plan_path))
    try:
        plan = json.loads(plan_path.read_text())
    except ValueError as exc:
        raise ValueError(f'{plan_path.name}: cannot read JSON') from exc
    files = {}
    for name in PLAN_FILES:
        path = cache / name
        require(path.is_file(), 'missing plan file: ' + name)
        files[name] = path.read_bytes()
    return plan, files


def check_dual(plan, old, new, sector):
    """Dual layout: userdata shortens and unixnu takes the freed tail."""
    old_entries = {e['index']: e for e in old.entries}
    new_entries = {e['index']: e for e in new.entries}
    added = set(new_entries) - set(old_entries)
    require(len(added) == 1 and set(old_entries) <= set(new_entries),
            'new GPT must add exactly one partition and remove none')
    new_index = added.pop()
    old_userdata = None
    for index, entry in old_entries.items():
        updated = new_entries[index]
        if entry['name'] == 'userdata':
            old_userdata = entry
            require(updated['name'] == 'userdata' and updated['start'] == entry['start']
                    and updated['guid'] == entry['guid'], 'userdata identity must not change')
            require(updated['end'] == plan['userdata_new_last'] < entry['end'],
                    'userdata must shrink to the planned last LBA')
        else:
            require(updated == entry, f'unexpected GPT change at entry {index}')
    if old_userdata is None:
        raise ValueError('missing userdata partition')
    unixnu = new_entries[new_index]
    require(unixnu['name'] == 'unixnu', 'the added partition must be unixnu')
    require(unixnu['start'] == plan['unixnu_first'] == plan['userdata_new_last'] + 1,
            'unixnu must follow the shrunk userdata')
    require(unixnu['end'] == plan['unixnu_last'] == old_userdata['end'],
            'unixnu must end at the old userdata last LBA')
    require((unixnu['end'] - unixnu['start'] + 1) * sector == plan['unixnu_bytes'],
            'unixnu size differs from the plan')


def check_ios_only(plan, old, new, sector):
    """iOS-only layout: userdata is removed and unixnu takes its whole range."""
    old_entries = {e['index']: e for e in old.entries}
    new_entries = {e['index']: e for e in new.entries}
    users = [e for e in old.entries if e['name'] == 'userdata']
    require(len(users) == 1, 'expected exactly one userdata partition')
    user = users[0]
    require(plan['userdata_first'] == user['start'] and plan['userdata_old_last'] == user['end'],
            'plan userdata range differs from the saved GPT')
    added = [e for e in new.entries if e['name'] == 'unixnu']
    require(len(added) == 1, 'new GPT must have exactly one unixnu partition')
    unixnu = added[0]
    require(not any(e['name'] == 'userdata' for e in new.entries),
            'userdata must be removed from the new GPT')
    require(unixnu['start'] == plan['unixnu_first'] == user['start'],
            'unixnu must start at the old userdata first LBA')
    require(unixnu['end'] == plan['unixnu_last'] == max(e['end'] for e in old.entries),
            'unixnu must end at the last occupied partition')
    require((unixnu['end'] - unixnu['start'] + 1) * sector == plan['unixnu_bytes'],
            'unixnu size differs from the plan')
    for index, entry in old_entries.items():
        if entry['name'] in ('userdata', 'unixnu'):
            continue
        require(new_entries.get(index) == entry, f'unexpected GPT change at entry {index}')
    for index, entry in new_entries.items():
        if entry['name'] == 'unixnu':
            continue
        require(old_entries.get(index) == entry, f'unexpected GPT change at entry {index}')


def check_plan(plan, files, sector, total_bytes):
    """Revalidate the plan and both GPT copies without touching a disk."""
    total_sectors = total_bytes // sector
    old = GPT(files['sda_gpt_primary.bin'], files['sda_gpt_backup.bin'], sector, total_sectors)
    new = GPT(files['sda_gpt_primary_new.bin'], files['sda_gpt_backup_new.bin'], sector, total_sectors)
    blocks = old.h['blocks']
    require(plan.get('sector') == sector and plan.get('total_bytes') == total_bytes,
            'plan geometry differs from the disk')
    require(plan.get('gpt_blocks') == blocks, 'plan GPT region differs from the disk')
    require(plan.get('gpt_backup_lba') == total_sectors - 1 - blocks,
            'plan backup LBA differs from the disk')
    identity = plan.get('identity')
    require(isinstance(identity, str) and len(identity) == 64, 'plan carries no device identity')
    require(gpt_identity(old, total_bytes, sector) == identity,
            'plan identity differs from the saved GPT')
    require(disk_identity(new, total_bytes, sector) == disk_identity(old, total_bytes, sector),
            'new GPT changes the device identity')
    for key in ('first', 'last', 'guid', 'count', 'blocks'):
        require(old.h[key] == new.h[key], 'new GPT changes ' + key)
    require(new.h['crc'] != old.h['crc'], 'new GPT entry table is unchanged')
    require(files['sda_gpt_primary_new.bin'][:sector] == files['sda_gpt_primary.bin'][:sector],
            'the protective MBR must not change')
    mode = plan.get('mode', 'dual')
    require(mode in ('dual', 'ios-only'), 'unknown plan mode')
    if mode == 'dual':
        check_dual(plan, old, new, sector)
    else:
        check_ios_only(plan, old, new, sector)
    require(plan['unixnu_bytes'] >= plan['minimum_bytes'],
            'unixnu is below the profile lower bound')
    return old, new


def check_live(disk, plan, files, sector, total_bytes):
    blocks = plan['gpt_blocks']
    primary_offset, primary_len, backup_offset, backup_len = gpt_regions(
        blocks, sector, total_bytes // sector)
    live_primary = disk.read(primary_offset, primary_len)
    live_backup = disk.read(backup_offset, backup_len)
    require(live_primary == files['sda_gpt_primary.bin'], 'primary GPT changed since planning')
    require(live_backup == files['sda_gpt_backup.bin'], 'backup GPT changed since planning')
    live = GPT(live_primary, live_backup, sector, total_bytes // sector)
    require(gpt_identity(live, total_bytes, sector) == plan['identity'],
            'device identity differs from the plan')


def check_f2fs(mapped, plan):
    """The decrypted userdata mapping must already be shrunk to the planned blocks."""
    block = mapped.read(0, 4096)
    require(struct.unpack_from('<I', block, 1024)[0] == F2FS_MAGIC, 'mapped userdata is not F2FS')
    blocks = struct.unpack_from('<Q', block, 1060)[0]
    require(blocks == plan['f2fs_new_blocks'],
            f'F2FS holds {blocks} blocks, not the planned {plan["f2fs_new_blocks"]}')


def save_backup(path, total_bytes, regions):
    path = Path(path)
    require(not path.exists(), 'backup path already exists: ' + str(path))
    with path.open('wb') as stream:
        stream.truncate(total_bytes)
        for offset, data in regions:
            stream.seek(offset)
            stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    with path.open('rb') as stream:
        for offset, data in regions:
            stream.seek(offset)
            require(stream.read(len(data)) == data, 'backup file readback failed')


def read_backup(path, total_bytes, sector):
    path = Path(path)
    with path.open('rb') as stream:
        require(os.fstat(stream.fileno()).st_size == total_bytes, 'backup size differs from the disk')
        stream.seek(sector)
        h = gpt_header(stream.read(sector), sector, 1, total_bytes // sector)
        _, primary_len, backup_offset, backup_len = gpt_regions(
            h['blocks'], sector, total_bytes // sector)
        stream.seek(0)
        primary = stream.read(primary_len)
        stream.seek(backup_offset)
        backup = stream.read(backup_len)
    GPT(primary, backup, sector, total_bytes // sector)
    return primary, backup


def plan_writes(plan, files, sector, total_bytes):
    """(offset, data, label) in the order they must be written: backup first."""
    blocks = plan['gpt_blocks']
    _, _, backup_offset, _ = gpt_regions(blocks, sector, total_bytes // sector)
    return [(backup_offset, files['sda_gpt_backup_new.bin'], 'backup GPT'),
            (0, files['sda_gpt_primary_new.bin'], 'primary GPT')]


def describe(writes):
    for offset, data, label in writes:
        print(f'{label}: offset {offset} bytes, size {len(data)} bytes, '
              f'sha256 {hashlib.sha256(data).hexdigest()}')


def apply(disk, plan, files, sector, total_bytes, backup_path, confirm):
    old, new = check_plan(plan, files, sector, total_bytes)
    writes = plan_writes(plan, files, sector, total_bytes)
    if plan.get('mode', 'dual') == 'dual':
        print('Partitions destroyed: Android userdata shrinks from LBA '
              f'{plan["userdata_first"]}..{plan["userdata_old_last"]} to '
              f'..{plan["userdata_new_last"]}; unixnu takes LBA {plan["unixnu_first"]}..{plan["unixnu_last"]}')
    else:
        print('Partitions destroyed: Android userdata is removed; unixnu takes LBA '
              f'{plan["unixnu_first"]}..{plan["unixnu_last"]}')
    describe(writes)
    if not confirm:
        print('Dry run: no device or image was written. Re-run with --confirm and --backup PATH.')
        return
    require(backup_path, '--backup PATH is required to write')
    check_live(disk, plan, files, sector, total_bytes)
    blocks = plan['gpt_blocks']
    primary_offset, primary_len, backup_offset, backup_len = gpt_regions(
        blocks, sector, total_bytes // sector)
    save_backup(backup_path, total_bytes, [
        (primary_offset, files['sda_gpt_primary.bin']),
        (backup_offset, files['sda_gpt_backup.bin'])])
    for offset, data, label in writes:
        disk.write(offset, data)
        require(disk.read(offset, len(data)) == data, label + ' readback mismatch; run --restore')
    final = GPT(disk.read(primary_offset, primary_len), disk.read(backup_offset, backup_len),
                sector, total_bytes // sector)
    require(disk_identity(final, total_bytes, sector) == disk_identity(old, total_bytes, sector),
            'device identity changed after writing; run --restore')
    print('Verified: backup GPT, primary GPT and the disk identity match the plan.')


def check_restore_target(disk, original, sector, total_bytes, force=False):
    """The backup must come from this disk, not from another unit of the same size.

    Each live copy is checked on its own: one torn write must not hide a foreign disk.
    """
    total_sectors = total_bytes // sector
    blocks = original.h['blocks']
    primary_offset, primary_len, backup_offset, backup_len = gpt_regions(blocks, sector, total_sectors)
    live_primary = disk.read(primary_offset, primary_len)
    live_backup = disk.read(backup_offset, backup_len)
    valid = 0
    for name, raw, lba in (('primary', live_primary[sector:2 * sector], 1),
                           ('backup', live_backup[-sector:], total_sectors - 1)):
        try:
            h = gpt_header(raw, sector, lba, total_sectors)
        except ValueError:
            continue
        valid += 1
        for key in ('guid', 'first', 'last', 'count', 'blocks'):
            require(h[key] == original.h[key],
                    f'live {name} GPT belongs to another disk or geometry; backup refused')
    if valid == 0:
        require(force, 'neither live GPT copy is valid; restore with --force-restore to overwrite it')
        return
    try:
        live = GPT(live_primary, live_backup, sector, total_sectors)
    except ValueError:
        return  # copies disagree; the headers matched, so restoring the backup is the repair
    saved = next((e for e in original.entries if e['name'] == 'userdata'), None)
    if saved is None:
        raise ValueError('backup has no userdata partition')
    live_user = next((e for e in live.entries if e['name'] == 'userdata'), None)
    if live_user is not None:
        require(live_user['start'] == saved['start'] and live_user['guid'] == saved['guid'],
                'userdata identity differs from the backup')


def restore(disk, backup_path, sector, total_bytes, confirm, force=False):
    primary, backup = read_backup(backup_path, total_bytes, sector)
    blocks = gpt_header(primary[sector:2 * sector], sector, 1, total_bytes // sector)['blocks']
    primary_offset, primary_len, backup_offset, backup_len = gpt_regions(
        blocks, sector, total_bytes // sector)
    original = GPT(primary, backup, sector, total_bytes // sector)
    check_restore_target(disk, original, sector, total_bytes, force)
    writes = [(backup_offset, backup, 'backup GPT'), (primary_offset, primary, 'primary GPT')]
    describe(writes)
    if not confirm:
        print('Dry run: no device or image was written. Re-run with --confirm.')
        return
    for offset, data, label in writes:
        disk.write(offset, data)
        require(disk.read(offset, len(data)) == data, label + ' restore readback mismatch')
    print('Verified: the original GPT is back on the disk.')


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--cache', required=True, type=Path, help='prepare_storage.py cache directory')
    parser.add_argument('--image', type=Path, help='raw disk image instead of a phone')
    parser.add_argument('--serial', help='ADB serial of the rooted recovery on the phone')
    parser.add_argument('--backup', type=Path, help='sparse file that holds the overwritten GPT regions')
    parser.add_argument('--mapped', type=Path, help='decrypted userdata block device to check F2FS')
    parser.add_argument('--confirm', action='store_true', help='really write; without it this is a dry run')
    parser.add_argument('--restore', action='store_true', help='write the backup regions back')
    parser.add_argument('--force-restore', action='store_true',
                        help='restore even when neither live GPT copy is readable (the disk cannot be identified)')
    args = parser.parse_args(argv)
    require(args.image is not None or args.serial is not None, 'choose --image or --serial')
    require(args.image is None or args.serial is None, 'choose only one of --image and --serial')
    require(not args.restore or args.backup is not None, '--restore requires --backup PATH')
    require(not args.force_restore or args.restore, '--force-restore requires --restore')
    return args


def open_disk(args, sector, total_bytes):
    if args.image is not None:
        return ImageDisk(args.image, total_bytes, sector)
    return AdbDisk(args.serial, '/dev/block/sda', sector)


def main(argv=None):
    args = parse_args(argv)
    try:
        plan, files = load(args.cache)
        sector = plan['sector']
        total_bytes = plan['total_bytes']
        disk = open_disk(args, sector, total_bytes)
        try:
            require(disk.total_bytes == total_bytes, 'disk size differs from the plan')
            if args.restore:
                restore(disk, args.backup, sector, total_bytes, args.confirm, args.force_restore)
            else:
                if args.mapped is not None and plan.get('mode', 'dual') == 'dual':
                    check_f2fs(ImageDisk(args.mapped, total_bytes, sector) if args.image is not None
                               else AdbDisk(args.serial, str(args.mapped), sector), plan)
                apply(disk, plan, files, sector, total_bytes, args.backup, args.confirm)
        finally:
            disk.close()
    except (ValueError, OSError, subprocess.CalledProcessError, KeyError) as exc:
        print(f'STOP: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
