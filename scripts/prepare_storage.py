#!/usr/bin/env python3
"""Save Android boot/GPT backups and calculate the marble UFS allocation."""
import argparse
import hashlib
import json
import shlex
import struct
import subprocess
import uuid
import zlib
from pathlib import Path

from marble_workspace import read_json

MIB = 1 << 20
LINUX_DATA = uuid.UUID('0fc63daf-8483-4772-8e79-3d69d8477de4').bytes_le


def device_identity(disk_guid, total_bytes, sector, userdata_first, userdata_guid):
    """Stable hash of the disk's own GPT identity; never printed in the clear."""
    text = (f'{uuid.UUID(bytes_le=disk_guid)} {total_bytes} {sector} '
            f'{userdata_first} {uuid.UUID(bytes_le=userdata_guid)}')
    return hashlib.sha256(text.encode()).hexdigest()


def gpt_blocks(sector, entries_bytes):
    """GPT keeps a 16 KiB entry area, so the region size depends on the sector size."""
    return (max(16384, entries_bytes) + sector - 1) // sector


def finish_gpt(primary, backup, sector, entries):
    """Write both copies of the entry table and recompute the entry and header CRCs."""
    blocks = gpt_blocks(sector, len(entries))
    primary, backup = bytearray(primary), bytearray(backup)
    for data, at in ((primary, sector), (backup, blocks * sector)):
        struct.pack_into('<I', data, at + 88, zlib.crc32(entries))
        struct.pack_into('<I', data, at + 16, 0)
        size = struct.unpack_from('<I', data, at + 12)[0]
        struct.pack_into('<I', data, at + 16, zlib.crc32(data[at:at + size]))
    primary[2 * sector:2 * sector + len(entries)] = entries
    backup[:len(entries)] = entries
    return bytes(primary), bytes(backup)


def patch_gpt(primary, backup, sector, entries, userdata_index, free_index,
              new_last, new_first, last, fresh):
    """Shorten userdata and add unixnu in both GPT copies, with fresh CRCs."""
    struct.pack_into('<Q', entries, userdata_index * 128 + 40, new_last)
    entry = bytearray(entries[free_index * 128:(free_index + 1) * 128])
    if fresh:
        entry[:16] = LINUX_DATA
        entry[16:32] = uuid.uuid4().bytes_le
    struct.pack_into('<QQ', entry, 32, new_first, last)
    entry[56:68] = 'unixnu'.encode('utf-16le')
    entries[free_index * 128:(free_index + 1) * 128] = entry
    return finish_gpt(primary, backup, sector, entries)


def patch_gpt_ios_only(primary, backup, sector, entries, userdata_index, unixnu_index, first, last):
    """Replace userdata with unixnu over its whole range; drop any earlier unixnu entry."""
    if unixnu_index is not None:
        entries[unixnu_index * 128:(unixnu_index + 1) * 128] = bytes(128)
    entry = bytearray(128)
    entry[:16] = LINUX_DATA
    entry[16:32] = uuid.uuid4().bytes_le
    struct.pack_into('<QQ', entry, 32, first, last)
    entry[56:68] = 'unixnu'.encode('utf-16le')
    entries[userdata_index * 128:(userdata_index + 1) * 128] = entry
    return finish_gpt(primary, backup, sector, entries)


def minimum_bytes(storage, system):
    """Lower bound only: the actual KernelSeed depends on the build."""
    cursor = MIB
    for name in ('OS', 'Cryptex1,SystemOS'):
        image = system['images'][name].get('sealed', system['images'][name])
        gap = image.get('zero_extent')
        packed = image['bytes'] - (gap['length'] if gap else 0)
        cursor += packed + (-packed % MIB)
    # Firmware plus the 1 MiB mailbox rounds to at least 2 MiB before UFS clearance.
    return (cursor + 2*MIB + 4*MIB + storage['data_logical_bytes']
            + storage['userdata_tail_reserve_bytes'])


def profile_minimum():
    profiles = Path(__file__).resolve().parents[1] / 'profiles'
    return minimum_bytes(read_json(profiles / 'storage.json'),
                         read_json(profiles / 'system.json'))


