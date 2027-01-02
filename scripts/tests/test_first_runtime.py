import hashlib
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


APPLE_AUTH_HASHES = {'libunixnu_apple_auth_store.dylib': '5' * 40,
                     'libunixnu-ldid.dylib': '8' * 40,
                     'unixnu-anisetted': '6' * 40, 'unixnu-nacd': '7' * 40}


def apple_auth_fixture(root):
    """Minimal AppleAuthStore staging tree with valid manifests and signed artifacts."""
    staging = Path(root) / 'appleauth'
    groups = {
        'compat': {
            'libunixnu_apple_auth_store.dylib': SIGNED,
            'libunixnu-ldid.dylib': SIGNED,
            'unixnu-anisetted': SIGNED,
            'org.unixnu.anisetted.plist': plistlib.dumps({'Label': 'org.unixnu.anisetted'}),
        },
        'daemons': {
            'unixnu-nacd': SIGNED,
            'org.unixnu.nacd.plist': plistlib.dumps({'Label': 'org.unixnu.nacd'}),
        },
    }
    for group, items in groups.items():
        folder = staging / group
        folder.mkdir(parents=True)
        components = {}
        for name, data in items.items():
            (folder / name).write_bytes(data)
            entry = {'path': name, 'sha256': hashlib.sha256(data).hexdigest()}
            if name in APPLE_AUTH_HASHES:
                entry['cdhash'] = APPLE_AUTH_HASHES[name]
            components[name] = entry
        (folder / 'manifest.json').write_text(json.dumps({'components': components}))
    return staging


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

    def test_servicesintelligenced_debug_stdio_redirected_to_dev_null(self):
        stock = stock_jobs()
        stock['LaunchDaemons']['/System/Library/LaunchDaemons/com.apple.servicesintelligenced.plist'] = {
            'Label': 'com.apple.servicesintelligenced',
            'UserName': 'mobile',
            'StandardErrorPath': '/tmp/servicesintelligenced.log',
            'StandardOutPath': '/tmp/servicesintelligenced.log',
        }
        with patch.object(build, 'stock_launchd', return_value=stock):
            cache = build.configure_jobs(plistlib.dumps(board_jobs()))
        si = cache['LaunchDaemons']['/System/Library/LaunchDaemons/com.apple.servicesintelligenced.plist']
        self.assertEqual(si['StandardErrorPath'], '/dev/null')
        self.assertEqual(si['StandardOutPath'], '/dev/null')

    def test_missing_daemon_executables_are_disabled(self):
        stock = stock_jobs()
        stock['LaunchDaemons']['/System/Library/LaunchDaemons/com.apple.cellularcertd.plist'] = {
            'Label': 'com.apple.cellularcertd',
            'ProgramArguments': ['/usr/local/bin/cellularcertd'],
            'KeepAlive': {'Crashed': True},
        }
        stock['LaunchDaemons']['/System/Library/LaunchDaemons/com.apple.cryptexd.plist'] = {
            'Label': 'com.apple.cryptexd',
            'ProgramArguments': ['/System/Cryptexes/App/usr/libexec/cryptexd'],
        }
        stock['LaunchDaemons']['/System/Library/LaunchDaemons/com.apple.assetsd.plist'] = {
            'Label': 'com.apple.assetsd',
            'Program': '/usr/libexec/assetsd',
        }
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / 'usr/libexec').mkdir(parents=True)
            (Path(root) / 'usr/libexec/assetsd').write_bytes(SIGNED)
            with patch.object(build, 'stock_launchd', return_value=stock), \
                    patch.object(build, 'system', Path(root)):
                cache = build.configure_jobs(plistlib.dumps(board_jobs()))
        jobs = cache['LaunchDaemons']
        self.assertTrue(jobs['/System/Library/LaunchDaemons/com.apple.cellularcertd.plist']['Disabled'])
        self.assertNotIn('Disabled', jobs['/System/Library/LaunchDaemons/com.apple.cryptexd.plist'])
        self.assertNotIn('Disabled', jobs['/System/Library/LaunchDaemons/com.apple.assetsd.plist'])
        self.assertEqual(build.DISABLED_JOBS, ['com.apple.cellularcertd'])


