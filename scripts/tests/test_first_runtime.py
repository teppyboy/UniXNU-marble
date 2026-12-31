import json
import plistlib
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_device as build
from marble_native_metal import pack_addon
from prepare_phone_resources import unpack_addon

MACHO = struct.pack('<8I', 0xfeedfacf, 0x100000c, 0x80000002, 6, 0, 0, 0, 0)
SIGNED = struct.pack('<8I', 0xfeedfacf, 0x100000c, 0x80000002, 6, 1, 16, 0, 0) + struct.pack('<4I', 0x1d, 16, 0, 0)
GPU_ARCHIVE = struct.pack('>7I', 0xcafebabe, 1, 0x1000013, 0, 28, 4, 0) + b'\xcf\xfa\xed\xfe'


def detached_signature(command, **kwargs):
    """Write the detached launchd cache signature that codesign would produce."""
    if '--detached' in command:
        Path(command[command.index('--detached') + 1]).write_bytes(b'signature')


def board_jobs():
    return {'LaunchDaemons': {
        '/System/Library/LaunchDaemons/org.unixnu.marble.cellular.plist': {'Label': 'org.unixnu.marble.cellular'},
        '/System/Library/LaunchDaemons/org.unixnu.wifi.supplicant.plist': {'Label': 'org.unixnu.wifi.supplicant'},
    }}


def stock_jobs():
    labels = build.ANALYSIS_JOBS | {'com.apple.assetsd'}
    return {'LaunchDaemons': {f'/System/Library/LaunchDaemons/{name}.plist': {'Label': name}
                              for name in labels}}


class BoardJobs(unittest.TestCase):
    def test_board_jobs_match_their_producers(self):
        from cellular import LABEL
        from marble_wifi_userspace import LABEL as wifi
        self.assertEqual({LABEL, wifi}, {'org.unixnu.' + name for name in build.BOARD_JOBS})

    def test_removed_debug_jobs_are_not_required(self):
        data = plistlib.dumps(board_jobs())
        with patch.object(build, 'stock_launchd', return_value=stock_jobs()):
            cache = build.configure_jobs(data)
        labels = {job['Label'] for job in cache['LaunchDaemons'].values()}
        self.assertEqual(labels - build.ANALYSIS_JOBS,
                         {'com.apple.assetsd', 'org.unixnu.marble.cellular', 'org.unixnu.wifi.supplicant'})

    def test_missing_board_job_is_rejected(self):
        jobs = board_jobs()
        del jobs['LaunchDaemons']['/System/Library/LaunchDaemons/org.unixnu.marble.cellular.plist']
        with patch.object(build, 'stock_launchd', return_value=stock_jobs()), \
                self.assertRaises(KeyError):
            build.configure_jobs(plistlib.dumps(jobs))


