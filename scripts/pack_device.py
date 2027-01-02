"""Assemble the marble RootStage boot partition image."""
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tomllib
import uuid
import zlib
from copy import deepcopy
from pathlib import Path
from typing import Any

from adt import read_adt, write_adt
from build_pac_uefi import pack_boot_image
from marble_display_geometry import display_geometry, display_layout
from target import (
    BUILD,
    DEVICE,
    IMAGE,
    INPUTS,
    KERNEL,
    STORAGE,
    SYSTEM,
    digest,
    save,
    storage,
)


def original_apple_adt(root, profile):
    sys.path.insert(0, str(DEVICE / 'shared/source/scripts'))
    from unixnu.ipsw import im4p_payload
    name = next(name for name in profile['ipsw']['sha256'] if name.startswith('DeviceTree.'))
    path = root / 'ipsw' / name
    if digest(path) != profile['ipsw']['sha256'][name]:
        raise ValueError('Target Apple device tree differs from its pinned digest')
    data = im4p_payload(path.read_bytes())
    if data.startswith((b'bvx2', b'bvxn', b'bvx-')):
        packed, decoded = root / 'apple.adt.lzfse', root / 'apple.adt'
        packed.write_bytes(data)
        if sys.platform == 'linux':
            prefix = Path(os.environ.get('UNIXNU_TOOLCHAIN', '/opt/unixnu-linux'))
            decoder = [prefix / 'bin/lzfse', '-decode']
        else:
            decoder = ['/usr/bin/compression_tool', '-decode', '-a', 'lzfse']
        subprocess.run([*decoder, '-i', packed, '-o', decoded], check=True)
        data = decoded.read_bytes()
    tree, end = read_adt(data)
    if end != len(data) or tree[0]['model'].rstrip(b'\0').decode() != profile['ipsw']['product']:
        raise ValueError('Apple device tree identity differs from the selected product')
    return tree


def kernel_window(kernel, dsp, metadata, arguments, destination, slpi):
    """Use the board's versioned KernelSeed DSP and diagnostic-mailbox contract."""
    data = bytearray(kernel.read_bytes())
    data += bytes(-len(data) % 4096)
    offset = len(data)
    firmware = zlib.compress(dsp.read_bytes(), 9)
    data += firmware
    data += bytes(-len(data) % 4096)
    slpi_bytes = slpi.read_bytes()
    if len(slpi_bytes) > 0x1900000:
        raise ValueError('SLPI image exceeds carveout capacity')
    slpi_offset = len(data)
    slpi_packed = zlib.compress(slpi_bytes, 9)
    data += slpi_packed
    data += bytes(-len(data) % 4096)
    slpi_entry = (slpi_offset, len(slpi_packed), len(slpi_bytes))
    mailbox = bytearray(1 << 20)
    struct.pack_into('<8sII', mailbox, 0, b'ROOTLOG1', 1, 0)
    struct.pack_into('<Q', mailbox, 56, metadata['logical_bytes'])
    mailbox[64:101] = metadata['volume_uuid'].upper().encode() + b'\0'
    struct.pack_into('<QQQ', mailbox, 104, offset, len(firmware), dsp.stat().st_size)
    struct.pack_into('<8sQQQ', mailbox, 1152, b'SLPI2MBN', *slpi_entry)
    encoded = arguments.encode()
    if len(encoded) >= 1000:
        raise ValueError('Boot arguments exceed the loader command-line capacity')
    mailbox[128:128 + len(encoded)] = encoded
    data += mailbox
    destination.write_bytes(data)
    return destination


