# Preparing marble storage — owner procedure

Measured POCO F5 geometry (`B/swarm-boot/packaging/slice3/evidence-device.log:57-67`):
4096-byte sectors, 31,229,952 sectors = 127,917,883,392 B; GPT count 64, width 128,
entry LBA 2, 16 KiB entry area = 4 sectors; `userdata` 3,107,328..30,640,122; backup GPT
region at LBA 31,229,947..31,229,951 = offset 127,917,862,912.

| # | Step | Bytes written | Destroyed | Undo |
| --- | --- | --- | --- | --- |
| 1 | Rebuild `profiles/storage.json` for this phone's Data volume and run `collect_inputs.py board` | 0 | nothing | `git revert` |
| 2 | `prepare_storage.py --cache DIR --serial S --size-gib M` | 0 (read-only) | nothing | discard `DIR` |
| 3 | Shrink F2FS through the decrypted `/data` mount (`dual_sys/f2fs-shrink.c`) | 0 to the partition table | nothing (files stay) | none; the removed tail cannot be re-added |
| 4 | `apply_storage_plan.py --cache DIR --serial S --mapped /dev/block/mapper/userdata --backup FILE --confirm` | 45,056 | the old GPT (saved in `FILE`) and the tail of Android `userdata` | step 5 |
| 5 | `apply_storage_plan.py --cache DIR --serial S --backup FILE --restore --confirm` | 45,056 | the new GPT | re-run step 4 |

## 1. Make the storage record describe this phone

`profiles/storage.json` still describes the 256 GB unit that booted 24B119
(`data_logical_bytes` 257,698,037,760, `minimum_bytes` 274,672,386,048). This phone is
127,917,883,392 B, so `prepare_storage.py` refuses at argument parsing
(`evidence-device.log:76-82`). Owner picks the Data size, builds the seed on a host
allowed to run `hdiutil`, and records the container's real size and volume UUID.

## 2. Plan (read-only)

```sh
python scripts/prepare_storage.py --cache DIR --serial S --size-gib M
```

Reads the primary and backup GPT (6 + 5 sectors) and the decrypted F2FS superblock, and
writes `storage_plan.json`, `sda_gpt_primary.bin`, `sda_gpt_backup.bin`,
`f2fs_superblock.bin`, `sda_gpt_primary_new.bin`, `sda_gpt_backup_new.bin` into `DIR`.
Nothing is written to the phone. The plan records the device identity (a hash of the disk
GUID, disk size, sector size, userdata start and userdata partition GUID).

## 3. Shrink F2FS first

`shared/source/scripts/dual_sys/f2fs-shrink.c shrink RAW PART_BYTES OLD_BLOCKS LIMIT_BLOCKS`
shrinks the mounted filesystem through `F2FS_IOC_RESIZE_FS` (`f2fs-shrink.c:243-254`).
It must run before the GPT changes because the kernel will not shrink a filesystem to a
smaller partition. The shrink is online and keeps every file; it refuses when
`before - request >= f_bavail` (`f2fs-shrink.c:246-247`). Unmount `/data` normally
afterwards (`twrp.sh:56`) — a lazy unmount is not acceptable.

Raw `userdata` block 0 has no F2FS magic (`evidence-device.log:65-70`) because the
partition is metadata-encrypted: the filesystem is visible only through
`/dev/block/mapper/userdata`, a device-mapper node with one slave and the same length as
the raw partition (`f2fs-shrink.c:121-136,217-218`). The shrink therefore needs the
decrypted mapping, i.e. a recovery that can decrypt `/data` or a running Android.

## 4. Write the GPT

```sh
python scripts/apply_storage_plan.py --cache DIR --serial S \
    --mapped /dev/block/mapper/userdata --backup FILE --confirm
```

Without `--confirm` it prints the writes and touches nothing. With it:

0. on a phone, requires a rooted recovery (`id -u` 0, `ro.twrp.version` set,
   `sys.boot_completed` not 1) with neither `/dev/block/sda*` nor
   `/dev/block/by-name/userdata` in `/proc/mounts` — the write stages through `/tmp`;
   the check runs again before each write (`AdbDisk.verify_recovery`);
1. re-validates both saved GPT copies (header CRC, entry-array CRC, geometry, overlap,
   GUIDs) and that only `userdata` shortened and one `unixnu` entry was added;
2. re-checks `unixnu_bytes >= minimum_bytes` (free space) and the 16 KiB entry area;
3. re-reads the live primary and backup GPT regions and refuses if either byte differs
   from the saved copy or the disk identity differs from the plan;
4. checks the mapped F2FS block count equals `f2fs_new_blocks`;
5. saves the overwritten regions to `FILE` (a sparse image of the disk holding only the
   two GPT regions) and reads them back;
6. writes the **backup GPT** region first — 20,480 bytes at offset 127,917,862,912 —
   and reads it back; then the **primary GPT** region — 24,576 bytes at offset 0 — and
   reads it back;
7. re-reads both regions, re-parses the GPT and re-checks the disk identity.

Total: 45,056 bytes. Destroyed: the old partition table (in `FILE`) and, on the next
boot, the Android `userdata` tail that `unixnu` now covers.

With `--image PATH` the same code runs against a raw disk image instead of a phone.

## 5. Undo

```sh
python scripts/apply_storage_plan.py --cache DIR --serial S --backup FILE --restore --confirm
```

Writes the saved backup region (20,480 bytes at offset 127,917,862,912) and then the
saved primary region (24,576 bytes at offset 0) back, verifying each readback. The F2FS
shrink of step 3 is not undone: the filesystem stays smaller until it is grown again into
a partition that has room.

## Example numbers (Data 64 GiB, `--size-gib 80`, minimum 64 GiB)

`f2fs_old_blocks` 27,532,795 → `f2fs_request_blocks` 6,560,256 →
`f2fs_new_blocks` 6,560,763; `userdata` becomes 3,107,328..9,668,095
(26,872,905,728 B); `unixnu` 9,668,096..30,640,122 (85,901,422,592 B). No size is chosen
here; the owner picks it.
