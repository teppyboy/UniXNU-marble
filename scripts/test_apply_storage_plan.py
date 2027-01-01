import contextlib
import io
import json
import os
import struct
import tempfile
import unittest
import uuid
import zlib
from pathlib import Path
from unittest import mock

import apply_storage_plan
import prepare_storage

# Measured POCO F5 (marble) geometry: evidence-device.log:57-67, 2026-12-31.
SECTOR = 4096
TOTAL_SECTORS = 30640128          # sda alone: 125,501,964,288 bytes / 4096
TOTAL_BYTES = TOTAL_SECTORS * SECTOR
COUNT, WIDTH = 64, 128
BLOCKS = 4                        # max(16384, 64*128) / 4096
FIRST_USABLE, LAST_USABLE = 6, TOTAL_SECTORS - 1 - BLOCKS - 1
USERDATA_FIRST, USERDATA_LAST = 3107328, 30640122
OLD_BLOCKS = USERDATA_LAST - USERDATA_FIRST + 1
DISK_GUID = uuid.UUID('11111111-2222-3333-4444-555555555555')
MINIMUM = 64 << 30


def entry(name, start, end, guid):
    data = bytearray(128)
    data[:16] = uuid.UUID('0fc63daf-8483-4772-8e79-3d69d8477de4').bytes_le
    data[16:32] = guid.bytes_le
    struct.pack_into('<QQQ', data, 32, start, end, 0)
    data[56:56 + 2 * len(name)] = name.encode('utf-16le')
    return bytes(data)


def header(lba, other, entry_lba, table_crc, disk_guid=DISK_GUID):
    data = bytearray(SECTOR)
    struct.pack_into('<8sIIIIQQQQ16sQIII', data, 0, b'EFI PART', 0x10000, 92, 0, 0,
                     lba, other, FIRST_USABLE, LAST_USABLE, disk_guid.bytes_le,
                     entry_lba, COUNT, WIDTH, table_crc)
    struct.pack_into('<I', data, 16, zlib.crc32(data[:92]))
    return bytes(data)


def base_table():
    rows = [entry('metadata', 16384, 32767, uuid.uuid4())]
    rows += [entry(f'filler{i:02d}', 40000 + i * 4, 40000 + i * 4, uuid.uuid4()) for i in range(30)]
    rows += [entry('super', 748032, 3107327, uuid.uuid4()),
             entry('userdata', USERDATA_FIRST, USERDATA_LAST, uuid.uuid4())]
    assert len(rows) == 33
    table = b''.join(rows)
    return table + bytes(COUNT * WIDTH - len(table))


def gpt_bytes(table, disk_guid=DISK_GUID):
    padded = table + bytes(BLOCKS * SECTOR - len(table))
    mbr = bytearray(SECTOR)
    mbr[446 + 4] = 0xee
    mbr[510:512] = b'\x55\xaa'
    primary = (bytes(mbr) + header(1, TOTAL_SECTORS - 1, 2, zlib.crc32(table), disk_guid) + padded)
    backup = (padded + header(TOTAL_SECTORS - 1, 1, TOTAL_SECTORS - 1 - BLOCKS,
                              zlib.crc32(table), disk_guid))
    return primary, backup