class UnsignedRuntime(unittest.TestCase):
    def test_signing_required_lists_macho_and_cache_signature(self):
        files = {'bin/tool': (0o755, MACHO), 'posters-local/Apple': (0o755, SIGNED),
                 'posters-local/Shaders.metallib': (0o644, GPU_ARCHIVE), 'etc/wifi/wpa_supplicant.conf': (0o644, b'ap_scan=1\n'),
                 'xpc/launchd.plist': (0o644, b'plist')}
        self.assertEqual(build.signing_required(files), ['bin/tool', 'xpc/launchd.plist.sig'])

    def test_trust_module_layout(self):
        records = {bytes([i]) * 20 + bytes([2, 0, 0, 0]) for i in (2, 1)}
        module = build.trust_module(records)
        version, digest, count = struct.unpack_from('<I16sI', module)
        self.assertEqual((version, count, len(module)), (2, 2, 24 + 2 * 24))
        self.assertEqual(module[24:44], bytes([1]) * 20)

    def test_missing_board_service_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Missing board services'):
            build.require_runtime_files({})

    def test_first_runtime_is_unsigned_and_shares_the_finish(self):
        with tempfile.TemporaryDirectory() as root:
            runtime, system = Path(root) / 'runtime', Path(root) / 'system'
            hal = system / 'System/Library/Audio/Plug-Ins/HAL/AirPlayHalogen.driver'
            hal.mkdir(parents=True)
            (hal / 'Info.plist').write_bytes(b'hal')
            (system / 'System/Library/xpc').mkdir(parents=True)
            (system / 'System/Library/xpc/launchd.plist').write_bytes(b'stock')

            def services(files):
                files.update({
                    'bin/marble-cellular': (0o755, MACHO),
                    'bin/unixnu-wpa_supplicant': (0o755, MACHO),
                    'etc/wifi/wpa_supplicant.conf': (0o644, b'ap_scan=1\n'),
                    'daemons/org.unixnu.wifi.supplicant.plist': (0o644, plistlib.dumps({'Label': 'org.unixnu.wifi.supplicant'})),
                    'wired-hal/MarbleHaptics.driver/MarbleHaptics': (0o755, MACHO),
                })
                jobs = board_jobs()['LaunchDaemons']
                jobs['/System/Library/LaunchDaemons/org.unixnu.wifi.supplicant.plist'] = plistlib.loads(
                    files['daemons/org.unixnu.wifi.supplicant.plist'][1])
                files['xpc/launchd.plist'] = (0o644, plistlib.dumps({'LaunchDaemons': jobs}))

            def gpu(files, compiler, sign):
                files['addons/NativeAdrenoMetal.bundle/NativeAdrenoMetal'] = (0o755, MACHO)
                return {'seed_sha256': 'seed', 'cdhash': None, 'phone_ui_cdhash': None,
                        'power_threads_cdhash': None, 'native_metal_commit': 'abc1234'}

            firmware = {f'firmware/ath11k/WCN6855/hw2.1/{name}': (0o644, b'fw')
                        for name in build.FIRMWARE}
            with patch.object(build, 'runtime', runtime), patch.object(build, 'system', system), \
                    patch.object(build, 'stock_launchd', return_value=stock_jobs()), \
                    patch.object(build, 'register_posters', return_value=['org.example.poster']), \
                    patch.object(build, 'board_services', services), \
                    patch.object(build, 'native_metal_bundle', gpu), \
                    patch.object(build, 'pinned_firmware', return_value=firmware), \
                    patch.object(build, 'install_wallpapers',
                                 lambda files, info: files.update(
                                     {'wp-local/DefaultWallpapers~iphone.plist': (0o644, b'wp')})), \
                    patch.object(build.subprocess, 'run') as run:
                build.runtime_source(Path('/compiler'))

            self.assertFalse((runtime / 'owner.trustcache').exists())
            report = json.loads((runtime / 'report.json').read_text())
            self.assertEqual(report['build'], '24C101')
            self.assertEqual(report['abi'], 'submit-manifest')
            self.assertTrue(report['cellular_voice'])
            self.assertNotIn('cdhash', report)
            self.assertNotIn('phone_ui_cdhash', report)
            self.assertEqual(report['signing_required'], [
                'addons/NativeAdrenoMetal.bundle/NativeAdrenoMetal',
                'bin/marble-cellular', 'bin/unixnu-wpa_supplicant',
                'wired-hal/MarbleHaptics.driver/MarbleHaptics', 'xpc/launchd.plist.sig'])
            files = unpack_addon(runtime / 'runtime.gpuaddon')
            self.assertIn('wired-hal/AirPlayHalogen.driver/Info.plist', files)
            cache = plistlib.loads(files['xpc/launchd.plist'][1])
            self.assertEqual({job['Label'] for job in cache['LaunchDaemons'].values()}
                             - {f'com.apple.{name}' for name in build.ANALYSIS_JOBS} - {'com.apple.assetsd'},
                             {'org.unixnu.marble.cellular', 'org.unixnu.wifi.supplicant'})
            self.assertEqual(run.call_args_list[0].args[0][0], 'plutil')
            self.assertFalse(any('codesign' in str(call) for call in run.call_args_list))