def sealed_volume_summary(path) -> dict[str, Any]:
    """Read a sealed volume's header, integrity meta, root block and snapshot names.

    Only a handful of 4 KiB reads, unlike apfs_verify.verify_image: enough to bind a
    locally sealed image to its metadata and refuse a mismatched pair.
    """
    sys.path.insert(0, str(DEVICE / 'shared/source/scripts'))
    from unixnu.apfs_verify import (BS, HASH_TYPES, OBJ_TYPE_INTEGRITY_META, Image, load_omap,
                                    obj_checksum_ok, obj_hdr, parse_node, parse_volume_sb)
    img = Image(path)
    errors = []
    result = dict(path=str(path), size=img.size, errors=errors, ok=False, sealed=False,
                  volume_uuid=None, root_hash=None, root_hash_ok=False,
                  num_snapshots=0, snapshot_names=[])
    try:
        b0 = img.block(0)
        if b0 is None or b0[0x20:0x24] != b'NXSB':
            errors.append('block 0: not an NXSB superblock')
            return result
        if struct.unpack_from('<I', b0, 0x24)[0] != BS:
            errors.append('nx block_size is not 4096')
            return result
        if not obj_checksum_ok(b0):
            errors.append('nx superblock Fletcher-64 mismatch')
        cmap, _ = load_omap(img, struct.unpack_from('<Q', b0, 0xa0)[0], errors, 'container-omap')
        fs_oids = [oid for oid in struct.unpack_from('<64Q', b0, 0xb8) if oid]
        if len(fs_oids) != 1:
            errors.append(f'expected one volume, found {len(fs_oids)}')
            return result
        entry = cmap.get(fs_oids[0])
        if entry is None:
            errors.append(f'volume oid {fs_oids[0]:#x} not in container omap')
            return result
        sb = img.block(entry[3])
        if sb is None or sb[0x20:0x24] != b'APSB':
            errors.append(f'volume oid {fs_oids[0]:#x} at {entry[3]:#x}: not APSB')
            return result
        if not obj_checksum_ok(sb):
            errors.append('volume superblock Fletcher-64 mismatch')
        fields = parse_volume_sb(sb)
        result['volume_uuid'] = str(uuid.UUID(bytes=sb[0xf0:0x100])).upper()
        result['incompat'] = fields['incompat']
        result['sealed'] = bool(fields['incompat'] & 0x20)
        result['num_snapshots'] = fields['num_snapshots']
        if not result['sealed']:
            errors.append('volume is not sealed')
            return result
        vmap, _ = load_omap(img, fields['omap_oid'], errors, 'volume-omap')
        im_oid = fields['integrity_meta_oid']
        ime = vmap.get(im_oid) if im_oid else None
        if ime is None:
            errors.append(f'integrity_meta oid {im_oid:#x} not in volume omap')
            return result
        im = img.block(ime[3])
        if im is None:
            errors.append(f'integrity_meta block {ime[3]:#x} unreadable')
            return result
        header = obj_hdr(im)
        if header['oid'] != im_oid or header['type'] != OBJ_TYPE_INTEGRITY_META:
            errors.append('integrity_meta object header differs')
        if not obj_checksum_ok(im):
            errors.append('integrity_meta Fletcher-64 mismatch')
        ver, flags, htype, hoff = struct.unpack_from('<IIII', im, 0x20)
        if ver not in (1, 2) or flags & 1 or htype not in HASH_TYPES:
            errors.append('integrity_meta version, flags or hash type invalid')
            return result
        hname, hsize = HASH_TYPES[htype]
        if hoff + hsize > BS:
            errors.append('integrity_meta root hash offset out of block')
            return result
        roothash = im[hoff:hoff + hsize]
        result['root_hash'] = roothash.hex()
        re_ = vmap.get(fields['root_tree_oid'])
        if re_ is None:
            errors.append(f'root_tree oid {fields["root_tree_oid"]:#x} not in volume omap')
            return result
        root = img.block(re_[3])
        if root is None:
            errors.append(f'root node block {re_[3]:#x} unreadable')
            return result
        result['root_hash_ok'] = hashlib.new(hname, root).digest() == roothash
        if not result['root_hash_ok']:
            errors.append('root node hash differs from the integrity meta root hash')
        sm_oid = fields['snap_meta_tree_oid']
        if sm_oid:
            names, seen = [], set()

            def walk(paddr):
                if paddr in seen or len(seen) >= 64:
                    return
                seen.add(paddr)
                nb = img.block(paddr)
                if nb is None:
                    errors.append(f'snap_meta node {paddr:#x} unreadable')
                    return
                parsed = parse_node(nb, None)
                if parsed['is_leaf']:
                    for key, _ in parsed['entries']:
                        if struct.unpack_from('<Q', key, 0)[0] >> 60 == 11:
                            names.append(key[10:].split(b'\0')[0].decode('utf-8', 'replace'))
                else:
                    for _, value in parsed['entries']:
                        walk(struct.unpack_from('<Q', value, 0)[0])

            walk(vmap[sm_oid][3] if sm_oid in vmap else sm_oid)
            result['snapshot_names'] = names
        result['ok'] = not errors
        return result
    finally:
        img.close()


def packed_digest(path, extent, block=4096):
    """SHA-256 of an image with one zero extent omitted."""
    size = path.stat().st_size
    if extent and (extent['offset'] <= 0 or extent['length'] <= 0
                   or (extent['offset'] | extent['length']) % block
                   or extent['offset'] + extent['length'] > size):
        raise ValueError(f'Invalid zero extent for {path}')
    digest_stream = hashlib.sha256()
    with path.open('rb') as stream:
        pos = 0
        while pos < size:
            if extent and pos == extent['offset']:
                stream.seek(extent['length'], 1)
                pos += extent['length']
                continue
            limit = min(size, extent['offset']) if extent and pos < extent['offset'] else size
            data = stream.read(min(4 << 20, limit - pos))
            if not data:
                raise ValueError(f'Short image read: {path}')
            digest_stream.update(data)
            pos += len(data)
    return digest_stream.hexdigest()


def measure_sealed_image(path, block=4096):
    """Measure the sealed file: full digest, largest usable zero extent and packed digest."""
    digest_stream = hashlib.sha256()
    runs, current = [], None
    with path.open('rb') as stream:
        pos = 0
        while chunk := stream.read(4 << 20):
            if len(chunk) % block:
                raise ValueError(f'Short image read: {path}')
            digest_stream.update(chunk)
            for at in range(0, len(chunk), block):
                if any(chunk[at:at + block]):
                    if current:
                        runs.append(tuple(current))
                        current = None
                elif current:
                    current[1] += block
                else:
                    current = [pos + at, block]
            pos += len(chunk)
    if current:
        runs.append(tuple(current))
    candidates = [run for run in runs if run[0] > 0 and run[1] % block == 0]
    gap = max(candidates, key=lambda run: (run[1], -run[0])) if candidates else None
    extent = {'offset': gap[0], 'length': gap[1]} if gap else None
    return {'bytes': path.stat().st_size, 'sha256': digest_stream.hexdigest(),
            'zero_extent': extent,
            'packed_sha256': packed_digest(path, extent, block) if extent else digest_stream.hexdigest()}


