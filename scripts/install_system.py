"""Install the two iOS 27 SHNGROOT windows and combined OS+Data container from OrangeFox.

An update preserves the existing APFS Data container. --new-data IMAGE, with the record that
make_data_apfs.py --json wrote, fills an empty unixnu partition: Data first, the manifest last,
so the firmware never boots an unfinished installation.
"""
import argparse
import hashlib
from pathlib import Path
import struct
import subprocess
import tempfile
from marble_workspace import read_json
from target import BUILD, OUTPUT, SYSTEM, digest, save, storage

BLOCK = '/dev/block/by-name/unixnu'
MIB = 1 << 20
CHUNK = 512 * MIB


class Recovery:
    def __init__(self, serial):
        self.serial = serial
        self.adb = ['adb', '-s', serial]
        if (self.shell('getprop ro.product.device') != 'marble'
                or self.shell('getprop ro.product.name') != 'fox_marble'
                or self.shell('id -u') != '0'):
            raise ValueError('Select the marble OrangeFox recovery')
        device = self.shell('readlink -f ' + BLOCK)
        if not device.startswith('/dev/block/') or device in self.shell('cat /proc/mounts'):
            raise ValueError('Expected an unmounted unixnu partition')

    def shell(self, cmd):
        return subprocess.check_output([*self.adb, 'shell', cmd], text=True).strip()

    def page(self, at):
        if at < 0 or at % 4096:
            raise ValueError('Invalid page offset')
        result = subprocess.check_output([*self.adb, 'exec-out',
            f'dd if={BLOCK} bs=4096 skip={at//4096} count=1 status=none'])
        if len(result) != 4096:
            raise ValueError('Short block read')
        return result

    def checksum(self, at, length):
        return self.shell(f'dd if={BLOCK} bs=4194304 skip={at} count={length} '
                          'iflag=skip_bytes,count_bytes status=none | sha256sum').split()[0]

    def write(self, at, raw, boundary):
        if at < 0 or at % 4096 or not raw or len(raw) % 4096 or at + len(raw) + 4*MIB > boundary:
            raise ValueError('Write outside the system area')
        self.put(at, raw)

    def put(self, at, raw):
        with tempfile.NamedTemporaryFile() as local:
            local.write(raw)
            local.flush()
            remote = '/tmp/marble-' + Path(local.name).name
            try:
                subprocess.run([*self.adb, 'push', '-Z', local.name, remote],
                               check=True, stdout=subprocess.DEVNULL)
                if int(self.shell(f'stat -c %s {remote}')) != len(raw):
                    raise ValueError('Short staging transfer')
                self.shell(f'dd if={remote} of={BLOCK} bs=1048576 seek={at} oflag=seek_bytes '
                           f'count={len(raw)} iflag=count_bytes conv=notrunc,fsync status=none')
            finally:
                self.shell(f'rm -f {remote}')


def manifest(raw):
    if (len(raw) != 4096 or struct.unpack_from('<8sII', raw) != (b'SHNGROOT', 1, 2)
            or hashlib.sha256(raw[:4064]).digest() != raw[4064:]):
        raise ValueError('Invalid system manifest (expected SHNGROOT v1, 2 windows)')
    return raw


def stored_chunks(image, chunk=CHUNK):
    # Skip the pinned hole without allocating another copy of either disk.
    gap = image.get('zero_extent')
    with Path(image['source']).open('rb') as stream:
        pos = 0
        while pos < image['raw_bytes']:
            count = min(chunk, image['raw_bytes'] - pos)
            if gap and pos < gap['offset']:
                count = min(count, gap['offset'] - pos)
            if gap and pos == gap['offset']:
                stream.seek(gap['length'], 1)
            raw = stream.read(count)
            if len(raw) != count:
                raise ValueError('Short system image read')
            yield pos, raw
            pos += count