class BoardServices(unittest.TestCase):
    def test_haptics_driver_compiles_from_sdk_paths(self):
        with tempfile.TemporaryDirectory() as root:
            def agent(out):
                (out / 'marble-cellular').write_bytes(MACHO)
                return out / 'marble-cellular'

            def supplicant(component, out):
                for key in ('bin/unixnu-wpa_supplicant', 'etc/wifi/wpa_supplicant.conf',
                            'daemons/org.unixnu.wifi.supplicant.plist'):
                    (out / key).parent.mkdir(parents=True, exist_ok=True)
                    (out / key).write_bytes(plistlib.dumps({'Label': 'org.unixnu.wifi.supplicant'}))

            def clang(command, **kwargs):
                Path(command[command.index('-o') + 1]).write_bytes(MACHO)

            files = {}
            with patch.object(build, 'runtime', Path(root)), patch.object(build, 'build_agent', agent), \
                    patch.object(build, 'build_supplicant', supplicant), \
                    patch.object(build.subprocess, 'check_output', return_value='/sdk\n'), \
                    patch('build_marble_haptics.subprocess.run', side_effect=clang):
                build.board_services(files)
            self.assertEqual(files['wired-hal/MarbleHaptics.driver/MarbleHaptics'], (0o755, MACHO))
            self.assertIn('wired-hal/MarbleHaptics.driver/Info.plist', files)
            self.assertEqual(len(plistlib.loads(files['xpc/launchd.plist'][1])['LaunchDaemons']), 2)


class InstalledRuntime(unittest.TestCase):
    def test_transform_retires_base_hashes_and_keeps_the_shared_finish(self):
        with tempfile.TemporaryDirectory() as root:
            base, runtime, system = (Path(root) / name for name in ('base', 'runtime', 'system'))
            base.mkdir()
            runtime.mkdir()
            (system / 'Library/Audio/Tunings/D83/Haptics').mkdir(parents=True)
            for resource in ('System/Library/EventTimingProfiles/D83.Default.plist',
                             'System/Library/EventTimingProfiles/D83.Touch.plist',
                             'Library/Audio/Tunings/D83/Haptics/hapticengineconfig.plist'):
                path = system / resource
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'tuning')
            hal = system / 'System/Library/Audio/Plug-Ins/HAL/AirPlayHalogen.driver'
            hal.mkdir(parents=True)
            (hal / 'Info.plist').write_bytes(b'hal')

            files = {
                'bin/marble-cellular': (0o755, MACHO),
                'bin/unixnu-wpa_supplicant': (0o755, MACHO),
                'daemons/org.unixnu.wifi.supplicant.plist': (0o644, b'job'),
                'haptics-hal/MarbleHaptics.driver/MarbleHaptics': (0o755, MACHO),
                'wp-local/DefaultWallpapers~iphone.plist': (0o644, b'wp'),
                'xpc/launchd.plist': (0o644, plistlib.dumps(board_jobs())),
                'addons/NativeAdrenoMetal.bundle/Info.plist': (0o644, b'info'),
                **{f'firmware/ath11k/WCN6855/hw2.1/{name}': (0o644, b'fw') for name in build.FIRMWARE},
            }
            pack_addon([(key, *value) for key, value in sorted(files.items())], base / 'runtime.gpuaddon')
            old = ['1' * 40, '2' * 40, '3' * 40]
            (base / 'report.json').write_text(json.dumps({
                'build': '24C101', 'abi': 'submit-manifest', 'cellular': {'launchd': {}},
                'launchd': {}, 'cellular_voice': True, 'cdhash': old[0],
                'phone_ui_cdhash': old[1],
                'launchd_signature': {'cdhash': old[2]}}))
            (base / 'owner.trustcache').write_bytes(build.trust_module(
                {bytes.fromhex(value) + bytes([2, 0, 0, 0]) for value in old}))

            def gpu(files, compiler, sign):
                files['addons/NativeAdrenoMetal.bundle/NativeAdrenoMetal'] = (0o755, MACHO)
                return {'seed_sha256': 'seed', 'cdhash': 'a' * 40, 'phone_ui_cdhash': 'b' * 40,
                        'power_threads_cdhash': 'c' * 40, 'native_metal_commit': 'abc1234'}

            with patch.object(build, 'base', base), patch.object(build, 'runtime', runtime), \
                    patch.object(build, 'system', system), \
                    patch.object(build, 'stock_launchd', return_value=stock_jobs()), \
                    patch.object(build, 'register_posters', return_value=[]), \
                    patch.object(build, 'native_metal_bundle', gpu), \
                    patch.object(build, 'resign_addon_binaries', return_value=(set(), set())), \
                    patch.object(build, 'install_wallpapers', lambda files, info: None), \
                    patch.object(build.runpy, 'run_path',
                                 return_value={'verified_cdhash': lambda path, sig: 'd' * 40}), \
                    patch.object(build.subprocess, 'run', side_effect=detached_signature):
                build.runtime_build(Path('/compiler'))

            records = {row[:20] for (row,) in struct.iter_unpack(
                '24s', (runtime / 'owner.trustcache').read_bytes()[24:])}
            self.assertFalse(records & {bytes.fromhex(value) for value in old})
            self.assertEqual(records, {bytes.fromhex(value) for value in
                                       ('a' * 40, 'b' * 40, 'c' * 40, 'd' * 40)})
            report = json.loads((runtime / 'report.json').read_text())
            self.assertEqual(report['cdhash'], 'a' * 40)
            self.assertEqual(report['launchd_signature']['cdhash'], 'd' * 40)
            self.assertEqual(report['cellular']['signature']['cdhash'], 'd' * 40)