def sealed_system_image(root, name, item) -> dict[str, Any] | None:
    """Validate a locally sealed system image against its Apple source and metadata."""
    sealed = item.get('sealed')
    if not sealed:
        return None
    source = root / item['path']
    if source.stat().st_size != item['bytes'] or digest(source) != item['sha256']:
        raise ValueError('System disk differs from its source record: ' + name)
    if sealed.get('source_sha256') != item['sha256']:
        raise ValueError('Sealed image source record differs from the unsealed input')
    path = root / sealed['path']
    if path.stat().st_size != sealed['bytes'] or sealed['bytes'] != item['bytes']:
        raise ValueError('Sealed system disk differs in size: ' + name)
    measured = measure_sealed_image(path)
    if measured['sha256'] != sealed['sha256']:
        raise ValueError('Sealed system disk differs from its pinned digest: ' + name)
    gap = sealed.get('zero_extent')
    expected = {'offset': gap['offset'], 'length': gap['length']} if gap else None
    if measured['zero_extent'] != expected:
        raise ValueError('Sealed zero extent differs from its measured record: ' + name)
    if measured['packed_sha256'] != (gap or {}).get('packed_sha256'):
        raise ValueError('Sealed packed digest differs from its measured record: ' + name)
    metadata_path = root / sealed['metadata']
    metadata = read_report(metadata_path, volume_uuid=str, snapshot_name=str, root_hash_blob_hex=str)
    sys.path.insert(0, str(DEVICE / 'shared/source/scripts'))
    from unixnu.devicetree import Error, sealed_volume_properties
    try:
        blob = dict(sealed_volume_properties(metadata_path, item['volume_uuid']))['system-volume-auth-blob']
    except Error as exc:
        raise ValueError(f'Invalid sealed volume metadata: {exc}') from exc
    if metadata['volume_uuid'].upper() != item['volume_uuid'].upper():
        raise ValueError('Sealed volume metadata names another volume')
    if metadata['snapshot_name'] != sealed['snapshot_name']:
        raise ValueError('Sealed volume metadata snapshot differs from its record')
    if blob[0x10:0x30].hex() != sealed['root_hash']:
        raise ValueError('Sealed volume metadata root hash differs from its record')
    info = sealed_volume_summary(path)
    if not info['ok'] or not info['sealed']:
        raise ValueError('Sealed system disk failed the root-hash check: ' + '; '.join(info['errors']))
    if info['volume_uuid'] != item['volume_uuid'].upper():
        raise ValueError('Sealed system disk volume differs from its source record')
    if info['root_hash'] != sealed['root_hash'] or not info['root_hash_ok']:
        raise ValueError('Sealed system disk root hash differs from its metadata')
    if sealed['snapshot_name'] not in info['snapshot_names']:
        raise ValueError('Sealed volume metadata snapshot is absent from the sealed volume')
    source_info = sealed_volume_summary(source)
    if source_info['volume_uuid'] != item['volume_uuid'].upper() or source_info['sealed']:
        raise ValueError('Unsealed input is not the matching unsealed volume')
    return {'name': name, 'source': str(path), 'format': 'zero-extent' if gap else 'raw',
            'raw_bytes': measured['bytes'] - (gap['length'] if gap else 0),
            'zero_extent': gap, 'sha256': measured['packed_sha256'],
            'metadata': str(metadata_path), 'root_hash': sealed['root_hash'],
            'snapshot_name': sealed['snapshot_name']}


def storage_manifest(images, destination):
    if not 1 <= len(images) <= 4:
        raise ValueError('Root manifest requires one to four system/kernel windows')
    header = bytearray(4096)
    struct.pack_into('<8sII', header, 0, b'SHNGROOT', 1, len(images))
    cursor = 1 << 20
    for index, image in enumerate(images):
        name = image['name'].encode()
        if not name or len(name) > 31 or image['raw_bytes'] % 4096:
            raise ValueError('Root window requires a short name and 4K-aligned disk length')
        image['offset'] = cursor
        at = 24 + index * 128
        header[at:at + len(name)] = name
        struct.pack_into('<QQII', header, at + 32, cursor, image['raw_bytes'], 512, 1)
        header[at + 56:at + 88] = bytes.fromhex(image['sha256'])
        if gap := image.get('zero_extent'):
            struct.pack_into('<8sQQ', header, at + 88, b'MRBLZ001', gap['offset'], gap['length'])
        cursor = (cursor + image['raw_bytes'] + (1 << 20) - 1) & -(1 << 20)
    struct.pack_into('<Q', header, 16, cursor)
    header[4064:] = hashlib.sha256(header[:4064]).digest()
    (destination / 'root_manifest.bin').write_bytes(header)
    save(destination / 'storage_images.json', images)
    return cursor


