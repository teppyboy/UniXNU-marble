# Preparing marble storage — owner procedure

Measured POCO F5 geometry (`B/swarm-boot/packaging/slice3/evidence-device.log:29-45,61-67`,
partition names from `B/swarm-boot/trust/marble-partitions.txt`, read from the phone with
`/proc/partitions`-style columns name, block device, start, size in 512-byte sectors):
4096-byte sectors, 31,229,952 sectors = 127,917,883,392 B; GPT count 64, width 128,
entry LBA 2, 16 KiB entry area = 4 sectors; `userdata` 3,107,328..30,640,122 (105.000 GiB);
backup GPT region at LBA 31,229,947..31,229,951 = offset 127,917,862,912.

## Layouts

Owner decision 2026-01-01: the first install is the **dual** layout, 64 GiB iOS Data and
Android still installed.

| Layout | GPT | `unixnu` | Android `userdata` | iOS Data |
| --- | --- | --- | --- | --- |
| dual (`--mode dual --size-gib 80`) | 34 entries | 9,668,096..30,640,122 = 85,901,422,592 B (80.002 GiB) | 3,107,328..9,668,095 = 26,872,905,728 B (25.027 GiB) | 64 GiB |
| iOS-only (`--mode ios-only`) | 33 entries | 3,107,328..30,640,122 = 112,774,328,320 B (105.000 GiB) | none | 64..89 GiB |

`--size-gib 80` is the smallest integer GiB that fits a 64 GiB Data profile:
`minimum_bytes` = 85,744,156,672 B (79.856 GiB); 79 GiB = 84,825,604,096 B is short, so
80 GiB (85,899,345,920 B) leaves 155,189,248 B (148 MiB) of headroom. The dual layout
gives Android 26,872,905,728 B of userdata (6,560,768 blocks, LBA 3,107,328..9,668,095),
of which F2FS sees 6,560,763 blocks. The 256-block alignment in `plan_allocation` is why
`userdata` ends at 9,668,095 and not at the aligned boundary 9,668,351: the larger figure
26,873,954,304 B (6,561,024 blocks) is not what the plan produces.

iOS-only Data range: 64..89 GiB. 89 GiB = 95,563,022,336 B fits (`minimum_bytes`
112,587,702,272 <= 112,774,328,320); 90 GiB (`minimum_bytes` 113,661,444,096) does not.

## 1. Storage record and Data container

`profiles/storage.json` describes this phone's Data volume: `data_logical_bytes`
68,719,476,736 (64 GiB), `data_volume_uuid`, `userdata_tail_reserve_bytes` 1 MiB. With
that profile `minimum_bytes` is 85,744,156,672 B, so `prepare_storage.py --size-gib 80`
is accepted and `--size-gib 79` (84,825,604,096 B) is rejected with exit code 2. The
UUID in the profile is the one `make_data_apfs.py --uuid` must use below; it is never
printed here.

Build the Data container offline (once per size and UUID) and keep the two outputs:

```sh
python3 scripts/make_data_apfs.py --out data.img --gib 64 \
    --uuid <data_volume_uuid from profiles/storage.json> \
    --os-image outputs/UniXNU_marble/inputs/system/ipsw/141-82131-106.dmg \
    --json data.json
```

- `--gib` must equal `data_logical_bytes / 1 GiB`; `--uuid` must equal
  `data_volume_uuid` — `install_system.py:96-117` rejects an image whose volume UUID or
  size differs from the profile, and `--uuid` defaults to a random UUID when omitted.
- `--os-image` is the unsealed restore image that supplies `/private/var` for the volume
  root (`scripts/data_template.py`, `scripts/make_data_apfs.py:1-30`).
- `--out` must not exist (`make_data_apfs.py:93-94`); the image is sparse and only the
  written extents are listed in `--json`.

## 2. Plan (read-only)

```sh
python scripts/prepare_storage.py --cache DIR --serial S --mode dual --size-gib 80
python scripts/prepare_storage.py --cache DIR --serial S --mode ios-only
```

