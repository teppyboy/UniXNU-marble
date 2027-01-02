import hashlib
import plistlib
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import marble_bluetooth as bt
import target


class BluetoothProfile(unittest.TestCase):
    def test_boot(self):
        args = target.BOARD['payload']['kernel_args']
        self.assertEqual(bt.boot_args(args, False), args)
        self.assertEqual(bt.boot_args(args, True), ['bluetooth=1' if a == 'bluetooth=0' else a for a in args])
        for bad in (args + ['qbt=0'], args + ['bluetooth=1'], [a for a in args if a != 'marble-wifi-service=1']):
            with self.assertRaises(ValueError):
                bt.boot_args(bad, True)

    def test_disabled_base_addon(self):
        files = {'wired-hal/BTAudioHALPlugin.driver/Info.plist': (0o644, b'old'),
                 'wired-hal/MarbleAudio.driver/Info.plist': (0o644, b'keep')}
        bt.remove_audio_plugin(files)
        self.assertEqual(list(files), ['wired-hal/MarbleAudio.driver/Info.plist'])

    def test_payload(self):
        files: dict[str, tuple[int, bytes]] = dict.fromkeys(bt.OVERLAYS, (0o755, b'overlay'))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blob = (struct.pack('<I', (24 << 8) | 1) + struct.pack('<II', 24, 24)
                    + bytes([1, 0, 3, 0]) + bytes(12))
            manifest = {'files': {'hpbtfw21.tlv': {'bytes': len(blob), 'sha256': hashlib.sha256(blob).hexdigest()}}}
            with self.assertRaises(FileNotFoundError):
                bt.stage(files, root, manifest)
            path = root/'hpbtfw21.tlv'
            path.write_bytes(b'bad data')
            with self.assertRaises(ValueError):
                bt.stage(files, root, manifest)
            path.write_bytes(blob)
            bt.stage(files, root, manifest)
            self.assertEqual(files['firmware/qca/hpbtfw21.tlv'], (0o644, blob))
            for key in bt.OVERLAYS:
                with self.assertRaises(ValueError):
                    bt.stage({k:v for k,v in files.items() if k != key}, root, manifest)

    def test_kernel_dependencies(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bt, 'QBT', Path(tmp)):
            root = Path(tmp)
            (root/'tools').mkdir()
            (root/'tools/source-lock.json').write_text('{"files":{"btqca.c":"bad"}}')
            with self.assertRaises(FileNotFoundError):
                list(bt.kernel_units(root))
            (root/'out/linux').mkdir(parents=True)
            (root/'out/linux/btqca.c').write_bytes(b'linux')
            with self.assertRaises(ValueError):
                list(bt.kernel_units(root))
            with patch.object(bt, 'digest', return_value='bad'):
                units = list(bt.kernel_units(root))
            self.assertEqual({p.stem for _, p in units}, {'MarbleBluetooth', 'MarbleBluetoothFirmware',
                             'btqca', 'qbt_core', 'qbt_geni', 'qbt_linux', 'qbt_transport'})

    def test_jobs(self):
        import build_device as build
        def jobs(labels):
            return {'LaunchDaemons': {f'/System/Library/LaunchDaemons/{name}.plist': {'Label': name} for name in labels}}
        data = plistlib.dumps(jobs(['org.unixnu.' + name for name in build.BOARD_JOBS]))
        for enabled in (False, True):
            with patch.object(build, 'stock_launchd', return_value=jobs(build.ANALYSIS_JOBS | {'com.apple.BlueTool'})):
                cache = build.configure_jobs(data, enabled)
            labels = {job['Label'] for job in cache['LaunchDaemons'].values()}
            self.assertEqual(labels & build.ANALYSIS_JOBS, bt.JOBS if enabled else set())
    def test_linkage_contract(self):
        import build_board as board
        self.assertEqual(board.BLUETOOTH_EXPORTS, bt.EXPORTS)
        self.assertEqual(board.BLUETOOTH_CALLERS, bt.CALLERS)
        cellular = (Path('/tmp/qcom'), {})
        for stem in bt.CALLERS:
            src = Path(f'/tmp/{stem}.cpp')
            self.assertNotIn('-DMARBLE_BLUETOOTH=1', board.unit_flags(src, cellular, bluetooth=False))
            self.assertIn('-DMARBLE_BLUETOOTH=1', board.unit_flags(src, cellular, bluetooth=True))

    def test_archived_system_build(self):
        import build_marble_bluetooth_userspace as userspace
        daemon = b'fixture bluetoothd'
        def build(product_build, product_version=None, daemon_bytes=daemon, daemon_sha=None):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                plist = root / 'os/System/Library/CoreServices/SystemVersion.plist'
                plist.parent.mkdir(parents=True)
                plist.write_bytes(plistlib.dumps({
                    'ProductBuildVersion': product_build,
                    'ProductVersion': product_version or target.SYSTEM['version']}))
                bluetoothd = root / 'os/usr/sbin/bluetoothd'
                bluetoothd.parent.mkdir(parents=True)
                bluetoothd.write_bytes(daemon_bytes)
                out = root / 'out'
                argv = ['build_marble_bluetooth_userspace', '--baseline-addon', str(root / 'addon'),
                        '--os-root', str(root / 'os'), '--output', str(out)]
                expected = daemon_sha or hashlib.sha256(daemon_bytes).hexdigest()
                with patch.object(sys, 'argv', argv), \
                        patch.object(userspace, 'DAEMON_SHA256', expected), \
                        patch.object(userspace.subprocess, 'run', side_effect=RuntimeError('compiler invoked')):
                    try:
                        userspace.main()
                    except Exception as error:
                        if not isinstance(error, RuntimeError):
                            self.assertFalse(out.exists(), 'output written before validation')
                        raise
        # The BlueTool source comes from the OS volume being packaged, not from the Data record.
        with self.assertRaisesRegex(ValueError, 'original archived system'):
            build('22H384')
        with self.assertRaisesRegex(ValueError, 'original archived system'):
            build(target.SYSTEM['build'], product_version='27.3.0')
        with self.assertRaisesRegex(ValueError, 'Unrecognized archived bluetoothd'):
            build(target.SYSTEM['build'], daemon_bytes=b'other', daemon_sha=hashlib.sha256(daemon).hexdigest())
        with self.assertRaisesRegex(RuntimeError, 'compiler invoked'):
            build(target.SYSTEM['build'])


if __name__ == '__main__':
    unittest.main()
