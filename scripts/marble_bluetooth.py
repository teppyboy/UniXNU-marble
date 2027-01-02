"""Opt-in Marble controller and system service dependencies."""
import hashlib
import json
import re
import struct
import subprocess
import sys

from target import DEVICE, INPUTS, PAGE_SIZE, digest

JOBS = {'com.apple.bluetoothd', 'com.apple.bluetoothuserd', 'com.apple.bluetoothaudiod'}
OVERLAYS = ('bluetooth-lib/QcaBTType0.dylib', 'bluetooth-bin/QcaBluetooth.runtime')
QBT = DEVICE/'shared/sources/QcaBluetooth'
# Entry points retained against -dead_strip when callers are built with -DMARBLE_BLUETOOTH=1.
EXPORTS = ('_native_marble_bluetooth_start', '_native_marble_bluetooth_addon_ready')
CALLERS = ('MarbleMetal', 'MarbleHid18')


def boot_args(args, enabled):
    if type(enabled) is not bool or [a for a in args if a.split('=')[0] in ('bluetooth', 'qbt')] != ['bluetooth=0']:
        raise ValueError('Expected a single default bluetooth=0 and no qbt override')
    if enabled and not {'sheng-gpu-addon=1', 'marble-wifi-service=1'}.issubset(args):
        raise ValueError('Bluetooth needs the addon and launchd cache mounts')
    return ['bluetooth=1' if enabled and a == 'bluetooth=0' else a for a in args]


def _metadata(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f'Invalid Bluetooth metadata: {path}') from exc


def remove_audio_plugin(files):
    for key in list(files):
        if key.startswith('wired-hal/BTAudioHALPlugin.driver/'):
            del files[key]


def _verify_cdhash(path, expected):
    detail = subprocess.run(['codesign', '--display', '--verbose=4', str(path)],
                            check=True, capture_output=True, text=True).stderr
    page = re.search(r'^Page size=(\d+)$', detail, re.M)
    if not page or int(page.group(1)) != PAGE_SIZE:
        raise ValueError(f'Bluetooth binary page size mismatch: {path} (expected {PAGE_SIZE})')
    match = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.M)
    if not match or match.group(1) != expected:
        raise ValueError(f'Bluetooth binary CDHash mismatch: {path}')
    return bytes.fromhex(match.group(1))


def stage_userland(files, added, out_dir, bluetoothd_path):
    """Build (or reuse verified) 24C101 QcaBluetooth userland overlays and trust CDHashes."""
    report_path = out_dir / 'report.json'
    if not report_path.is_file():
        subprocess.run([sys.executable, str(QBT / 'tools/build-userland.py'), str(out_dir),
                        '--bluetoothd', str(bluetoothd_path),
                        '--os', 'ios27-24c101', '--pagesize', str(PAGE_SIZE)], check=True)
    report = _metadata(report_path)
    mapping = {
        'lib/QcaBTType0.dylib': 'bluetooth-lib/QcaBTType0.dylib',
        'bin/BlueTool': 'bluetooth-bin/BlueTool',
        'bin/bluetoothd': 'bluetooth-bin/bluetoothd',
    }
    for rel, dest in mapping.items():
        meta = report['files'][rel]
        src = out_dir / rel
        data = src.read_bytes()
        if hashlib.sha256(data).hexdigest() != meta['sha256']:
            raise ValueError(f'Bluetooth userland SHA mismatch: {rel}')
        added.add(_verify_cdhash(src, meta['cdhash']))
        files[dest] = (0o755, data)
    marker = json.dumps({'native_input_sha256': report['native_input_sha256'],
                         'files': {k: v['sha256'] for k, v in report['files'].items()}},
                        sort_keys=True).encode() + b'\n'
    files['bluetooth-bin/QcaBluetooth.runtime'] = (0o644, marker)
    return report.get('launchd_job_overrides', {})