Reads the primary and backup GPT and, in dual mode, the decrypted F2FS superblock; writes
`storage_plan.json`, `sda_gpt_primary.bin`, `sda_gpt_backup.bin`,
`sda_gpt_primary_new.bin`, `sda_gpt_backup_new.bin` (plus `f2fs_superblock.bin` in dual
mode) into `DIR`. Nothing is written to the phone. The plan records `mode`, `sector`,
`total_bytes`, `gpt_blocks`, `gpt_backup_lba`, `minimum_bytes` and the device identity (a
SHA-256 of the disk GUID, disk size, sector size, userdata start and userdata partition
GUID).

Dual planning also compiles `scripts/f2fs_resize.c` with `clang` into `DIR/f2fs_resize`
(`--target=aarch64-linux-gnu`, freestanding, `firmware/bin/ld.lld`) and pulls
`boot_a.img` and `boot_b.img` from the phone into `DIR` (`prepare_storage.py:188-232`).

## 3. Shrink F2FS (dual only)

Run on the phone in recovery with `/data` decrypted (the filesystem is only visible
through `/dev/block/mapper/userdata`), **before** the GPT write:

```sh
f2fs-shrink shrink RAW PART_BYTES OLD_BLOCKS LIMIT_BLOCKS
```

Arguments come straight from the plan (`DIR/storage_plan.json`):

- `RAW` — `/dev/block/mapper/userdata` (the decrypted mapping, same length as the raw
  partition; `f2fs-shrink.c:121-136,217-218`).
- `PART_BYTES` — the current userdata size in bytes,
  `(userdata_old_last - userdata_first + 1) * sector` = 112,774,328,320 for marble.
- `OLD_BLOCKS` — `f2fs_old_blocks`. For marble 27,532,795 is the partition capacity
  (112,774,328,320 / 4096); the real value is the F2FS superblock field at offset 1060
  (`prepare_storage.py:197-199`), read through the decrypted mapping because the raw
  block was encrypted at measurement (`evidence-device.log:69-73`).
- `LIMIT_BLOCKS` — `f2fs_new_blocks` (6,560,763).

It shrinks through `F2FS_IOC_RESIZE_FS` (`f2fs-shrink.c:243-254`) and refuses when the
filesystem does not fit. The owner accepts erasing Android data, so formatting the smaller
userdata instead is also acceptable.

iOS-only mode needs no F2FS step: the whole userdata partition becomes `unixnu`.

## 4. Write the GPT

```sh
python scripts/apply_storage_plan.py --cache DIR --serial S \
    [--mapped /dev/block/mapper/userdata] --backup FILE --confirm
```

Without `--confirm` it prints the writes and touches nothing. With it:

0. on a phone, requires the marble OrangeFox recovery (`ro.product.name` `fox_marble`, root,
   `sys.boot_completed` not 1) with nothing on `/dev/block/sda*`, on `/data` or on the
   device-mapper node that holds a decrypted `userdata` mounted;
   the check runs again before each write (`AdbDisk.verify_recovery`);
1. re-validates both saved GPT copies (header CRC, entry-array CRC, geometry, overlap,
   GUIDs) and the mode-specific change (dual: `userdata` shortened and one `unixnu` added;
   iOS-only: `userdata` removed, one `unixnu` over its whole range, every other entry
   byte-identical);
2. re-checks `unixnu_bytes >= minimum_bytes`;
3. re-reads the live primary and backup GPT regions and refuses if either byte differs
   from the saved copy or the disk identity differs from the plan;
4. in dual mode with `--mapped`, checks the mapped F2FS block count equals `f2fs_new_blocks`;
5. saves the overwritten regions to `FILE` (a sparse image of the disk holding only the
   two GPT regions) and reads them back;
6. writes the **backup GPT** region first — 20,480 B at offset 127,917,862,912 — and reads
   it back; then the **primary GPT** region — 24,576 B at offset 0 — and reads it back;
7. re-reads both regions, re-parses the GPT and re-checks the disk identity.

Total: 45,056 B. Destroyed: the old partition table (in `FILE`) and, on the next boot, the
Android `userdata` contents (dual: the tail; iOS-only: all of it).