class UnsignedMetalBundle(unittest.TestCase):
    def test_bundle_builds_without_a_signer(self):
        import hashlib
        with tempfile.TemporaryDirectory() as root:
            runtime, build_dir = Path(root) / 'runtime', Path(root) / 'build'
            runtime.mkdir()
            bundle = Path(root) / 'NativeAdrenoMetal.bundle'
            bundle.mkdir()
            (bundle / 'NativeAdrenoMetal').write_bytes(MACHO)
            seed = runtime / 'air-cache-system.nmpack'
            seed.write_bytes(b'seed')
            compiler = Path(root) / 'compiler'
            compiler.write_bytes(b'cc')
            report = {'native_msaa': False, 'build': build.SYSTEM['build'],
                      'volume_uuid': build.SYSTEM['images']['OS']['volume_uuid'],
                      'sha256': hashlib.sha256(b'seed').hexdigest(),
                      'compiler': hashlib.sha256(b'cc').hexdigest()}
            (runtime / 'air-cache-system.json').write_text(json.dumps(report))
            files = {}
            with patch.object(build, 'runtime', runtime), patch.object(build, 'BUILD', build_dir), \
                    patch('marble_native_metal.build_plugin', return_value=bundle), \
                    patch('marble_native_metal.NM_REPO', Path(root)), \
                    patch('build_phone_ui.build_phone_ui_dylib',
                          return_value=bundle / 'MarblePhoneUI.dylib'), \
                    patch.object(build.subprocess, 'check_output',
                                 side_effect=['/sdk', 'abc1234\n']), \
                    patch.object(build.subprocess, 'run'):
                info = build.native_metal_bundle(files, compiler, None)
            self.assertIsNone(info['cdhash'])
            self.assertIsNone(info['phone_ui_cdhash'])
            self.assertIsNone(info['power_threads_cdhash'])
            self.assertIn('addons/NativeAdrenoMetal.bundle/NativeAdrenoMetal', files)


class FirstRuntimeEntry(unittest.TestCase):
    def test_entry_builds_the_compiler_seed_and_set_in_order(self):
        calls = []
        with patch('marble_native_metal.build_air_precompiler',
                   side_effect=lambda out: calls.append(('compiler', out)) or Path('/compiler')), \
                patch('prepare_shaders.prepare', side_effect=lambda out, compiler: calls.append(('prepare', compiler))), \
                patch.object(build, 'runtime_source', side_effect=lambda compiler, bluetooth: calls.append(('source', compiler, bluetooth))):
            build.build_first_runtime(bluetooth=True)
        self.assertEqual([call[0] for call in calls], ['compiler', 'prepare', 'source'])
        self.assertEqual(calls[2], ('source', Path('/compiler'), True))


if __name__ == '__main__':
    unittest.main()