def validate_firmware(name, data):
    """Validate Qualcomm TLV patch/NVM structure (matches MarbleBluetoothFirmware.h)."""
    if len(data) < 4:
        raise ValueError(f'Bluetooth firmware TLV truncated: {name}')
    type_len = struct.unpack_from('<I', data, 0)[0]
    kind, length = type_len & 0xff, type_len >> 8
    if kind == 1:
        if length != len(data) - 4 or length < 24:
            raise ValueError(f'Bluetooth firmware patch header invalid: {name}')
        total_size, data_length = struct.unpack_from('<II', data, 4)
        if data[14] > 3 or total_size > length or data_length > total_size:
            raise ValueError(f'Bluetooth firmware patch fields invalid: {name}')
        return
    if kind == 2:
        if length != len(data) - 4:
            raise ValueError(f'Bluetooth firmware NVM length invalid: {name}')
        offset, span = 4, length
    elif kind == 4:
        if length != len(data) - 4 or len(data) < 8:
            raise ValueError(f'Bluetooth firmware NVM wrapper invalid: {name}')
        inner = struct.unpack_from('<I', data, 4)[0]
        if inner & 0xff != 2:
            raise ValueError(f'Bluetooth firmware NVM inner type invalid: {name}')
        span, offset = inner >> 8, 8
        if span > len(data) - offset:
            raise ValueError(f'Bluetooth firmware NVM inner length invalid: {name}')
    else:
        raise ValueError(f'Bluetooth firmware TLV type invalid: {name} ({kind})')
    tags = data[offset:]
    index = 0
    while index + 12 <= span:
        tag_length = struct.unpack_from('<H', tags, index + 2)[0]
        if index + 12 + tag_length > span:
            raise ValueError(f'Bluetooth firmware NVM tag overflow: {name}')
        index += 12 + tag_length
    if index != span:
        raise ValueError(f'Bluetooth firmware NVM trailing bytes: {name}')


def firmware_manifest_inc(manifest=None):
    """Render the kernel firmware size/SHA-256 table from the pinned manifest."""
    if manifest is None:
        manifest = _metadata(DEVICE/'firmware/bluetooth/manifest.json')
    lines = [
        '/* Generated by scripts/marble_bluetooth.py from firmware/bluetooth/manifest.json. */',
        '/* Do not edit by hand; update the manifest and regenerate this table. */',
        'static const struct marble_bt_firmware_manifest_entry marble_bt_firmware_manifest[] = {',
    ]
    for name, spec in sorted(manifest['files'].items()):
        if not re.fullmatch(r'[a-z0-9._]+', name) or len(name) > 40:
            raise ValueError(f'Invalid Bluetooth firmware name: {name}')
        digest = bytes.fromhex(spec['sha256'])
        if len(digest) != 32 or not 0 < spec['bytes'] <= 4 * 1024 * 1024:
            raise ValueError(f'Invalid Bluetooth firmware metadata: {name}')
        values = ', '.join(f'0x{byte:02x}' for byte in digest)
        lines.append(f'    {{ "{name}", {spec["bytes"]}u,')
        lines.append(f'      {{ {values} }} }},')
    lines.append('};')
    return '\n'.join(lines) + '\n'


def write_firmware_manifest_inc(path=None, manifest=None):
    path = path or DEVICE/'package/MarbleBluetoothFirmwareManifest.inc'
    path.write_text(firmware_manifest_inc(manifest))
    return path


def stage(files, root=INPUTS/'firmware/bluetooth', manifest=None):
    for key in OVERLAYS:
        if key not in files or not files[key][1]:
            raise ValueError(f'Missing Bluetooth runtime overlay: {key}')
    if manifest is None:
        manifest = _metadata(DEVICE/'firmware/bluetooth/manifest.json')
    for name, spec in manifest['files'].items():
        key = 'firmware/qca/' + name
        path = root/name
        data = files[key][1] if key in files and not path.exists() else path.read_bytes()
        if len(data) != spec['bytes'] or hashlib.sha256(data).hexdigest() != spec['sha256']:
            raise ValueError(f'Bluetooth firmware mismatch: {name}')
        validate_firmware(name, data)
        files[key] = (0o644, data)


def kernel_units(boot):
    lock = _metadata(QBT/'tools/source-lock.json')
    for name, sha in lock['files'].items():
        path = QBT/'out/linux'/name.split('/')[-1]
        if digest(path) != sha:
            raise ValueError(f'Bluetooth Linux source mismatch: {path}')
    sources = [DEVICE/'package/MarbleBluetooth.cpp', DEVICE/'package/MarbleBluetoothFirmware.c',
               QBT/'out/linux/btqca.c', *(QBT/'src'/f'qbt_{n}.c' for n in ('core', 'geni', 'linux', 'transport'))]
    for source in sources:
        record = boot/(source.stem + '.command.json')
        if record.is_file():
            yield record, source
        else:
            yield None, source