class FirstRuntime(unittest.TestCase):
    def test_unsigned_macho_finds_only_unsigned_board_binaries(self):
        self.assertTrue(build.unsigned_macho(MACHO))
        for data in (SIGNED, GPU_ARCHIVE, b'ap_scan=1\n', b''):
            self.assertFalse(build.unsigned_macho(data))

    def test_trust_module_layout(self):
        records = {bytes([i]) * 20 + bytes([2, 0, 0, 0]) for i in (2, 1)}
        module = build.trust_module(records)
        version, digest, count = struct.unpack_from('<I16sI', module)
        self.assertEqual((version, count, len(module)), (2, 2, 24 + 2 * 24))
        self.assertEqual(module[24:44], bytes([1]) * 20)

    def test_missing_board_service_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Missing board services'):
            build.require_runtime_files({})

    def test_first_runtime_trusts_exactly_what_it_signed(self):
        with tempfile.TemporaryDirectory() as root:
            runtime, system = Path(root) / 'runtime', Path(root) / 'system'
            hal = system / 'System/Library/Audio/Plug-Ins/HAL/AirPlayHalogen.driver'
            hal.mkdir(parents=True)
            (hal / 'Info.plist').write_bytes(b'hal')
            (system / 'System/Library/xpc').mkdir(parents=True)
            (system / 'System/Library/xpc/launchd.plist').write_bytes(b'stock')

            def services(files, added):
                added.add(bytes.fromhex('e' * 40))
                files.update({
                    'bin/marble-cellular': (0o755, SIGNED),
                    'bin/unixnu-wpa_supplicant': (0o755, SIGNED),
                    'etc/wifi/wpa_supplicant.conf': (0o644, b'ap_scan=1\n'),
                    'daemons/org.unixnu.wifi.supplicant.plist': (0o644, plistlib.dumps({'Label': 'org.unixnu.wifi.supplicant'})),
                    'wired-hal/MarbleHaptics.driver/MarbleHaptics': (0o755, SIGNED),
                })
                jobs = board_jobs()['LaunchDaemons']
                jobs['/System/Library/LaunchDaemons/org.unixnu.wifi.supplicant.plist'] = plistlib.loads(
                    files['daemons/org.unixnu.wifi.supplicant.plist'][1])
                files['xpc/launchd.plist'] = (0o644, plistlib.dumps({'LaunchDaemons': jobs}))

            def gpu(files, compiler, sign):
                files['addons/NativeAdrenoMetal.bundle/NativeAdrenoMetal'] = (0o755, SIGNED)
                return {'seed_sha256': 'seed', 'cdhash': 'a' * 40, 'phone_ui_cdhash': 'b' * 40,
                        'power_threads_cdhash': 'c' * 40, 'native_metal_commit': 'abc1234'}

            firmware = {f'firmware/ath11k/WCN6855/hw2.1/{name}': (0o644, b'fw')
                        for name in build.FIRMWARE}
            def stage_video(files):
                files[build.video.PREFIX + '/vpu20_4v.mbn'] = (0o644, b'vfw')
            with patch.object(build, 'runtime', runtime), patch.object(build, 'system', system), \
                    patch.object(build.video, 'stage', stage_video), \
                    patch.object(build, 'stock_launchd', return_value=stock_jobs()), \
                    patch.object(build, 'register_posters', return_value=['org.example.poster']), \
                    patch.object(build, 'board_services', services), \
                    patch.object(build, 'native_metal_bundle', gpu), \
                    patch.object(build, 'pinned_firmware', return_value=firmware), \
                    patch.object(build, 'install_wallpapers',
                                 lambda files, info: files.update(
                                     {'wp-local/DefaultWallpapers~iphone.plist': (0o644, b'wp')})), \
                    patch.object(build.runpy, 'run_path',
                                 return_value={'verified_cdhash': lambda path, sig: 'd' * 40}), \
                    patch.object(build, 'INPUTS', Path(root)), patch('marble_ssh.INPUTS', Path(root)), \
                    patch.object(build, 'APPLE_AUTH_STAGING', apple_auth_fixture(root)), \
                    patch.object(build, '_apple_auth_cdhash', side_effect=lambda p: APPLE_AUTH_HASHES[p.name]), \
                    patch.object(build.subprocess, 'run', side_effect=detached_signature) as run:
                build.runtime_source(Path('/compiler'))

            records = {row for (row,) in struct.iter_unpack('24s', (runtime / 'owner.trustcache').read_bytes()[24:])}
            self.assertEqual(records, {bytes.fromhex(value * 40) + bytes([2, 0, 0, 0]) for value in 'abcde5678'})
            report = json.loads((runtime / 'report.json').read_text())
            self.assertEqual(report['build'], '24C101')
            self.assertEqual(report['abi'], 'submit-manifest')
            self.assertTrue(report['cellular_voice'])
            self.assertEqual(report['trust_cache_sha256'], build.digest(runtime / 'owner.trustcache'))
            self.assertEqual(report['launchd_signature']['cdhash'], 'd' * 40)
            files = unpack_addon(runtime / 'runtime.gpuaddon')
            self.assertIn('wired-hal/AirPlayHalogen.driver/Info.plist', files)
            self.assertEqual(files[build.video.PREFIX + '/vpu20_4v.mbn'], (0o644, b'vfw'))
            cache = plistlib.loads(files['xpc/launchd.plist'][1])
            self.assertEqual({job['Label'] for job in cache['LaunchDaemons'].values()}
                             - {f'com.apple.{name}' for name in build.ANALYSIS_JOBS} - {'com.apple.assetsd'},
                             {'org.unixnu.marble.cellular', 'org.unixnu.wifi.supplicant',
                              'org.unixnu.anisetted', 'org.unixnu.nacd'})
            self.assertEqual(files['appleauth-lib/libunixnu_apple_auth_store.dylib'], (0o755, SIGNED))
            self.assertEqual(files['appleauth-lib/libunixnu-ldid.dylib'], (0o755, SIGNED))
            self.assertIn('bin/unixnu-anisetted', files)
            self.assertIn('bin/unixnu-nacd', files)
            self.assertEqual(run.call_args_list[0].args[0][0], 'plutil')
            self.assertEqual(files['xpc/launchd.plist.sig'][1], b'signature')