With `--image PATH` the same code runs against a raw disk image instead of a phone.

## 5. First install on the empty `unixnu` partition

`unixnu` starts inside the old Android userdata (dual: byte 39,600,521,216; iOS-only:
12,727,615,488), so page 0 is not a manifest and the install must create the Data
container. Using the `data.img`/`data.json` from §1:

```sh
python3 scripts/install_system.py --serial S --new-data data.img data.json --write
```

- `--new-data` takes two arguments, `IMAGE` and the `RECORD` JSON written by `--json`
  (`scripts/install_system.py:251-252`).
- `install_system.py` writes Data first (`write_data`, `install_system.py:120-131,214-215`),
  then the OS/SystemOS/KernelSeed windows, and the manifest last (`README.md`,
  "首次安装系统卷"), so an interrupted install is re-run with the same command.
- Without `--write` it only checks.

## 6. Update, reinstall and layout switches

The installer has two paths (`scripts/install_system.py:147-157`):

- **Update** — `python3 scripts/install_system.py --serial S --write` (no `--new-data`):
  reads the manifest at `unixnu` offset 0, requires `SHNGROOT` and a `KernelSeed` window
  (`install_system.py:150-157`), and keeps the Data container.
- **First install** — `--new-data IMAGE RECORD`: refuses when page 0 of `unixnu` already
  starts with `SHNGROOT` (`iOS is already installed; --new-data would erase its Data`,
  `install_system.py:148-149`); writes a fresh empty Data container at `boundary`.

What the owner does in each case:

- **iOS already installed, same layout**: use the update path (no `--new-data`); Data is
  preserved. To replace Data with a fresh empty container there is **no flag**:
  `--new-data` refuses while the manifest is at offset 0. The manifest has to be gone
  first — roll back the GPT to Android (§7) and let Android format `userdata`, or
  overwrite the first 4096 bytes of `unixnu` — then re-apply the layout and run
  `--new-data` again.
- **Layout switch dual ↔ iOS-only**: the `unixnu` start moves (dual 39,600,521,216 B,
  iOS-only 12,727,615,488 B), so page 0 at the new start is not a manifest and the update
  path stops with `Invalid system manifest` / `Missing installed kernel window`
  (`install_system.py:150-157`). `--new-data` is accepted and is the only path: build a
  `data.img` for the profile and run §5. Do not boot between the GPT write and this
  install.
- **Reinstall after a layout switch** is the same `--new-data` command.
- **Undo** any of these with the GPT rollback (§7); the iOS windows and Data stay as bytes
  in the userdata area until Android formats it.

### Does a layout switch destroy iOS Data?

Yes. Every layout switch requires `--new-data` (§6 above), and `--new-data` writes the
fresh `data.img` over the Data container at the boundary (`install_system.py:214-215`),
whatever the size. What depends on the Data size is only where the boundary is:
`boundary = capacity - reserve - size` (`install_system.py:140-141`), and both layouts
end at LBA 30,640,122 (`package/MarbleUfs.cpp:1018-1027`).

- **Same Data size** (dual ↔ iOS-only, both 64 GiB): the boundary is 56,781,418,496 B in
  both layouts (dual 39,600,521,216 + 17,180,897,280; iOS-only 12,727,615,488 +
  44,053,803,008). The GPT write alone does not touch the container, but the required
  `--new-data` install overwrites it with the new empty container.
- **Different Data size** (for example 64 → 89 GiB in iOS-only): the boundary moves to
  12,727,615,488 + 17,210,257,408 = 29,937,872,896 B, so the new container lands
  elsewhere and the old one is left unreferenced.

In both cases the old iOS Data is lost; treat every switch as a fresh install.

## 7. Rollback to Android

```sh
python scripts/apply_storage_plan.py --cache DIR --serial S --backup FILE --restore --confirm
```

