"""Opt-in Marble controller and system service dependencies."""
import hashlib
import json

from target import DEVICE, INPUTS, digest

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