class UnsignedBinary(unittest.TestCase):
    def test_finish_refuses_an_unsigned_board_binary(self):
        info = {'launchd': {}, 'cellular': {'launchd': {}}}
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / 'launchd.plist').write_bytes(b'cache')
            with patch.object(build, 'runtime', Path(root)), patch.object(build, 'native_metal_bundle', return_value={}), \
                    patch.object(build, 'launchd_cache', return_value={'cdhash': 'd' * 40}), \
                    self.assertRaisesRegex(ValueError, "Unsigned board binaries: .'bin/tool'"):
                build.runtime_finish({'bin/tool': (0o755, MACHO)}, info, None, False, set())


class BoardServices(unittest.TestCase):
    def test_services_are_signed_before_they_are_packed(self):
        with tempfile.TemporaryDirectory() as root:
            def agent(out):
                (out / 'marble-cellular').write_bytes(MACHO)
                return out / 'marble-cellular'

            def supplicant(component, out):
                for key in ('bin/unixnu-wpa_supplicant', 'etc/wifi/wpa_supplicant.conf',
                            'daemons/org.unixnu.wifi.supplicant.plist'):
                    (out / key).parent.mkdir(parents=True, exist_ok=True)
                    (out / key).write_bytes(plistlib.dumps({'Label': 'org.unixnu.wifi.supplicant'}))

                return out / 'bin/unixnu-wpa_supplicant'

            def driver(hal, ios, mac):
                (hal / 'MarbleHaptics.driver').mkdir()
                (hal / 'MarbleHaptics.driver/MarbleHaptics').write_bytes(SIGNED)
                (hal / 'MarbleHaptics.driver/Info.plist').write_bytes((ios / 'a').name.encode())
                return '3' * 40

            def sign(target, identifier):
                target.write_bytes(SIGNED)
                self.assertEqual(identifier, 'org.unixnu.marble.cellular')
                return '1' * 40

            files, added = {}, set()
            with patch.object(build, 'runtime', Path(root)), patch.object(build, 'build_agent', agent), \
                    patch.object(build, 'build_supplicant', supplicant), \
                    patch.object(build.subprocess, 'check_output', return_value='/sdk\n'), \
                    patch.object(build, 'build_driver', driver), patch.object(build, '_signer', return_value=sign), \
                    patch.object(build, 'sign_supplicant', return_value='2' * 40):
                build.board_services(files, added)
            self.assertEqual(files['wired-hal/MarbleHaptics.driver/MarbleHaptics'], (0o755, SIGNED))
            self.assertEqual(files['bin/marble-cellular'], (0o755, SIGNED))
            self.assertEqual(added, {bytes.fromhex(value * 40) for value in '123'})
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
                'bin/marble-cellular': (0o755, SIGNED),
                'bin/unixnu-wpa_supplicant': (0o755, SIGNED),
                'daemons/org.unixnu.wifi.supplicant.plist': (0o644, b'job'),
                'haptics-hal/MarbleHaptics.driver/MarbleHaptics': (0o755, SIGNED),
                'wp-local/DefaultWallpapers~iphone.plist': (0o644, b'wp'),
                'xpc/launchd.plist': (0o644, plistlib.dumps(board_jobs())),
                'addons/NativeAdrenoMetal.bundle/Info.plist': (0o644, b'info'),
                **{f'firmware/ath11k/WCN6855/hw2.1/{name}': (0o644, b'fw') for name in build.FIRMWARE},
                build.video.PREFIX + '/vpu20_4v.mbn': (0o644, b'vfw'),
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
                files['addons/NativeAdrenoMetal.bundle/NativeAdrenoMetal'] = (0o755, SIGNED)
                return {'seed_sha256': 'seed', 'cdhash': 'a' * 40, 'phone_ui_cdhash': 'b' * 40,
                        'power_threads_cdhash': 'c' * 40, 'native_metal_commit': 'abc1234'}

            manifest = {'files': {'vpu20_4v.mbn': {'sha256': hashlib.sha256(b'vfw').hexdigest()}}}
            stage_video = build.video.stage
            with patch.object(build, 'base', base), patch.object(build, 'runtime', runtime), \
                    patch.object(build.video, 'stage',
                                 lambda files: stage_video(files, Path(root) / 'video', manifest)), \
                    patch.object(build, 'system', system), \
                    patch.object(build, 'stock_launchd', return_value=stock_jobs()), \
                    patch.object(build, 'register_posters', return_value=[]), \
                    patch.object(build, 'native_metal_bundle', gpu), \
                    patch.object(build, 'resign_addon_binaries', return_value=(set(), set())), \
                    patch.object(build, 'install_wallpapers', lambda files, info: None), \
                    patch.object(build.runpy, 'run_path',
                                 return_value={'verified_cdhash': lambda path, sig: 'd' * 40}), \
                    patch('marble_ssh.INPUTS', Path(root)), \
                    patch.object(build, 'APPLE_AUTH_STAGING', apple_auth_fixture(root)), \
                    patch.object(build, '_apple_auth_cdhash', side_effect=lambda p: APPLE_AUTH_HASHES[p.name]), \
                    patch.object(build.subprocess, 'run', side_effect=detached_signature):
                build.runtime_build(Path('/compiler'))

            records = {row[:20] for (row,) in struct.iter_unpack(
                '24s', (runtime / 'owner.trustcache').read_bytes()[24:])}
            self.assertFalse(records & {bytes.fromhex(value) for value in old})
            self.assertEqual(records, {bytes.fromhex(value) for value in
                                       ('a' * 40, 'b' * 40, 'c' * 40, 'd' * 40,
                                        '5' * 40, '6' * 40, '7' * 40, '8' * 40)})
            files = unpack_addon(runtime / 'runtime.gpuaddon')
            self.assertIn('appleauth-lib/libunixnu_apple_auth_store.dylib', files)
            self.assertIn('appleauth-lib/libunixnu-ldid.dylib', files)
            cache = plistlib.loads(files['xpc/launchd.plist'][1])
            labels = {job['Label'] for job in cache['LaunchDaemons'].values()}
            self.assertTrue({'org.unixnu.anisetted', 'org.unixnu.nacd'} <= labels)
            report = json.loads((runtime / 'report.json').read_text())
            self.assertEqual(report['cdhash'], 'a' * 40)
            self.assertEqual(report['launchd_signature']['cdhash'], 'd' * 40)
            self.assertEqual(report['cellular']['signature']['cdhash'], 'd' * 40)


