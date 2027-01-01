"""Install the three iOS 27 windows from OrangeFox, preserving the existing APFS container."""
import argparse
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import tempfile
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

    def write(self, at, raw, boundary):
        if at < 0 or at % 4096 or not raw or len(raw) % 4096 or at + len(raw) + 4*MIB > boundary:
            raise ValueError('Write outside the system area')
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
    if (len(raw) != 4096 or struct.unpack_from('<8sII', raw) != (b'SHNGROOT', 1, 3)
            or hashlib.sha256(raw[:4064]).digest() != raw[4064:]):
        raise ValueError('Invalid system manifest')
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


def install(dev, folder, write):
    candidate = json.loads((OUTPUT/'image.json').read_text())
    images = json.loads((folder/'storage_images.json').read_text())
    build = candidate['system_build']
    profile = storage()
    size = profile['data_logical_bytes']
    capacity = int(dev.shell('blockdev --getsize64 ' + BLOCK))
    boundary = capacity - profile['userdata_tail_reserve_bytes'] - size
    data = dev.page(boundary)
    if (data[32:36] != b'NXSB' or struct.unpack_from('<IQ', data, 36) != (4096, size//4096)
            or candidate['data_logical_bytes'] != size or candidate['data_uuid'] != profile['data_volume_uuid']
            or build != SYSTEM['build'] or digest(Path(candidate['image'])) != candidate['image_sha256']):
        raise ValueError('Check Data geometry, identity and candidate')
    old = manifest(dev.page(0))
    header = bytearray(manifest((folder/'root_manifest.bin').read_bytes()))
    if old[280:291] != b'KernelSeed\0':
        raise ValueError('Missing installed kernel window')
    pos, length = struct.unpack_from('<QQ', old, 312)
    if pos < MIB or length < MIB or pos + length > boundary:
        raise ValueError('Invalid installed kernel range')
    # The on-disk seed predates the expansion. Live geometry is in NXSB.
    progress = folder/'install-progress.json'
    key = dict(device=dev.serial, source=hashlib.sha256(old).hexdigest(),
               target=hashlib.sha256(header).hexdigest(), boundary=boundary,
               container=hashlib.sha256(data).hexdigest())
    prior = json.loads(progress.read_text()) if progress.exists() else {}
    done = prior.get('chunks', {}) if prior.get('key') == key else {}
    if not done:
        mail = dev.page(pos + length - MIB)
        if (mail[:8] != b'ROOTLOG1' or mail[64:100].decode().upper() != candidate['data_uuid']
                or struct.unpack_from('<Q', mail, 56)[0] not in (64 << 30, size)):
            raise ValueError('Installed Data identity differs')
    expected = {name: image.get('sealed', image) for name, image in SYSTEM['images'].items()}
    def packed_hash(image):
        gap = image.get('zero_extent')
        return gap['packed_sha256'] if gap else image['sha256']
    hashes = [packed_hash(expected[k]) for k in ('OS', 'Cryptex1,SystemOS')] + [candidate['ram_seed_sha256']]
    end = MIB
    for i, (image, name, h) in enumerate(zip(images, ['OS','SystemOS','KernelSeed'], hashes, strict=True)):
        at = 24 + i*128
        start, length = struct.unpack_from('<QQ', header, at+32)
        src = Path(image['source'])
        original = expected[('OS', 'Cryptex1,SystemOS')[i]] if i < 2 else None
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
    header[1024:1048] = old[1024:1048]
    header[4064:] = hashlib.sha256(header[:4064]).digest()
    for image, h in zip(images, hashes):
        start = image['offset']
        for offset, raw in stored_chunks(image):
            pos = start + offset
            checksum = hashlib.sha256(raw).hexdigest()
            if done.get(str(pos)) != checksum:
                dev.write(pos, raw, boundary)
            done[str(pos)] = checksum
            save(progress, dict(key=key, chunks=done))
            print(image['name'], offset + len(raw), '/', image['raw_bytes'], flush=True)
        actual = dev.shell(f'dd if={BLOCK} bs=4194304 skip={start} count={image["raw_bytes"]} '
                           'iflag=skip_bytes,count_bytes status=none | sha256sum').split()[0]
        if actual != h:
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
    args = parser.parse_args()
    install(Recovery(args.serial), BUILD/'package', args.write)