def check_device_fit(first, last, minimum, sector=4096):
    """The profile floor must fit after Android userdata, whatever --size-gib says."""
    available = (last + 1 - first) * sector
    if minimum > available:
        raise RuntimeError(f'storage profile lower bound ({minimum} bytes) exceeds the space '
                           f'after Android userdata ({available} bytes)')
    return available


def plan_allocation(first, last, old_userdata_last, size_gib, old_blocks, section, minimum, sector=4096):
    align = MIB // sector
    boundary = (last + 1 - size_gib * 1024**3 // sector) // align * align
    if boundary <= first:
        raise RuntimeError('Requested allocation exceeds the space after Android userdata')
    # old_blocks and section are F2FS 4 KiB blocks; limit is in disk sectors.
    limit = (boundary - first) * sector // 4096
    request = (limit - old_blocks % section) // section * section
    actual = request + old_blocks % section
    if not 0 < actual < old_blocks:
        raise RuntimeError('Requested allocation must shrink the current Android filesystem')
    new_first = (first + actual * 4096 // sector + align - 1) // align * align
    unixnu_bytes = (last - new_first + 1) * sector
    if unixnu_bytes < minimum:
        raise RuntimeError(f'UnixNU allocation ({unixnu_bytes} bytes) is below the profile lower bound '
                           f'({minimum} bytes)')
    return {'f2fs_old_blocks': old_blocks, 'f2fs_request_blocks': request, 'f2fs_new_blocks': actual,
            'userdata_first': first, 'userdata_old_last': old_userdata_last,
            'userdata_new_last': new_first - 1, 'unixnu_first': new_first, 'unixnu_last': last,
            'unixnu_bytes': unixnu_bytes}


def plan_ios_only(first, userdata_last, last, minimum, sector=4096):
    """iOS-only layout: userdata and any earlier unixnu become one unixnu partition."""
    unixnu_bytes = (last - first + 1) * sector
    if unixnu_bytes < minimum:
        raise RuntimeError(f'UnixNU allocation ({unixnu_bytes} bytes) is below the profile lower bound '
                           f'({minimum} bytes)')
    return {'mode': 'ios-only', 'userdata_first': first, 'userdata_old_last': userdata_last,
            'unixnu_first': first, 'unixnu_last': last, 'unixnu_bytes': unixnu_bytes}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--cache', required=True, type=Path)
    parser.add_argument('--serial', required=True)
    parser.add_argument('--mode', choices=('dual', 'ios-only'), default='dual')
    parser.add_argument('--size-gib', type=int)
    args = parser.parse_args(argv)
    if not args.serial.strip():
        parser.error('--serial must not be blank')
    minimum = profile_minimum()
    if args.mode == 'dual':
        if args.size_gib is None:
            parser.error('--size-gib is required for the dual layout')
        if args.size_gib <= 0:
            parser.error('--size-gib must be positive')
        if args.size_gib * 1024**3 < minimum:
            parser.error(f'--size-gib is below the profile lower bound ({minimum} bytes); '
                         'actual KernelSeed size may require additional space')
    elif args.size_gib is not None:
        parser.error('--size-gib is only used by the dual layout')
    return args


def main():
    args = parse_args()
    minimum = profile_minimum()
    cache = args.cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    def read(command):
        return subprocess.check_output(['adb','-s',args.serial,'exec-out','su -c '+shlex.quote(command)])
    sector=int(read('blockdev --getss /dev/block/sda'))
    total_bytes=int(read('blockdev --getsize64 /dev/block/sda'))
    if sector not in (512,4096) or total_bytes<=0 or total_bytes%sector:
        raise RuntimeError('Unexpected marble disk geometry')
    total=total_bytes//sector
    header=read(f'dd if=/dev/block/sda bs={sector} skip=1 count=1 2>/dev/null')
    entry_lba,count,entry_size=struct.unpack_from('<QII',header,72)
    if count!=64 or entry_size!=128 or entry_lba!=2:
        raise RuntimeError('Unexpected marble GPT geometry')
    blocks=gpt_blocks(sector,count*entry_size)
    primary=read(f'dd if=/dev/block/sda bs={sector} count={2+blocks} 2>/dev/null')
    entries=bytearray(primary[2*sector:2*sector+count*entry_size])
    names=[entries[i*128+56:(i+1)*128].decode('utf-16le').rstrip('\0') for i in range(count)]
    index=names.index('userdata');first,last=struct.unpack_from('<QQ',entries,index*128+32)
    userdata_old_last=last
    unixnu_index=names.index('unixnu') if 'unixnu' in names else None
    if unixnu_index is not None:
        old_first,old_last=struct.unpack_from('<QQ',entries,unixnu_index*128+32)
        if old_first!=last+1:
            raise RuntimeError('UniXNU must follow Android userdata')
        last=old_last
    if any(struct.unpack_from('<Q',entries,i*128+40)[0]>last
           for i,name in enumerate(names) if name):
        raise RuntimeError('UniXNU allocation must end at the last occupied partition')
    check_device_fit(first, last, minimum, sector)
    backup_lba=total-1-blocks
    backup=read(f'dd if=/dev/block/sda bs={sector} skip={backup_lba} count={1+blocks} 2>/dev/null')
    saved=[('sda_gpt_primary.bin',primary),('sda_gpt_backup.bin',backup)]
    if args.mode == 'dual':
        linker=Path(__file__).resolve().parents[1]/'firmware/bin/ld.lld'
        subprocess.run(['clang','--target=aarch64-linux-gnu','-O2','-ffreestanding','-fno-stack-protector',
                        '-nostdlib','-static','-fuse-ld='+str(linker),str(Path(__file__).with_name('f2fs_resize.c')),
                        '-o',str(cache/'f2fs_resize')],check=True)
        superblock=read('dd if=/dev/block/mapper/userdata bs=4096 count=1 2>/dev/null')
        if struct.unpack_from('<I',superblock,1024)[0]!=0xf2f52010:
            raise RuntimeError('Android userdata requires F2FS')
        old_blocks=struct.unpack_from('<Q',superblock,1060)[0]
        log_seg,segs_per_sec=struct.unpack_from('<II',superblock,1044)
        section=(1<<log_seg)*segs_per_sec
        plan = plan_allocation(first, last, userdata_old_last, args.size_gib, old_blocks, section,
                               minimum, sector)
        new_first = plan['unixnu_first']
        saved.append(('f2fs_superblock.bin',superblock))
        free=unixnu_index if unixnu_index is not None else next(i for i in range(count) if entries[i*128:i*128+16]==bytes(16))
        primary,backup=patch_gpt(primary,backup,sector,entries,index,free,new_first-1,new_first,last,unixnu_index is None)
    else:
        plan = plan_ios_only(first, userdata_old_last, last, minimum, sector)
        primary,backup=patch_gpt_ios_only(primary,backup,sector,entries,index,unixnu_index,first,last)
    plan['mode'] = args.mode
    for name,data in saved:
        path=cache/name
        if path.exists() and path.read_bytes()!=data:
            raise RuntimeError('Existing backup differs: '+str(path))
        path.write_bytes(data)
    for name in ('boot_a','boot_b'):
        path=cache/(name+'.img')
        if path.exists():continue
        with path.open('wb') as stream:
            subprocess.run(['adb','-s',args.serial,'exec-out','su -c '+shlex.quote(f'dd if=/dev/block/by-name/{name} bs=1048576 2>/dev/null')],check=True,stdout=stream)
    (cache/'sda_gpt_primary_new.bin').write_bytes(primary);(cache/'sda_gpt_backup_new.bin').write_bytes(backup)
    plan['gpt_backup_lba'] = backup_lba
    plan['gpt_blocks'] = blocks
    plan['sector'] = sector
    plan['total_bytes'] = total_bytes
    plan['minimum_bytes'] = minimum
    plan['identity'] = device_identity(header[56:72], total_bytes, sector, first,
                                       entries[index*128+16:index*128+32])
    (cache/'storage_plan.json').write_text(json.dumps(plan,indent=2)+'\n')
    print(plan)

if __name__=='__main__':main()