def check_data_extents(image, page, size, extents):
    from data_template import apfs
    from mkapfs import BS, EPHEMERAL, PHYSICAL, T_CIB, T_SPACEMAN

    def require(ok):
        if not ok:
            raise ValueError('Invalid new Data extents or allocation map')

    require(isinstance(extents, list) and extents)
    end = 0
    for pair in extents:
        require(isinstance(pair, list) and len(pair) == 2 and all(type(x) is int for x in pair))
        at, length = pair
        require(at >= end and not at % BS and length > 0 and not length % BS and at + length <= size)
        end = at + length
    require(extents[0][0] == 0)

    # mkapfs places the spaceman after the reaper. Host holes can contain allocated zero blocks.
    blocks = size // BS
    def metadata(addr, oid, kind):
        require(0 < addr < blocks)
        raw = image.block(addr)
        if raw is None:
            raise ValueError('Missing Data allocation metadata')
        require(len(raw) == BS and apfs.obj_checksum_ok(raw)
                and struct.unpack_from('<Q8xI', raw, 8) == (oid, kind))
        return raw

    base, = struct.unpack_from('<Q', page, 120)
    oid, = struct.unpack_from('<Q', page, 152)
    sm = metadata(base + 1, oid, EPHEMERAL | T_SPACEMAN)
    total, chunks, cibs, cabs, free, table = struct.unpack_from('<QQIIQI', sm, 48)
    width = BS * 8
    per_cib = (BS - 40) // 32
    require(total == blocks and chunks == (blocks + width - 1) // width
            and cibs == (chunks + per_cib - 1) // per_cib and not cabs and table + 8 * cibs <= BS)
    index = 0
    for i in range(cibs):
        addr, = struct.unpack_from('<Q', sm, table + 8 * i)
        cib = metadata(addr, addr, PHYSICAL | T_CIB)
        count = min(per_cib, chunks - i * per_cib)
        require(struct.unpack_from('<II', cib, 32) == (i, count))
        for j in range(count):
            start, n, available, bitmap = struct.unpack_from('<QIIQ', cib, 48 + 32 * j)
            require(start == (i * per_cib + j) * width and n == min(width, blocks - start))
            stop = start + n
            expected = 0
            while index < len(extents):
                at, length = extents[index]
                lo, hi = at // BS, (at + length) // BS
                if lo >= stop:
                    break
                left = max(lo, start)
                expected |= ((1 << (min(hi, stop) - left)) - 1) << (left - start)
                if hi > stop:
                    break
                index += 1
            require(available == n - expected.bit_count() and bitmap < blocks)
            raw = image.block(bitmap) if bitmap else bytes(BS)
            require(raw == expected.to_bytes(BS, 'little'))
            free -= available
    require(free == 0 and index == len(extents))


def data_image(path, record, profile):
    """Verify a make_combined_apfs.py image (sealed OS vol0 + Data vol1); return block 0 and flash extents."""
    import make_combined_apfs
    size = profile.get('combined_logical_bytes', profile['data_logical_bytes'])
    record = read_json(record)
    os_root_hash = SYSTEM['images']['OS']['sealed']['root_hash']
    if (record.get('logical_bytes') != size
            or record.get('volume0', {}).get('root_hash') != os_root_hash
            or record.get('volume1', {}).get('uuid') != profile['data_volume_uuid']
            or record.get('volume1', {}).get('role') != 0x40):
        raise ValueError('Combined OS+Data record differs from storage/system profile')
    vres = make_combined_apfs.verify_combined_container(
        str(path),
        expected_vol0_root_hash=os_root_hash,
        expected_data_uuid=profile['data_volume_uuid'],
    )
    if not vres['ok']:
        raise ValueError('Combined OS+Data verification failed: ' + '; '.join(vres['errors']))
    with Path(path).open('rb') as stream:
        page = stream.read(4096)
    return page, record['flash_extents']


def write_data(dev, path, extents, boundary):
    with Path(path).open('rb') as stream:
        for at, length in extents:
            stream.seek(at)
            packed = hashlib.sha256()
            for pos in range(0, length, CHUNK):
                raw = stream.read(min(CHUNK, length - pos))
                packed.update(raw)
                dev.put(boundary + at + pos, raw)
            if dev.checksum(boundary + at, length) != packed.hexdigest():
                raise ValueError('Data readback mismatch')
    print('Verified on device: Data', flush=True)


def install(dev, folder, write, new_data=None, replace_layout=False):
    candidate = read_json(OUTPUT/'image.json')
    images = read_json(folder/'storage_images.json')
    build = candidate['system_build']
    profile = storage()
    size = profile.get('combined_logical_bytes', profile['data_logical_bytes'])
    capacity = int(dev.shell('blockdev --getsize64 ' + BLOCK))
    boundary = capacity - profile['userdata_tail_reserve_bytes'] - size
    data, extents = data_image(new_data[0], new_data[1], profile) if new_data else (dev.page(boundary), None)
    if (data[32:36] != b'NXSB' or struct.unpack_from('<IQ', data, 36) != (4096, size//4096)
            or candidate['data_logical_bytes'] != size or candidate['data_uuid'] != profile['data_volume_uuid']
            or build != SYSTEM['build'] or digest(Path(candidate['image'])) != candidate['image_sha256']):
        raise ValueError('Check Data geometry, identity and candidate')
    old = dev.page(0)
    if new_data and old[:8] == b'SHNGROOT' and not replace_layout:
        raise ValueError('iOS is already installed; --new-data would erase its Data (pass --replace-layout to migrate)')
    if not new_data:
        manifest(old)
    header = bytearray(manifest((folder/'root_manifest.bin').read_bytes()))
    pos = length = 0
    if not new_data:
        if old[152:163] != b'KernelSeed\0':
            raise ValueError('Missing installed kernel window')
        pos, length = struct.unpack_from('<QQ', old, 184)
        if pos < MIB or length < MIB or pos + length > boundary:
            raise ValueError('Invalid installed kernel range')
    # The on-disk seed predates the expansion. Live geometry is in NXSB.
    progress = folder/'install-progress.json'
    key = dict(device=dev.serial, source=hashlib.sha256(old).hexdigest(),
               target=hashlib.sha256(header).hexdigest(), boundary=boundary,
               container=hashlib.sha256(data).hexdigest())
    prior = read_json(progress) if progress.exists() else {}
    done = prior.get('chunks', {}) if prior.get('key') == key else {}
    if not done and not new_data:
        mail = dev.page(pos + length - MIB)
        if (mail[:8] != b'ROOTLOG1' or mail[64:100].decode().upper() != candidate['data_uuid']
                or struct.unpack_from('<Q', mail, 56)[0] not in (64 << 30, size)):
            raise ValueError('Installed Data identity differs')
    expected = {name: image.get('sealed', image) for name, image in SYSTEM['images'].items()}
    def packed_hash(image):
        gap = image.get('zero_extent')
        return gap['packed_sha256'] if gap else image['sha256']
    hashes = [packed_hash(expected['Cryptex1,SystemOS']), candidate['ram_seed_sha256']]
    end = MIB
    for i, (image, name, h) in enumerate(zip(images, ['SystemOS','KernelSeed'], hashes, strict=True)):
        at = 24 + i*128
        start, length = struct.unpack_from('<QQ', header, at+32)
        src = Path(image['source'])
        original = expected['Cryptex1,SystemOS'] if i == 0 else None
        gap = original.get('zero_extent') if original else None
        record = struct.pack('<8sQQ', b'MRBLZ001', gap['offset'], gap['length']) if gap else bytes(24)
        if (header[at+88:at+112] != record or image.get('zero_extent') != gap
                or image['sha256'] != h or src.stat().st_size != length + (gap['length'] if gap else 0)
                or digest(src) != (original['sha256'] if original else h)):
            raise ValueError('Invalid source or zero extent for ' + name)
        if (header[at:at+32].split(b'\0')[0].decode() != name or image['name'] != name
                or start != image['offset'] or length != image['raw_bytes'] or start < end
                or start % 4096 or length % 4096 or start + length + 4*MIB > boundary
                or header[at+56:at+88].hex() != h):
            raise ValueError('Invalid system image ' + name)
        if gap:
            packed = hashlib.sha256()
            restored = hashlib.sha256()
            for offset, raw in stored_chunks(image, 4*MIB):
                if offset == gap['offset']:
                    restored.update(bytes(gap['length']))
                packed.update(raw)
                restored.update(raw)
            if packed.hexdigest() != h or original is None or restored.hexdigest() != original['sha256']:
                raise ValueError('Lossless system reconstruction failed for ' + name)
        end = start + length
    with Path(images[-1]['source']).open('rb') as stream:
        stream.seek(-MIB, 2)
        mail = stream.read(4096)
    if (mail[:8] != b'ROOTLOG1' or mail[64:100].decode() != candidate['data_uuid']
            or struct.unpack_from('<Q', mail, 56)[0] != size):
        raise ValueError('Invalid target mailbox')
    print('Verified partition, Data, image hashes. Free gap:', boundary-end, flush=True)
    if not write:
        return
    if new_data:
        write_data(dev, new_data[0], extents, boundary)
    else:
        header[1024:1048] = old[1024:1048]
        header[4064:] = hashlib.sha256(header[:4064]).digest()
    for image, h in zip(images, hashes, strict=True):
        start = image['offset']
        for offset, raw in stored_chunks(image):
            pos = start + offset
            checksum = hashlib.sha256(raw).hexdigest()
            if done.get(str(pos)) != checksum:
                dev.write(pos, raw, boundary)
            done[str(pos)] = checksum
            save(progress, dict(key=key, chunks=done))
            print(image['name'], offset + len(raw), '/', image['raw_bytes'], flush=True)
        if dev.checksum(start, image['raw_bytes']) != h:
            # Never trust the resume ledger for a failed window.
            done = {k: v for k, v in done.items() if not start <= int(k) < start + image['raw_bytes']}
            save(progress, dict(key=key, chunks=done))
            raise ValueError('Window readback mismatch: ' + image['name'])
        print('Verified on device:', image['name'], flush=True)
    if dev.page(boundary) != data or dev.page(0) != old:
        raise ValueError('Data or manifest changed during installation')
    dev.write(0, header, boundary)
    if dev.page(0) != header or dev.page(boundary) != data:
        raise ValueError('Final readback mismatch')
    save(BUILD/'installation.json', dict(target=build, data_offset=boundary,
         data_logical_bytes=size, data_superblock_sha256=hashlib.sha256(data).hexdigest(),
         system_sha256=hashes, manifest_sha256=hashlib.sha256(header).hexdigest()))
    progress.unlink(missing_ok=True)
    print('System windows installed, Data boundary and manifest checked', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serial', required=True)
    parser.add_argument('--write', action='store_true')
    parser.add_argument('--new-data', type=Path, nargs=2, metavar=('IMAGE', 'RECORD'),
                        help='first installation: write this Data volume to an empty unixnu partition')
    parser.add_argument('--replace-layout', action='store_true',
                        help='explicitly allow --new-data to replace an existing SHNGROOT layout')
    args = parser.parse_args()
    install(Recovery(args.serial), BUILD/'package', args.write, args.new_data, args.replace_layout)