def static_first(caches):
    """The kernel loads module 0 as the static trust cache; the Image4 type names each file's role."""
    static = [path for path in caches if path.read_bytes()[:32].find(b'\x16\x04IM4P\x16\x04trst') > 0]
    if len(static) != 1:
        raise ValueError('Expected exactly one static trust cache')
    return static + [path for path in caches if path != static[0]]


def verify_efi_volume(volume, efi):
    listing = subprocess.run(['mdir', '-i', str(volume), '-a', '-b', '-s', '::/EFI'],
                             check=True, stdout=subprocess.PIPE, text=True)
    files = {line.removeprefix('::/').casefold() for line in listing.stdout.splitlines()
             if not line.endswith('/')}
    staged = (p.relative_to(efi.parent).as_posix() for p in efi.rglob('*') if p.is_file())
    missing = sorted(name for name in staged if name.casefold() not in files)
    if missing:
        raise ValueError('Missing EFI files in boot volume: ' + ', '.join(missing))


def read_report(path, **fields):
    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('duplicate JSON key')
        return obj

    def invalid_constant(value):
        raise ValueError(f'invalid JSON constant {value}')

    try:
        report = json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique_object,
                            parse_constant=invalid_constant)
        if not isinstance(report, dict):
            raise ValueError('expected a JSON object')
        for key, kind in fields.items():
            if not isinstance(report.get(key), kind):
                raise ValueError(f'expected {kind.__name__} field {key}')
        return report
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError(f'Invalid report {path}: {exc}') from exc


def _u32(value):
    return value.to_bytes(4, 'little')


def _fstab_entry(name, fs_name, fs_file, fs_type, fs_mntopts, fs_role, fs_passno, fs_mntorder):
    """Build a /filesystems/fstab child node matching the D83AP ADT schema and DT_get_fstab_entries."""
    return ({
        'name': (name + '\0').encode('ascii'),
        'vol.fs_name': (fs_name + '\0').encode('ascii'),
        'vol.fs_file': (fs_file + '\0').encode('ascii'),
        'vol.fs_type': (fs_type + '\0').encode('ascii'),
        'vol.fs_mntopts': (fs_mntopts + '\0').encode('ascii') if fs_mntopts else b'',
        'vol.fs_role': _u32(fs_role),
        'vol.fs_passno': _u32(fs_passno),
        'vol.fs_mntorder': _u32(fs_mntorder),
    }, [])


def allow_unencrypted_data(tree):
    """Allow the stock APFS check to mount unencrypted Data on this SEP-less port via /filesystems/DoNotUseSEP.

    Do not advertise /filesystems/e-apfs: marble uses an unencrypted single Data volume (role 0x40)
    with no split User volume (role 0x2) and no pre-seeded usersession.kb. Advertising e-apfs forces
    usermanagerd into splitUserVolumeEnabled=1, which panics on first boot when usersession.kb is absent.
    Populate /filesystems/fstab with both boot-container APFS volume roles present on marble:
    System (0x1, sealed, ro) and Data (0x40, unencrypted, rw), matching D83AP.
    """
    _, nodes = tree
    if any(props['name'] == b'filesystems\0' for props, _ in nodes):
        raise ValueError('ADT already has a filesystems node')
    entries = [
        _fstab_entry('system-vol', 'System', '/', 'ro', '', 0x1, 1, 0),
        _fstab_entry('data-vol', 'Data', '/private/var', 'rw', 'nosuid,nodev', 0x40, 2, 3),
    ]
    fstab = ({
        'name': b'fstab\0',
        'os_env_type': _u32(1),
        'max_fs_entries': _u32(len(entries)),
    }, entries)
    nodes.append(({
        'name': b'filesystems\0',
        'DoNotUseSEP': _u32(1),
    }, [fstab]))


def add_bluetooth_node(armio, mac):
    """Append /arm-io/bluetooth with the H4/3 Mbps properties read by MarbleBluetooth.cpp."""
    if len(mac) != 6:
        raise ValueError('Bluetooth local-mac-address must be 6 bytes')
    _, children = armio
    if any(props['name'] == b'bluetooth\0' for props, _ in children):
        raise ValueError('ADT already has an /arm-io/bluetooth node')
    children.append(({
        'name': b'bluetooth\0',
        'compatible': b'qcom,wcn6855-bt\0',
        'status': b'okay\0',
        'transport-encoding': struct.pack('<I', 1),
        'transport-speed': struct.pack('<I', 3000000),
        'local-mac-address': bytes(mac),
    }, []))


