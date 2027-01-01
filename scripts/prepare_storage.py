#!/usr/bin/env python3
"""Save Android boot/GPT backups and calculate the marble UFS allocation."""
import argparse
import json
import shlex
import struct
import subprocess
import uuid
import zlib
from pathlib import Path

from marble_workspace import read_json

MIB = 1 << 20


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


def check_device_fit(first, last, minimum):
    """The profile floor must fit after Android userdata, whatever --size-gib says."""
    available = (last + 1 - first) * 4096
    if minimum > available:
        raise RuntimeError(f'storage profile lower bound ({minimum} bytes) exceeds the space '
                           f'after Android userdata ({available} bytes)')
    return available


def plan_allocation(first, last, old_userdata_last, size_gib, old_blocks, section, minimum):
    boundary = (last + 1 - size_gib * 1024**3 // 4096) // 256 * 256
    if boundary <= first:
        raise RuntimeError('Requested allocation exceeds the space after Android userdata')
    limit = boundary - first
    request = (limit - old_blocks % section) // section * section
    actual = request + old_blocks % section
    if not 0 < actual < old_blocks:
        raise RuntimeError('Requested allocation must shrink the current Android filesystem')
    new_first = (first + actual + 255) // 256 * 256
    unixnu_bytes = (last - new_first + 1) * 4096
    if unixnu_bytes < minimum:
        raise RuntimeError(f'UnixNU allocation ({unixnu_bytes} bytes) is below the profile lower bound '
                           f'({minimum} bytes)')
    return {'f2fs_old_blocks': old_blocks, 'f2fs_request_blocks': request, 'f2fs_new_blocks': actual,
            'userdata_first': first, 'userdata_old_last': old_userdata_last,
            'userdata_new_last': new_first - 1, 'unixnu_first': new_first, 'unixnu_last': last,
            'unixnu_bytes': unixnu_bytes}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--cache', required=True, type=Path)
    parser.add_argument('--serial', required=True)
    parser.add_argument('--size-gib', type=int, required=True)
    args = parser.parse_args(argv)
    if not args.serial.strip():
        parser.error('--serial must not be blank')
    if args.size_gib <= 0:
        parser.error('--size-gib must be positive')
    minimum = profile_minimum()
    if args.size_gib * 1024**3 < minimum:
        parser.error(f'--size-gib is below the profile lower bound ({minimum} bytes); '
                     'actual KernelSeed size may require additional space')
    return args


def main():
    args = parse_args()
    minimum = profile_minimum()
    cache = args.cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    linker=Path(__file__).resolve().parents[1]/'firmware/bin/ld.lld'
    subprocess.run(['clang','--target=aarch64-linux-gnu','-O2','-ffreestanding','-fno-stack-protector',
                    '-nostdlib','-static','-fuse-ld='+str(linker),str(Path(__file__).with_name('f2fs_resize.c')),
                    '-o',str(cache/'f2fs_resize')],check=True)
    def read(command):
        return subprocess.check_output(['adb','-s',args.serial,'exec-out','su -c '+shlex.quote(command)])
    primary=read('dd if=/dev/block/sda bs=4096 count=4 2>/dev/null')
    header=primary[4096:8192];entry_lba,count,entry_size=struct.unpack_from('<QII',header,72)
    if count!=64 or entry_size!=128 or entry_lba!=2:
        raise RuntimeError('Unexpected marble GPT geometry')
    entries=bytearray(primary[8192:16384]);names=[entries[i*128+56:(i+1)*128].decode('utf-16le').rstrip('\0') for i in range(count)]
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
    check_device_fit(first, last, minimum)
    backup_lba=struct.unpack_from('<Q',header,32)[0]-2
    backup=read(f'dd if=/dev/block/sda bs=4096 skip={backup_lba} count=3 2>/dev/null')
    superblock=read('dd if=/dev/block/mapper/userdata bs=4096 count=1 2>/dev/null')
    if struct.unpack_from('<I',superblock,1024)[0]!=0xf2f52010:
        raise RuntimeError('Android userdata requires F2FS')
    old_blocks=struct.unpack_from('<Q',superblock,1060)[0]
    log_seg,segs_per_sec=struct.unpack_from('<II',superblock,1044)
    section=(1<<log_seg)*segs_per_sec
    plan = plan_allocation(first, last, userdata_old_last, args.size_gib, old_blocks, section, minimum)
    new_first = plan['unixnu_first']
    for name,data in [('sda_gpt_primary.bin',primary),('sda_gpt_backup.bin',backup),('f2fs_superblock.bin',superblock)]:
        path=cache/name
        if path.exists() and path.read_bytes()!=data:
            raise RuntimeError('Existing backup differs: '+str(path))
        path.write_bytes(data)
    for name in ('boot_a','boot_b'):
        path=cache/(name+'.img')
        if path.exists():continue
        with path.open('wb') as stream:
            subprocess.run(['adb','-s',args.serial,'exec-out','su -c '+shlex.quote(f'dd if=/dev/block/by-name/{name} bs=1048576 2>/dev/null')],check=True,stdout=stream)
    free=unixnu_index if unixnu_index is not None else next(i for i in range(count) if entries[i*128:i*128+16]==bytes(16))
    struct.pack_into('<Q',entries,index*128+40,new_first-1)
    entry=bytearray(entries[free*128:(free+1)*128])
    if unixnu_index is None:
        entry[:16]=uuid.UUID('0fc63daf-8483-4772-8e79-3d69d8477de4').bytes_le;entry[16:32]=uuid.uuid4().bytes_le
    struct.pack_into('<QQ',entry,32,new_first,last);entry[56:68]='unixnu'.encode('utf-16le');entries[free*128:(free+1)*128]=entry
    primary=bytearray(primary);backup=bytearray(backup)
    for data,at in [(primary,4096),(backup,8192)]:
        struct.pack_into('<I',data,at+88,zlib.crc32(entries));struct.pack_into('<I',data,at+16,0)
        size=struct.unpack_from('<I',data,at+12)[0];struct.pack_into('<I',data,at+16,zlib.crc32(data[at:at+size]))
    primary[8192:16384]=entries;backup[:8192]=entries
    (cache/'sda_gpt_primary_new.bin').write_bytes(primary);(cache/'sda_gpt_backup_new.bin').write_bytes(backup)
    plan['gpt_backup_lba'] = backup_lba
    (cache/'storage_plan.json').write_text(json.dumps(plan,indent=2)+'\n')
    print(plan)

if __name__=='__main__':main()