class Synthetic:
    """A sparse disk image with the measured marble GPT geometry and a plan for it."""

    def __init__(self, root, disk_guid=DISK_GUID, size_gib=80, mode='dual', start='android'):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.image = self.root / 'disk.img'
        table = base_table()
        primary, backup = gpt_bytes(table, disk_guid)
        if start == 'dual':
            dual = prepare_storage.plan_allocation(
                USERDATA_FIRST, USERDATA_LAST, USERDATA_LAST, size_gib, OLD_BLOCKS, 512, MINIMUM)
            entries = bytearray(table)
            primary, backup = prepare_storage.patch_gpt(
                primary, backup, SECTOR, entries, 32, 33,
                dual['userdata_new_last'], dual['unixnu_first'], dual['unixnu_last'], True)
            table = bytes(entries)
        with self.image.open('wb') as stream:
            stream.truncate(TOTAL_BYTES)
            stream.seek(0)
            stream.write(primary)
            stream.seek((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR)
            stream.write(backup)
        self.primary, self.backup = primary, backup
        entries = bytearray(table)
        if mode == 'dual':
            plan = prepare_storage.plan_allocation(
                USERDATA_FIRST, USERDATA_LAST, USERDATA_LAST, size_gib, OLD_BLOCKS, 512, MINIMUM)
            new_primary, new_backup = prepare_storage.patch_gpt(
                primary, backup, SECTOR, entries, 32, 33,
                plan['userdata_new_last'], plan['unixnu_first'], plan['unixnu_last'], True)
            plan.update(f2fs_old_blocks=OLD_BLOCKS, f2fs_new_blocks=plan['f2fs_new_blocks'])
        else:
            userdata_end = struct.unpack_from('<Q', table, 32 * 128 + 40)[0]
            plan = prepare_storage.plan_ios_only(
                USERDATA_FIRST, userdata_end, USERDATA_LAST, MINIMUM)
            new_primary, new_backup = prepare_storage.patch_gpt_ios_only(
                primary, backup, SECTOR, entries, 32, 33 if start == 'dual' else None,
                USERDATA_FIRST, USERDATA_LAST)
        plan.update(
            sector=SECTOR, total_bytes=TOTAL_BYTES, gpt_blocks=BLOCKS,
            gpt_backup_lba=TOTAL_SECTORS - 1 - BLOCKS, minimum_bytes=MINIMUM,
            identity=apply_storage_plan.device_identity(
                disk_guid.bytes_le, TOTAL_BYTES, SECTOR, USERDATA_FIRST,
                table[32 * 128 + 16:32 * 128 + 32]))
        self.plan = plan
        self.new_primary, self.new_backup = new_primary, new_backup
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        for name, data in (('sda_gpt_primary.bin', primary), ('sda_gpt_backup.bin', backup),
                           ('sda_gpt_primary_new.bin', new_primary),
                           ('sda_gpt_backup_new.bin', new_backup)):
            (self.cache / name).write_bytes(data)
        (self.cache / 'storage_plan.json').write_text(json.dumps(plan, indent=2) + '\n')
        self.backup_path = self.root / 'gpt-backup.img'

    def disk(self, fail_at=None, torn=0):
        if fail_at is None:
            return apply_storage_plan.ImageDisk(self.image, TOTAL_BYTES, SECTOR)
        return FailingDisk(self.image, fail_at, torn)

    def read(self, offset, length):
        with self.image.open('rb') as stream:
            stream.seek(offset)
            return stream.read(length)


class FailingDisk(apply_storage_plan.ImageDisk):
    def __init__(self, path, fail_at, torn):
        super().__init__(path, TOTAL_BYTES, SECTOR)
        self.remaining, self.torn = fail_at, torn

    def write(self, offset, data):
        if self.remaining == 0:
            if self.torn:
                super().write(offset, data[:self.torn] + bytes(len(data) - self.torn))
            raise OSError('simulated power loss')
        self.remaining -= 1
        super().write(offset, data)


class ReadbackDisk(apply_storage_plan.ImageDisk):
    def __init__(self, path):
        super().__init__(path, TOTAL_BYTES, SECTOR)
        self.armed = False

    def write(self, offset, data):
        super().write(offset, data)
        if offset == 0:
            self.armed = True

    def read(self, offset, length):
        data = super().read(offset, length)
        if self.armed and offset == 0:
            self.armed = False
            return bytes(len(data))
        return data


class ApplierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.synthetic = Synthetic(self.tmp.name)

    def open_disk(self, synthetic=None, fail_at=None, torn=0):
        disk = (synthetic or self.synthetic).disk(fail_at, torn)
        self.addCleanup(disk.close)
        return disk

    def run_apply(self, disk, synthetic=None, confirm=True):
        synthetic = synthetic or self.synthetic
        plan, files = apply_storage_plan.load(synthetic.cache)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            apply_storage_plan.apply(disk, plan, files, SECTOR, TOTAL_BYTES,
                                     synthetic.backup_path, confirm)
        return out.getvalue()

    def run_restore(self, disk, synthetic=None, confirm=True, force=False):
        synthetic = synthetic or self.synthetic
        with contextlib.redirect_stdout(io.StringIO()) as out:
            apply_storage_plan.restore(disk, synthetic.backup_path, SECTOR, TOTAL_BYTES,
                                       confirm, force)
        return out.getvalue()

    def tear(self, synthetic, copy):
        """Blank one GPT header, as a torn write would."""
        offset = SECTOR if copy == 'primary' else TOTAL_BYTES - SECTOR
        with synthetic.image.open('r+b') as stream:
            stream.seek(offset)
            stream.write(bytes(SECTOR))

    def test_dry_run_lists_every_write_and_changes_nothing(self):
        out = self.run_apply(self.open_disk(), confirm=False)
        self.assertIn('backup GPT: offset 125501943808 bytes', out)
        self.assertIn('primary GPT: offset 0 bytes, size 24576 bytes', out)
        self.assertFalse(self.synthetic.backup_path.exists())
        self.assertEqual(self.synthetic.read(0, len(self.synthetic.primary)),
                         self.synthetic.primary)
        self.assertEqual(self.synthetic.read((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR,
                                             len(self.synthetic.backup)), self.synthetic.backup)

    def test_apply_writes_backup_before_primary(self):
        self.run_apply(self.open_disk())
        self.assertEqual(self.synthetic.read(0, len(self.synthetic.new_primary)),
                         self.synthetic.new_primary)
        self.assertEqual(self.synthetic.read((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR,
                                             len(self.synthetic.new_backup)),
                         self.synthetic.new_backup)
        # userdata ends right before the backup GPT; its last sector must stay untouched.
        self.assertEqual(USERDATA_LAST + 1, TOTAL_SECTORS - 1 - BLOCKS)
        self.assertEqual(self.synthetic.read(USERDATA_LAST * SECTOR, SECTOR), bytes(SECTOR))
        written = self.synthetic.backup_path
        self.assertEqual(written.read_bytes()[:len(self.synthetic.primary)],
                         self.synthetic.primary)

    def test_apply_refuses_without_confirm(self):
        self.assertFalse(self.synthetic.backup_path.exists())
        self.run_apply(self.open_disk(), confirm=False)
        self.assertFalse(self.synthetic.backup_path.exists())

    def test_apply_refuses_a_plan_from_another_device(self):
        other = Synthetic(self.tmp.name + '/other', disk_guid=uuid.UUID(int=7))
        plan, files = apply_storage_plan.load(self.synthetic.cache)
        plan['identity'] = other.plan['identity']
        with self.assertRaisesRegex(ValueError, 'plan identity differs'):
            apply_storage_plan.apply(self.open_disk(), plan, files, SECTOR, TOTAL_BYTES,
                                     self.synthetic.backup_path, True)

    def test_apply_refuses_when_the_live_gpt_changed(self):
        disk = self.open_disk()
        disk.write(2 * SECTOR, b'\x01' + disk.read(2 * SECTOR + 1, SECTOR - 1))
        with self.assertRaisesRegex(ValueError, 'primary GPT changed since planning'):
            self.run_apply(disk)
        self.assertFalse(self.synthetic.backup_path.exists())

    def test_apply_refuses_a_corrupt_new_gpt(self):
        path = self.synthetic.cache / 'sda_gpt_primary_new.bin'
        data = bytearray(path.read_bytes())
        data[SECTOR + 16] ^= 1
        path.write_bytes(bytes(data))
        with self.assertRaisesRegex(ValueError, 'GPT header CRC mismatch'):
            self.run_apply(self.open_disk())
        self.assertEqual(self.synthetic.read(0, len(self.synthetic.primary)),
                         self.synthetic.primary)

    def test_apply_refuses_when_the_profile_floor_is_not_met(self):
        plan, files = apply_storage_plan.load(self.synthetic.cache)
        plan['minimum_bytes'] = plan['unixnu_bytes'] + 1
        with self.assertRaisesRegex(ValueError, 'profile lower bound'):
            apply_storage_plan.apply(self.open_disk(), plan, files, SECTOR, TOTAL_BYTES,
                                     self.synthetic.backup_path, True)

    def test_f2fs_precondition_requires_the_shrunk_block_count(self):
        block = bytearray(4096)
        struct.pack_into('<I', block, 1024, 0xf2f52010)
        struct.pack_into('<Q', block, 1060, self.synthetic.plan['f2fs_new_blocks'])
        mapped = self.synthetic.root / 'mapped.img'
        with mapped.open('wb') as stream:
            stream.truncate(TOTAL_BYTES)
            stream.write(block)
        plan, _ = apply_storage_plan.load(self.synthetic.cache)
        device = apply_storage_plan.ImageDisk(mapped, TOTAL_BYTES, SECTOR)
        self.addCleanup(device.close)
        apply_storage_plan.check_f2fs(device, plan)
        struct.pack_into('<Q', block, 1060, self.synthetic.plan['f2fs_old_blocks'])
        device.write(0, bytes(block))
        with self.assertRaisesRegex(ValueError, 'not the planned'):
            apply_storage_plan.check_f2fs(device, plan)

    def test_interrupted_writes_roll_back_at_every_step(self):
        for fail_at in (0, 1):
            for torn in (0, 2048):
                with self.subTest(fail_at=fail_at, torn=torn):
                    synthetic = Synthetic(self.synthetic.root / f'case{fail_at}{torn}')
                    disk = synthetic.disk(fail_at=fail_at, torn=torn)
                    with self.assertRaises(OSError):
                        self.run_apply(disk, synthetic)
                    disk.close()
                    restoring = synthetic.disk()
                    self.run_restore(restoring, synthetic)
                    restoring.close()
                    self.assertEqual(synthetic.read(0, len(synthetic.primary)),
                                     synthetic.primary)
                    self.assertEqual(
                        synthetic.read((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR,
                                       len(synthetic.backup)), synthetic.backup)

    def test_readback_mismatch_stops_and_restore_repairs(self):
        disk = ReadbackDisk(self.synthetic.image)
        with self.assertRaisesRegex(ValueError, 'readback mismatch'):
            self.run_apply(disk)
        disk.close()
        self.assertEqual(self.synthetic.read((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR,
                                             len(self.synthetic.new_backup)),
                         self.synthetic.new_backup)
        self.run_restore(self.open_disk())
        self.assertEqual(self.synthetic.read(0, len(self.synthetic.primary)),
                         self.synthetic.primary)
        self.assertEqual(self.synthetic.read((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR,
                                             len(self.synthetic.backup)),
                         self.synthetic.backup)

    def test_restore_refuses_a_backup_for_another_disk_size(self):
        with self.synthetic.backup_path.open('wb') as stream:
            stream.truncate(TOTAL_BYTES - SECTOR)
        with self.assertRaisesRegex(ValueError, 'backup size differs'):
            self.run_restore(self.open_disk())

    def test_ios_only_replaces_userdata_and_keeps_every_other_entry(self):
        ios = Synthetic(self.tmp.name + '/ios', mode='ios-only')
        self.run_apply(self.open_disk(ios), ios)
        disk = ios.disk()
        self.addCleanup(disk.close)
        primary = ios.read(0, len(ios.new_primary))
        backup = ios.read((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR, len(ios.new_backup))
        self.assertEqual(primary, ios.new_primary)
        self.assertEqual(backup, ios.new_backup)
        gpt = apply_storage_plan.GPT(primary, backup, SECTOR, TOTAL_SECTORS)
        names = [e['name'] for e in gpt.entries]
        self.assertNotIn('userdata', names)
        self.assertEqual(names.count('unixnu'), 1)
        unixnu = next(e for e in gpt.entries if e['name'] == 'unixnu')
        self.assertEqual((unixnu['start'], unixnu['end']), (USERDATA_FIRST, USERDATA_LAST))
        self.assertEqual(ios.plan['unixnu_bytes'], 112774328320)
        # The other 32 entries are byte-identical to the original table.
        old = apply_storage_plan.GPT(ios.primary, ios.backup, SECTOR, TOTAL_SECTORS)
        before = [e for e in old.entries if e['name'] != 'userdata']
        after = [e for e in gpt.entries if e['name'] != 'unixnu']
        self.assertEqual(before, after)
        self.assertEqual(len(after), 32)

    def test_ios_only_interrupted_writes_roll_back(self):
        for fail_at in (0, 1):
            with self.subTest(fail_at=fail_at):
                ios = Synthetic(self.synthetic.root / f'ios{fail_at}', mode='ios-only')
                disk = ios.disk(fail_at=fail_at)
                with self.assertRaises(OSError):
                    self.run_apply(disk, ios)
                disk.close()
                self.run_restore(self.open_disk(ios), ios)
                self.assertEqual(ios.read(0, len(ios.primary)), ios.primary)
                self.assertEqual(ios.read((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR,
                                          len(ios.backup)), ios.backup)

    def test_ios_only_refuses_a_plan_that_does_not_cover_all_userdata(self):
        ios = Synthetic(self.tmp.name + '/ios-short', mode='ios-only')
        plan, files = apply_storage_plan.load(ios.cache)
        plan['unixnu_bytes'] = plan['unixnu_bytes'] - SECTOR
        with self.assertRaisesRegex(ValueError, 'unixnu size differs from the plan'):
            apply_storage_plan.apply(self.open_disk(ios), plan, files, SECTOR, TOTAL_BYTES,
                                     ios.backup_path, True)

    def test_restore_refuses_a_backup_from_another_disk(self):
        first = Synthetic(self.tmp.name + '/diskA')
        second = Synthetic(self.tmp.name + '/diskB', disk_guid=uuid.UUID(int=9))
        self.run_apply(self.open_disk(first), first)
        before = second.read(0, len(second.primary))
        with self.assertRaisesRegex(ValueError, 'belongs to another disk'):
            apply_storage_plan.restore(self.open_disk(second), first.backup_path,
                                       SECTOR, TOTAL_BYTES, True)
        self.assertEqual(second.read(0, len(second.primary)), before)

    def test_restore_refuses_a_foreign_backup_when_one_copy_is_torn(self):
        first = Synthetic(self.tmp.name + '/diskA')
        self.run_apply(self.open_disk(first), first)
        for copy in ('primary', 'backup'):
            with self.subTest(copy=copy):
                target = Synthetic(self.tmp.name + '/diskB-' + copy, disk_guid=uuid.UUID(int=9))
                self.tear(target, copy)
                before = target.read(0, len(target.primary))
                with self.assertRaisesRegex(ValueError, 'belongs to another disk'):
                    apply_storage_plan.restore(self.open_disk(target), first.backup_path,
                                               SECTOR, TOTAL_BYTES, True)
                self.assertEqual(target.read(0, len(target.primary)), before)

    def test_restore_repairs_one_torn_copy_with_the_right_backup(self):
        self.run_apply(self.open_disk())
        for copy in ('primary', 'backup'):
            with self.subTest(copy=copy):
                self.tear(self.synthetic, copy)
                self.run_restore(self.open_disk())
                self.assertEqual(self.synthetic.read(0, len(self.synthetic.primary)),
                                 self.synthetic.primary)
                self.assertEqual(self.synthetic.read((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR,
                                                     len(self.synthetic.backup)),
                                 self.synthetic.backup)

    def test_restore_refuses_both_copies_torn_without_force(self):
        self.run_apply(self.open_disk())
        self.tear(self.synthetic, 'primary')
        self.tear(self.synthetic, 'backup')
        torn = self.synthetic.read(0, len(self.synthetic.primary))
        with self.assertRaisesRegex(ValueError, 'neither live GPT copy is valid'):
            self.run_restore(self.open_disk())
        self.assertEqual(self.synthetic.read(0, len(self.synthetic.primary)), torn)
        self.run_restore(self.open_disk(), force=True)
        self.assertEqual(self.synthetic.read(0, len(self.synthetic.primary)),
                         self.synthetic.primary)

    def test_force_restore_requires_restore(self):
        with self.assertRaisesRegex(ValueError, '--force-restore requires --restore'):
            apply_storage_plan.parse_args(['--cache', 'x', '--image', 'y', '--force-restore'])

    def test_rollback_from_dual_restores_the_android_layout(self):
        self.run_apply(self.open_disk())
        self.run_restore(self.open_disk())
        primary = self.synthetic.read(0, len(self.synthetic.primary))
        backup = self.synthetic.read((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR,
                                     len(self.synthetic.backup))
        self.assertEqual(primary, self.synthetic.primary)
        self.assertEqual(backup, self.synthetic.backup)
        gpt = apply_storage_plan.GPT(primary, backup, SECTOR, TOTAL_SECTORS)
        self.assertEqual([e['name'] for e in gpt.entries].count('unixnu'), 0)
        user = next(e for e in gpt.entries if e['name'] == 'userdata')
        self.assertEqual((user['start'], user['end']), (USERDATA_FIRST, USERDATA_LAST))

    def test_rollback_from_ios_only_restores_the_android_layout(self):
        ios = Synthetic(self.synthetic.root / 'ios-rb', mode='ios-only')
        self.run_apply(self.open_disk(ios), ios)
        self.run_restore(self.open_disk(ios), ios)
        self.assertEqual(ios.read(0, len(ios.primary)), ios.primary)
        self.assertEqual(ios.read((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR, len(ios.backup)),
                         ios.backup)

    def test_rollback_to_android_after_dual_then_ios_only(self):
        ios = Synthetic(self.synthetic.root / 'dual-then-ios', mode='ios-only', start='dual')
        self.run_apply(self.open_disk(ios), ios)
        primary = ios.read(0, len(ios.new_primary))
        gpt = apply_storage_plan.GPT(primary, ios.read((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR,
                                                       len(ios.new_backup)), SECTOR, TOTAL_SECTORS)
        names = [e['name'] for e in gpt.entries]
        self.assertEqual(names.count('unixnu'), 1)
        self.assertEqual(names.count('userdata'), 0)
        self.assertEqual(names.count('super'), 1)
        self.run_restore(self.open_disk(ios), ios)
        restored = ios.read(0, len(ios.primary))
        self.assertEqual(restored, ios.primary)
        self.assertEqual(
            apply_storage_plan.GPT(restored, ios.read((TOTAL_SECTORS - 1 - BLOCKS) * SECTOR,
                                                      len(ios.backup)), SECTOR, TOTAL_SECTORS).entries,
            apply_storage_plan.GPT(ios.primary, ios.backup, SECTOR, TOTAL_SECTORS).entries)

    def test_main_is_a_dry_run_by_default(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = apply_storage_plan.main(
                ['--cache', str(self.synthetic.cache), '--image', str(self.synthetic.image)])
        self.assertEqual(code, 0)
        self.assertIn('Dry run', out.getvalue())
        self.assertEqual(self.synthetic.read(0, len(self.synthetic.primary)),
                         self.synthetic.primary)

    def test_main_applies_and_restores_the_image(self):
        code = apply_storage_plan.main(
            ['--cache', str(self.synthetic.cache), '--image', str(self.synthetic.image),
             '--backup', str(self.synthetic.backup_path), '--confirm'])
        self.assertEqual(code, 0)
        self.assertEqual(self.synthetic.read(0, len(self.synthetic.new_primary)),
                         self.synthetic.new_primary)
        code = apply_storage_plan.main(
            ['--cache', str(self.synthetic.cache), '--image', str(self.synthetic.image),
             '--backup', str(self.synthetic.backup_path), '--restore', '--confirm'])
        self.assertEqual(code, 0)
        self.assertEqual(self.synthetic.read(0, len(self.synthetic.primary)),
                         self.synthetic.primary)


FAKE_ADB = """#!/bin/sh
# fake adb: -s SERIAL shell CMD
cmd="$4"
case "$cmd" in
  'id -u') printf '%s\\n' "${FAKE_ROOT:-0}";;
  'getprop ro.product.device') echo marble;;
  'getprop ro.product.name') printf '%s\\n' "$FAKE_NAME";;
  'readlink -f /dev/block/by-name/userdata') printf '%s\\n' "$FAKE_USERDATA";;
  'ls /sys/class/block/sda33/holders') echo dm-47;;
  'getprop sys.boot_completed') printf '%s\\n' "${FAKE_BOOT-}";;
  'cat /proc/mounts') cat "$FAKE_MOUNTS";;
  'blockdev --getsize64 '*) printf '%s\\n' "$FAKE_BYTES";;
  *) echo "fake adb: $cmd" >&2; exit 1;;
esac
"""


class AdbRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        bindir = Path(self.tmp.name) / 'bin'
        bindir.mkdir()
        adb = bindir / 'adb'
        adb.write_text(FAKE_ADB)
        adb.chmod(0o755)
        self.mounts = Path(self.tmp.name) / 'mounts'
        self.mounts.write_text('tmpfs /tmp tmpfs rw 0 0\n/dev/block/sdb1 /vendor ext4 ro 0 0\n')
        self.env = {'PATH': f'{bindir}:{os.environ["PATH"]}', 'FAKE_MOUNTS': str(self.mounts),
                    'FAKE_BYTES': str(TOTAL_BYTES), 'FAKE_ROOT': '0', 'FAKE_NAME': 'fox_marble',
                    'FAKE_USERDATA': '/dev/block/sda33',
                    'FAKE_BOOT': ''}

    def open_adb(self, **overrides):
        patcher = mock.patch.dict(os.environ, dict(self.env, **overrides))
        patcher.start()
        self.addCleanup(patcher.stop)
        disk = apply_storage_plan.AdbDisk('SERIAL', '/dev/block/sda', SECTOR)
        self.addCleanup(disk.close)
        return disk

    def test_adb_reads_the_disk_size_in_a_rooted_recovery(self):
        self.assertEqual(self.open_adb().total_bytes, TOTAL_BYTES)

    def test_adb_refuses_android(self):
        with self.assertRaisesRegex(ValueError, 'Android is running'):
            self.open_adb(FAKE_BOOT='1')

    def test_adb_refuses_a_non_recovery_shell(self):
        with self.assertRaisesRegex(ValueError, 'not the marble OrangeFox recovery'):
            self.open_adb(FAKE_NAME='marble_global')

    def test_adb_refuses_a_non_root_shell(self):
        with self.assertRaisesRegex(ValueError, 'not root'):
            self.open_adb(FAKE_ROOT='1000')

    def test_adb_refuses_a_mounted_disk_or_userdata(self):
        for line in ('/dev/block/sda33 /data f2fs rw 0 0\n',
                     '/dev/block/by-name/userdata /data f2fs rw 0 0\n',
                     '/dev/block/dm-47 /data f2fs rw 0 0\n',
                     '/dev/block/dm-47 /sdcard f2fs rw 0 0\n',
                     '/dev/block/mapper/userdata /mnt f2fs rw 0 0\n'):
            with self.subTest(mount=line.split()[0]):
                self.mounts.write_text(line)
                with self.assertRaisesRegex(ValueError, 'mounted'):
                    self.open_adb()

    def test_adb_allows_other_mapped_partitions_but_needs_userdata(self):
        self.mounts.write_text('/dev/block/dm-3 /system_root ext4 ro 0 0\n')
        self.assertEqual(self.open_adb().total_bytes, TOTAL_BYTES)
        with self.assertRaisesRegex(ValueError, 'cannot resolve'):
            self.open_adb(FAKE_USERDATA='')

    def test_adb_rechecks_recovery_before_each_write(self):
        disk = self.open_adb()
        self.mounts.write_text('/dev/block/by-name/userdata /data f2fs rw 0 0\n')
        with self.assertRaisesRegex(ValueError, 'mounted'):
            disk.write(0, bytes(SECTOR))


if __name__ == '__main__':
    unittest.main()