class ResignAddonHal(unittest.TestCase):
    def test_resign_rebuilds_wired_hal_driver_and_updates_seal_files(self):
        import subprocess
        with tempfile.TemporaryDirectory() as root:
            runtime = Path(root)
            old_cdh = '9' * 40
            new_cdh = '4' * 40

            def fake_codesign(cmd, **kwargs):
                if '--display' in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout='',
                        stderr=f'Identifier=org.unixnu.marble.haptics\nPage size=16384\nCDHash={old_cdh}\n')
                raise AssertionError(f'unexpected subprocess call: {cmd}')

            def fake_build_driver(tmp, ios, mac):
                bundle = tmp / 'MarbleHaptics.driver'
                (bundle / '_CodeSignature').mkdir(parents=True)
                (bundle / 'MarbleHaptics').write_bytes(SIGNED + b'-new')
                (bundle / 'Info.plist').write_bytes(b'new-info')
                (bundle / '_CodeSignature/CodeResources').write_bytes(b'new-seal')
                return new_cdh

            files = {
                'wired-hal/MarbleHaptics.driver/MarbleHaptics': (0o755, SIGNED),
                'wired-hal/MarbleHaptics.driver/Info.plist': (0o644, b'old-info'),
                'wired-hal/MarbleHaptics.driver/_CodeSignature/CodeResources': (0o644, b'old-seal'),
            }
            with patch.object(build, 'runtime', runtime), \
                    patch.object(build, 'build_driver', fake_build_driver), \
                    patch.object(build.subprocess, 'check_output', return_value='/sdk\n'), \
                    patch.object(build.subprocess, 'run', side_effect=fake_codesign):
                retired, added = build.resign_addon_binaries(files, {}, 16384)

            self.assertEqual(retired, {bytes.fromhex(old_cdh)})
            self.assertEqual(added, {bytes.fromhex(new_cdh)})
            self.assertEqual(files['wired-hal/MarbleHaptics.driver/MarbleHaptics'], (0o755, SIGNED + b'-new'))
            self.assertEqual(files['wired-hal/MarbleHaptics.driver/Info.plist'], (0o644, b'new-info'))
            self.assertEqual(files['wired-hal/MarbleHaptics.driver/_CodeSignature/CodeResources'], (0o644, b'new-seal'))




class MetalBundle(unittest.TestCase):
    def test_bundle_records_each_signed_identity(self):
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
                info = build.native_metal_bundle(files, compiler, lambda target, identifier: identifier)
            self.assertEqual((info['cdhash'], info['phone_ui_cdhash'], info['power_threads_cdhash']),
                             ('org.blu-sharky.NativeAdrenoMetal', 'org.unixnu.marble.phone-ui',
                              'org.unixnu.marble.power-threads'))
            self.assertIn('addons/NativeAdrenoMetal.bundle/NativeAdrenoMetal', files)
            self.assertEqual(files['addons/NativeAdrenoMetal.publish'], (0o644, b'1\n'))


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