`FILE` is the backup saved at the first apply (the original Android GPT). Restore writes
the backup region (20,480 B at 127,917,862,912) then the primary region (24,576 B at 0),
verifying each readback, after checking that the backup belongs to this disk. Each live
copy is checked on its own: every copy whose header CRC validates must have the backup's
disk GUID, usable range, entry count and table width. One torn copy therefore cannot
hide a foreign disk; a backup from another phone of the same capacity is refused. When
both copies parse, the live `userdata` start LBA and partition GUID must also match the
backup; if the two copies disagree, restoring the backup is the repair.

**When neither live copy parses, the identity check cannot run**: restore then refuses
unless `--force-restore` is passed, and with it a backup from another phone would be
accepted onto the damaged disk. Only use `--force-restore` when you are sure `FILE` is
this phone's own backup.

Works from both layouts: the original 33-entry GPT comes back, `unixnu` is gone and
`userdata` spans 3,107,328..30,640,122 again.

**Erased Android user data does not come back.** Restore writes only the two GPT regions
(45,056 B); the iOS windows and Data container stay as bytes in the `userdata` area, but
they are no longer reachable from the partition table. The partition table is restored,
not the filesystem. Android will not mount `userdata`; format it on the next boot
(recovery "wipe data" or `fastboot -w`), which also clears those bytes.

## 8. Partition ownership (LUN 0, `sda`, 33 partitions)

The tool writes only the two GPT regions of `/dev/block/sda`; `check_dual`/`check_ios_only`
require every non-`userdata`/`unixnu` entry to be byte-identical. The split below is
**name-based inference** from `B/swarm-boot/trust/marble-partitions.txt` (name, block
device, start, size in 512-byte sectors), not measured ownership. Of the 33 `sda`
entries: 1 is reclaimed, 9 are classified Android-only, 23 are uncertain and left alone.

- Reclaimed in iOS-only mode: `userdata` (sda33) only.
- Android-only by name, deliberately **not** reclaimed (keeps rollback possible):
  `super` (sda32, 9 GiB), `metadata` (sda17), `cust` (sda31, 2 GiB), `misc` (sda11),
  `keystore` (sda8), `frp` (sda9), `vbmeta_system_a/b` (sda24/25), `rescue` (sda30).
- Uncertain by name, left alone: `switch`, `ssd`, `dbg`, `bk*`, `countrycode`, `logfs`,
  `ffu`, `oops`, `devinfo`, `mtdblk`, `crash_history`, `minidump`, `rawdump`, `mem`,
  `opconfig`, `mbnconfig`.
- Shared firmware, boot chain, modem and calibration — never touched: everything on
  `sdb`..`sdf` (`xbl_a/b`, `xbl_config_a/b`, `multiimgqti`, `multiimgoem`, `apdp`,
  `aop_config_a/b`, `ALIGN_TO_128K_1/2`, `cdt`, `ddr`, `uefi_a/b`, `aop`, `tz`, `hyp`,
  `modem_a/b`, `bluetooth_a/b`, `mdtp`, `mdtpsecapp_a/b`, `abl`, `dsp`, `keymaster`,
  `boot_a/b`, `devcfg`, `qupfw`, `vbmeta_a/b`, `dtbo_a/b`, `uefisecapp`, `imagefv`,
  `shrm`, `cpucp`, `featenabler`, `vendor_boot_a/b`, `qmcs`, `qweslicstore`,
  `recovery_a/b`, `xbl_ramdump`, `dip`, `splash`, `limits`, `limits-cdsp`, `toolsfv`,
  `gsort`, `storsec`, `uefivarstore`, `secdata`, `vm-data`, `mdcompress`, `connsec`,
  `tzsc`, `rtice`, `xbl_sc_*`, `modemst1/2`, `fsg`, `fsc`, `persist`,
  `bk31/32/41/42/43`).

## Example numbers (dual, Data 64 GiB, `--size-gib 80`)

`f2fs_old_blocks` 27,532,795 → `f2fs_request_blocks` 6,560,256 → `f2fs_new_blocks`
6,560,763; `userdata` 3,107,328..9,668,095 (26,872,905,728 B); `unixnu`
9,668,096..30,640,122 (85,901,422,592 B); Data container at absolute 56,781,418,496 B.