def pack(kernel, runtime_dir, destination, *, bluetooth=False):
    out = BUILD / 'package'
    root = INPUTS / 'system'
    dsp = INPUTS / 'firmware/adsp2.mbn'
    slpi = INPUTS / 'firmware/slpi2.mbn'
    from build_firmware import build as build_firmware_binaries
    binaries = build_firmware_binaries(BUILD / 'firmware')
    out.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(DEVICE / 'shared/source/scripts'))
    from unixnu.profiles import merge
    board = tomllib.loads((DEVICE / 'board.toml').read_text())
    profile = deepcopy(KERNEL)
    prelink = read_report(kernel.parent / 'kernel.fileset.json', inputs=dict, candidate_sha256=str,
                          mapping_complete=bool, candidate_written=bool, missing=dict, stubbed=dict,
                          allow_missing=bool)
    if (not prelink.get('mapping_complete') or not prelink.get('candidate_written')
            or prelink.get('missing') or prelink.get('stubbed') or prelink.get('allow_missing')):
        raise ValueError('Candidate requires the complete kernel SDK prelink closure')
    if prelink.get('inputs', {}).get('kernelcache_sha256') != profile['kernel']['prelink']['kernelcache_sha256']:
        raise ValueError('Candidate original kernel collection differs from the kernel SDK')
    native = kernel.parent / 'kernel.native.macho'
    if prelink.get('inputs', {}).get('native_sha256') != digest(native):
        raise ValueError('Candidate native kernel differs from this board build')
    source_kernel = kernel.parent / 'kernel.fileset.macho'
    if prelink.get('candidate_sha256') != digest(source_kernel):
        raise ValueError('Fileset kernel differs from its prelink report')
    if kernel != source_kernel.resolve():
        debug = read_report(kernel.with_suffix('.debug.json'), source_sha256=str, debug_sha256=str)
        if debug['source_sha256'] != digest(source_kernel) or debug['debug_sha256'] != digest(kernel):
            raise ValueError('Debug image provenance differs from this fileset kernel')
    runtime = read_report(runtime_dir / 'report.json', build=str, abi=str, addon_sha256=str,
                          trust_cache_sha256=str)
    if runtime['build'] != SYSTEM['build'] or runtime['abi'] != 'submit-manifest':
        raise ValueError('The runtime must match the system and NativeMetal submission ABI')
    addon = runtime_dir / 'runtime.gpuaddon'
    owner = runtime_dir / 'owner.trustcache'
    if runtime.get('addon_sha256') != digest(addon) or runtime.get('trust_cache_sha256') != digest(owner):
        raise ValueError('Runtime addon or owner trust module differs from its build report')
    if not 24 <= addon.stat().st_size <= 128 << 20:
        raise ValueError('Runtime addon exceeds the selected loader capacity')
    data_profile = storage()
    metadata = {'logical_bytes': data_profile.get('combined_logical_bytes', data_profile['data_logical_bytes']), 'volume_uuid': data_profile['data_volume_uuid']}
    sys.path.insert(0, str(DEVICE / 'shared/sources/XnuPrelink'))
    from kc_image import Image
    collection = Image(kernel.read_bytes())
    member = Image(collection.data, collection.entries['com.apple.kernel'][1])
    symbols = {name: address for address, names in member.symbols().items() for name in names}
    manifest = any(name.startswith('__ZN22NativeAdrenoUserClient18submitManifestFlexE') for name in symbols)
    if not manifest or '_native_legacy_scaled_latches' not in symbols:
        raise ValueError('The kernel requires NativeMetal and board display support')
    from cellular import require_cellular
    require_cellular(runtime, native)
    from marble_bluetooth import boot_args
    if runtime.get('bluetooth', False) is not bluetooth:
        raise ValueError('Bluetooth runtime and boot profiles differ')
    board['payload']['kernel_args'] = boot_args(board['payload']['kernel_args'], bluetooth)
    arguments = ' '.join(board['payload']['kernel_args'])
    window = kernel_window(kernel, dsp, metadata, arguments, out / 'KernelSeed.bin', slpi)
    profile['root'] = {}
    target = SYSTEM['version']
    profile['ipsw'].update(build=SYSTEM['build'], version=target, sha256=SYSTEM['sha256'])
    for name, component in [('os', 'OS'), ('systemos', 'Cryptex1,SystemOS')]:
        image = SYSTEM['images'][component]
        profile['root'][name + '_volume_uuid'] = image['volume_uuid']
        profile['root'][name + '_image_sha256'] = image['sha256']
    board['payload']['adt']['root_match_volume_uuid'] = profile['root']['os_volume_uuid']
    images = []
    sealed = None
    for name, component in [('OS', 'OS'), ('SystemOS', 'Cryptex1,SystemOS')]:
        item = SYSTEM['images'][component]
        if name == 'OS' and (record := sealed_system_image(root, name, item)):
            # Combined container stores OS inside the writable container tail, not a separate SHNGROOT window.
            sealed = record
            continue
        path = root / item['path']
        if digest(path) != item['sha256']:
            raise ValueError('System disk differs from its source record: ' + name)
        gap = item['zero_extent']
        stored = item['bytes'] - gap['length']
        if (path.stat().st_size != item['bytes'] or not 0 < gap['offset'] <= stored
                or not 0 < gap['length'] <= stored or (gap['offset'] | gap['length']) % 4096):
            raise ValueError(f'Invalid zero extent for {name}')
        images.append({'name': name, 'source': str(path), 'format': 'zero-extent', 'raw_bytes': stored,
                       'zero_extent': gap, 'sha256': gap['packed_sha256']})
    if sealed:
        board['payload']['adt']['sealed_volume_metadata'] = sealed['metadata']
    images.append({'name': 'KernelSeed', 'source': str(window), 'format': 'raw', 'raw_bytes': window.stat().st_size,
                   'sha256': digest(window)})
    total = storage_manifest(images, out)
    platform = DEVICE / 'firmware'
    stage = out / 'stage/EFI/UniXNU'
    payloads = stage / 'Payloads'
    payloads.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(binaries / 'UniXNU.efi', stage / 'UniXNU.efi')
    shutil.copyfile(binaries / 'DarwinBoot.efi', payloads / 'DarwinBoot.efi')
    (payloads / 'kernel.macho').unlink(missing_ok=True)
    shutil.copyfile(addon, payloads / 'kernel.macho.gpuaddon')
    caches = [root / 'ipsw' / name for name in profile['ipsw']['sha256'] if name.endswith('.trustcache')]
    for cache in caches:
        if digest(cache) != profile['ipsw']['sha256'][cache.name]:
            raise ValueError('Original target trust cache differs: ' + cache.name)
    caches = static_first(caches)
    subprocess.run([sys.executable, str(DEVICE / 'shared/source/scripts/bundle-ipsw-trust.py'),
                    str(payloads / 'kernel.macho.trustcache'), *map(str, caches), str(owner)], check=True)
    tree, _ = read_adt((INPUTS / 'identity.adt').read_bytes())
    chosen = next(node[0] for node in tree[1] if node[0]['name'] == b'chosen\0')
    identity = f'{int.from_bytes(chosen["unique-chip-id"], "little"):x}'
    if not identity:
        raise ValueError('Missing device identity')
    sys.path.insert(0, str(DEVICE / 'shared/source/scripts'))
    from unixnu.devicetree import generate
    hardware = out / 'marble-hardware.dtb'
    spec = board['device_tree']
    roots = {'device': DEVICE, 'soc': DEVICE / 'socs' / board['board']['soc_source']}
    def hardware_source(value):
        prefix, separator, relative = value.partition(':')
        return roots[prefix] / relative if separator else DEVICE / value
    command = ['dtc', '-I', 'dts', '-O', 'dtb', '-o', str(hardware)]
    for include in spec.get('include_dirs', []):
        command += ['-i', str(hardware_source(include))]
    command.append(str(hardware_source(spec['source'])))
    with (out / 'device-tree.log').open('w') as log:
        subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True)
    adt = generate(hardware, merge(profile, board), unique_chip_id=identity,
                   data=False, trust=True, addon=True)
    tree, _ = read_adt(adt)
    allow_unencrypted_data(tree)
    apple = original_apple_adt(root, profile)
    apple_product, apple_children = next(node for node in apple[1] if node[0]['name'] == b'product\0')
    product, children = next(node for node in tree[1] if node[0]['name'] == b'product\0')
    # As on fuxi, VirtualAudio resolves the AID tuning directory through
    # /product/audio. Copy only the selector, not the Apple amp calibration.
    acoustic = next((p.get('acoustic-id') for p, _ in apple_children
                     if p['name'] == b'audio\0'), None)
    if acoustic is not None:
        if len(acoustic) != 4:
            raise ValueError('Invalid Apple acoustic-id')
        audio = next((p for p, _ in children if p['name'] == b'audio\0'), None)
        if audio is None:
            audio = {'name': b'audio\0'}
            children.append((audio, []))
        audio['acoustic-id'] = acoustic
    # MobileGestalt maps this opaque identifier to its native product enum.
    # VirtualAudio uses that enum to construct the target OS routing database
    # and actuator settings independently of the advertised UI geometry.
    if len(apple_product.get('product-id', b'')) != 20:
        raise ValueError('Target Apple device tree requires its native product-id')
    product['product-id'] = apple_product['product-id']
    identity_profile = profile['ui_identity']
    if (identity_profile['product'] != profile['ipsw']['product']
            or apple[0]['target-type'].rstrip(b'\0').decode() != identity_profile['target_type']
            or apple[0]['compatible'].split(b'\0')[0].decode() != identity_profile['hardware_model']):
        raise ValueError('UI identity must match the system device tree')
    product['jetsam-properties-product-type'] = apple_product.get(
        'jetsam-properties-product-type', apple[0]['target-type'])
    identity_keys = ('product-name', 'product-description', 'artwork-device-idiom',
                     'artwork-device-subtype', 'artwork-scale-factor', 'artwork-display-gamut',
                     'compatible-device-fallback', 'thin-bezel', 'large-format-phone',
                     'island-notch-location', 'chrome-identifier',
                     'oled-display', 'udid-version')
    for key in identity_keys:
        product.pop(key, None)
        if key in apple_product:
            product[key] = apple_product[key]
    product['product-name'] = identity_profile['name'].encode() + b'\0'
    product['product-description'] = identity_profile['name'].encode() + b'\0'
    tree[0]['model'] = identity_profile['product'].encode() + b'\0'
    tree[0]['target-type'] = identity_profile['target_type'].encode() + b'\0'
    tree[0]['ui-hardware-model'] = identity_profile['hardware_model'].encode() + b'\0'
    product['model'] = identity_profile['product'].encode() + b'\0'
    chosen = next(node for node in tree[1] if node[0]['name'] == b'chosen\0')
    from cellular import add_baseband
    compat = tree[0].get('compatible', b'').split(b'\0')
    if compat and compat[0] != identity_profile['hardware_model'].encode():
        compat[0] = identity_profile['hardware_model'].encode()
        tree[0]['compatible'] = b'\0'.join(compat)
    add_baseband(tree, product, chosen[0], (out/'root_manifest.bin').read_bytes())
    tokens = arguments.split()
    resident_usb = 'rootstage-runtime-usb=3' in tokens
    affinities = list(range(0, 0x800, 0x100))
    if resident_usb:
        cpus = next(node for node in tree[1] if node[0]['name'] == b'cpus\0')
        cpus[1][:] = [node for node in cpus[1]
                      if int.from_bytes(node[0].get('reg', b''), 'little') != 0x100]
        affinities.remove(0x100)
    apple_chosen = next(node[0] for node in apple[1] if node[0]['name'] == b'chosen\0')
    for key in ('crypto-hash-method', 'amfi-only-platform-code'):
        if key not in apple_chosen:
            raise ValueError('Target Apple device tree requires ' + key)
        chosen[0][key] = apple_chosen[key]
    geometry, layout = display_geometry(), display_layout()
    display_mode = os.environ.get('MARBLE_DISPLAY_MODE')
    if display_mode not in ('standard', 'zoomed'):
        display_mode = 'standard'
        for arg in board.get('payload', {}).get('kernel_args', ()):
            if arg.startswith('marble-display-mode=') and arg.split('=', 1)[1] in ('standard', 'zoomed'):
                display_mode = arg.split('=', 1)[1]
            elif arg == 'marble-display-scale=2':
                display_mode = 'zoomed'
    if display_mode == 'zoomed':
        compositor_size = [layout['zoomed_width_pixels'], layout['zoomed_height_pixels']]
        display_scale = layout.get('zoomed_scale', geometry['scale'])
        dot_pitch = layout.get('zoomed_pixels_per_inch', layout['reference_pixels_per_inch'])
        corner_radius = layout.get('zoomed_corner_radius_points', layout['corner_radius_points'])
    else:
        compositor_size = layout['compositor_size']
        display_scale = layout.get('standard_scale', geometry['scale'])
        dot_pitch = layout.get('standard_pixels_per_inch', layout['reference_pixels_per_inch'])
        corner_radius = layout['corner_radius_points']
    chosen[0]['display-scale'] = struct.pack('<I', display_scale)
    chosen[0]['dot-pitch'] = struct.pack('<I', dot_pitch)
    chosen[0]['marble-display-size'] = struct.pack('<II', *compositor_size)
    chosen[0].pop('display-physical-size-mm', None)
    product['artwork-scale-factor'] = struct.pack('<I', display_scale)
    product['display-corner-radius'] = struct.pack('<II', round(corner_radius * 10000), 10000)
    haptics = ({'name': b'haptics\0', 'supports-3rd-party-haptics': struct.pack('<I', 1),
                'closed-loop': struct.pack('<I', 1)}, [])
    product_node = next(node for node in tree[1] if node[0]['name'] == b'product\0')
    product_node[1].append(haptics)
    hashed = 0xcbf29ce484222325
    seed = int(identity, 16)
    for shift in range(0, 64, 8):
        hashed = ((hashed ^ ((seed >> shift) & 255)) * 0x100000001b3) & 0xffffffffffffffff
    mac = bytearray(hashed.to_bytes(8, 'little')[:6])
    mac[0] = (mac[0] & 0xfe) | 2
    chosen[0]['mac-address-wifi0'] = bytes(mac)
    armio = next(node for node in tree[1] if node[0]['name'] == b'arm-io\0')
    intc=next(node for node in armio[1] if node[0]['name']==b'intc\0')
    intc[0]['firmware-awake']=bytes(4)
    armio[1].append(({'name': b'wlan\0', 'compatible': b'qcom,wcn6855\0', 'status': b'okay\0',
                      'local-mac-address': bytes(mac)}, []))
    bt_hashed = 0xcbf29ce484222325
    for byte in b'unixnu-bluetooth' + seed.to_bytes(8, 'little'):
        bt_hashed = ((bt_hashed ^ byte) * 0x100000001b3) & 0xffffffffffffffff
    bt_mac = bytearray(bt_hashed.to_bytes(8, 'little')[:6])
    bt_mac[0] = (bt_mac[0] & 0xfe) | 2
    add_bluetooth_node(armio, bt_mac)
    memory = next(node[0] for node in chosen[1] if node[0]['name'] == b'memory-map\0')
    memory['RootDisks'] = bytes(16)
    # Persistent Data is published by MarbleRootDisk using the mailbox UUID
    # and geometry. This candidate uses the existing UFS volume.
    memory.pop('RAMDisk', None)
    memory.pop('PackedRAMDisk', None)
    (payloads / 'kernel.macho.adt').write_bytes(write_adt(tree))
    text = ('version = 1\n[boot]\ntimeout = 0\ndefault = "marble"\n[kits]\nautoload = false\n'
            '[[driver]]\npath = "Payloads/DarwinBoot.efi"\n[[entry]]\nid = "marble"\n'
            f'title = "marble iOS {target}"\ntype = "xnu"\npath = "Payloads/kernel.macho"\n'
            'args = ' + json.dumps(arguments) + '\n')
    (stage / 'unixnu.toml').write_text(text)
    volume = out / 'volume.img'
    volume_bytes = (sum(p.stat().st_size for p in stage.rglob('*') if p.is_file()) + (4 << 20) + (1 << 20) - 1) & -(1 << 20)
    with volume.open('wb') as stream:
        stream.truncate(volume_bytes)
    subprocess.run(['mformat', '-i', str(volume), '-v', 'MARBLEESP', '::'], check=True)
    subprocess.run(['mcopy', '-i', str(volume), '-s', '-Q', str(stage.parent), '::/'], check=True)
    verify_efi_volume(volume, stage.parent)
    trace = symbols.get('_native_marble_boot_events')
    trust_bytes = (payloads / 'kernel.macho.trustcache').stat().st_size
    prefix = (trust_bytes + 0x1fffff) & ~0x1fffff
    trace_offset = ((collection.base & 0x1fffff) + prefix + trace - collection.base) if trace else None
    blobs = [('loader.efi', (binaries / 'MarbleBootstrap.efi').read_bytes()),
             ('kernel.seed', window.read_bytes()),
             ('root.gicawake', b'1'),
             ('root.usb', b'1'),
             ('root.storage', b'1'), ('volume.img', volume.read_bytes())]
    if not resident_usb:
        blobs.insert(2, ('root.nativeusb', b'1'))
    hz = int(next(token.split('=')[1] for token in arguments.split() if token.startswith('sheng-vsync=')))
    if hz not in (60, 90, 120):
        raise ValueError('Unsupported marble panel rate')
    blobs.insert(1, ('root.panelhz', struct.pack('<I', hz)))
    if trace_offset is not None:
        blobs.insert(1, ('root.trace', struct.pack('<Q', trace_offset)))
    body = b''.join(struct.pack('<16sII', name.encode(), len(data), 0) + data + bytes(-len(data) % 16)
                    for name, data in blobs) + bytes(24)
    boot = pack_boot_image(out, platform, struct.pack('<II', 0x50554e58, len(body)) + body, IMAGE)
    capacity = board['package']['boot_partition_bytes']
    if not 0 < capacity <= 0xffffffff:
        raise ValueError('Boot image capacity requires a positive 32-bit byte count')
    if boot.stat().st_size > capacity:
        raise ValueError('Candidate boot image exceeds the board boot-image capacity')
    destination.mkdir(parents=True, exist_ok=True)
    # Publish a finished boot image only after the firmware packer succeeds.
    for src, name in ((kernel, 'kernel.macho'), (boot, IMAGE)):
        tmp = destination / ('.' + name)
        shutil.copyfile(src, tmp)
        tmp.replace(destination / name)
    boot, kernel = destination / IMAGE, destination / 'kernel.macho'
    report = {'target': target, 'kernel_base': KERNEL['ipsw']['build'], 'image': str(boot), 'image_sha256': digest(boot),
              'delivery': 'boot-partition',
              'image_capacity_bytes': capacity,
              'kernel': str(kernel), 'kernel_sha256': digest(kernel), 'boot_args': arguments,
              'usb_owner': 'firmware-resident' if resident_usb else 'kernel',
              'enabled_cpu_affinities': affinities,
              'resident_usb_affinity': 0x100 if resident_usb else None,
              'panel_hz': hz, 'gpu_abi': runtime.get('abi'),
              'system_source': 'ufs', 'kernel_source': 'boot-image', 'storage_bytes': total,
              'kernel_seed_source': 'boot-image',
              'boot_log_offset': trace_offset,
              'ram_seed_sha256': digest(window),
              'data_logical_bytes': metadata['logical_bytes'], 'data_uuid': metadata['volume_uuid'],
              'storage_profile_sha256': digest(STORAGE), 'addon_sha256': digest(addon),
              'data_source': 'existing-ufs', 'data_reference_build': data_profile['build'],
              'data_reference_purpose': 'preserved installation UUID and geometry; target OS performs on-device migration',
              'owner_trust_cache_sha256': digest(owner), 'dsp_sha256': digest(dsp),
              'adt_sha256': digest(payloads / 'kernel.macho.adt'),
              'unixnu_efi_sha256': digest(stage / 'UniXNU.efi'),
              'darwinboot_efi_sha256': digest(payloads / 'DarwinBoot.efi'),
              'hardware_dtb': str(hardware), 'hardware_dtb_sha256': digest(hardware),
              'hardware_sources': {str(path): digest(path) for path in
                                   [hardware_source(spec['source']), DEVICE/'dts/marble.dts', roots['soc'] / 'dts/sm7475.dtsi']}, 'runtime_report': str(runtime_dir / 'report.json'),
              'system_product': profile['ipsw']['product'], 'ui_identity': identity_profile,
              'system_build': SYSTEM['build'], 'slpi_bytes': slpi.stat().st_size}
    if sealed:
        report.update(sealed_volume_metadata=sealed['metadata'],
                      sealed_volume_metadata_sha256=digest(Path(sealed['metadata'])),
                      sealed_root_hash=sealed['root_hash'],
                      sealed_snapshot_name=sealed['snapshot_name'],
                      sealed_image_sha256=SYSTEM['images']['OS']['sealed']['sha256'])
    save(destination / 'image.json', report)
    print(boot)
