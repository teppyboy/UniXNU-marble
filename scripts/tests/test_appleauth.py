"""Host checks for the operator-authorized AppleAuthStore integration."""
import hashlib
import inspect
import json
import plistlib
import re
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import apple_auth_daemons as daemons
import apple_auth_store as store
import build_device as build
import replay_marble

ROOT = Path(__file__).resolve().parents[2]
PIN = '5dcd67fc9cec7cc8d71fd520f40c898de4a4c53d'
HEX40 = re.compile(r'^[0-9a-f]{40}$')


def find_manifest(prefixes):
    """Locate a build manifest without walking large output trees."""
    roots = [
        ROOT / 'outputs/UniXNU_marble/build/first-boot/appleauth-impl',
        ROOT / 'outputs/UniXNU_marble/build',
    ]
    candidates = []
    for root in roots:
        for prefix in prefixes:
            candidates.extend(root.glob(prefix + '/manifest.json'))
            candidates.extend(root.glob(prefix + '/*/manifest.json'))
    return next((path for path in sorted(candidates) if path.is_file()), None)


def check_binary_component(test, entry):
    test.assertIn('path', entry)
    test.assertRegex(entry['cdhash'], HEX40)
    test.assertRegex(entry['sha256'], re.compile(r'^[0-9a-f]{64}$'))
    test.assertTrue(entry['identifier'])


class AppleAuthStoreBuild(unittest.TestCase):
    def test_pinned_commit(self):
        self.assertEqual(store.PIN, PIN)
        self.assertTrue(callable(store.build))
        self.assertEqual(len(inspect.signature(store.build).parameters), 1)

    def test_manifest_schema(self):
        manifest_path = find_manifest(['compat', 'appleauth-store', 'apple_auth_store'])
        if manifest_path is None:
            self.skipTest('apple_auth_store build artifacts absent (manifest.json not found)')
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual(manifest.get('pin'), PIN)
        components = manifest['components']
        for name in ('libunixnu_apple_auth_store.dylib', 'libunixnu-ldid.dylib', 'unixnu-anisetted'):
            check_binary_component(self, components[name])
        self.assertIn('sha256', components['org.unixnu.anisetted.plist'])


class AppleAuthDaemonsBuild(unittest.TestCase):
    def test_pinned_commits(self):
        self.assertEqual(daemons.PIN['apple_auth_store'], PIN)
        self.assertEqual(daemons.PIN['unicorn'], '2.1.1')
        self.assertTrue(callable(daemons.build))

    def test_manifest_schema(self):
        manifest_path = find_manifest(['daemons', 'appleauth-daemons', 'apple_auth_daemons'])
        if manifest_path is None:
            self.skipTest('apple_auth_daemons build artifacts absent (manifest.json not found)')
        manifest = json.loads(manifest_path.read_text())
        self.assertEqual(manifest['pin']['apple_auth_store'], PIN)
        components = manifest['components']
        check_binary_component(self, components['unixnu-nacd'])
        if 'unixnu-sapd' in components:
            check_binary_component(self, components['unixnu-sapd'])
        else:
            self.assertIn('unixnu-sapd', manifest.get('blockers', {}))
        for name in ('org.unixnu.nacd.plist', 'org.unixnu.sapd.plist'):
            self.assertIn('sha256', components[name])


class BuildDeviceIntegration(unittest.TestCase):
    APPLEAUTH_KEYS = (
        'appleauth-lib/libunixnu_apple_auth_store.dylib',
        'appleauth-lib/libunixnu-ldid.dylib',
        'bin/unixnu-anisetted',
        'bin/unixnu-nacd',
        'bin/unixnu-sapd',
        'daemons/org.unixnu.anisetted.plist',
        'daemons/org.unixnu.nacd.plist',
        'daemons/org.unixnu.sapd.plist',
    )

    def complete_files(self):
        files: dict[str, tuple[int, bytes]] = dict.fromkeys(self.APPLEAUTH_KEYS, (0o755, b'x'))
        files.update({
            'bin/marble-cellular': (0o755, b'x'),
            'bin/unixnu-wpa_supplicant': (0o755, b'x'),
            'daemons/org.unixnu.wifi.supplicant.plist': (0o644, b'x'),
            'wired-hal/MarbleHaptics.driver/MarbleHaptics': (0o755, b'x'),
            'wp-local/DefaultWallpapers~iphone.plist': (0o644, b'x'),
            build.video.PREFIX + '/vpu20_4v.mbn': (0o644, b'x'),
        })
        files.update({f'firmware/ath11k/WCN6855/hw2.1/{name}': (0o644, b'x')
                      for name in build.FIRMWARE})
        return files

    def test_require_runtime_files_carries_appleauth(self):
        files = self.complete_files()
        build.require_runtime_files(files)
        core = ('appleauth-lib/libunixnu_apple_auth_store.dylib',
                'appleauth-lib/libunixnu-ldid.dylib', 'bin/unixnu-anisetted',
                'bin/unixnu-nacd', 'daemons/org.unixnu.anisetted.plist',
                'daemons/org.unixnu.nacd.plist')
        for key in core:
            missing = dict(files)
            del missing[key]
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'Missing board services'):
                build.require_runtime_files(missing)
        for key in ('bin/unixnu-sapd', 'daemons/org.unixnu.sapd.plist'):
            missing = dict(files)
            del missing[key]
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'Missing board services'):
                build.require_runtime_files(missing)
        optional = {key: value for key, value in files.items() if 'sapd' not in key}
        build.require_runtime_files(optional)

    def test_trust_records_include_appleauth_cdhashes(self):
        info = {'power_threads_cdhash': 'a' * 40, 'phone_ui_cdhash': 'b' * 40,
                'cdhash': 'c' * 40, 'launchd_signature': {'cdhash': 'd' * 40}}
        added = {bytes.fromhex(value * 40) for value in '1234'}
        records = build.trust_records(info, added)
        expected = {value + bytes([2, 0, 0, 0]) for value in added}
        self.assertTrue(expected <= records)

    def test_stage_apple_auth_layout_and_trust(self):
        with tempfile.TemporaryDirectory() as root:
            staging = Path(root)
            groups = {
                'compat': {
                    'libunixnu_apple_auth_store.dylib': ('org.unixnu.apple-auth-store', '1' * 40),
                    'libunixnu-ldid.dylib': ('org.unixnu.ldid', '5' * 40),
                    'unixnu-anisetted': ('org.unixnu.anisetted', '2' * 40),
                    'org.unixnu.anisetted.plist': (None, None),
                },
                'daemons': {
                    'unixnu-nacd': ('org.unixnu.nacd', '3' * 40),
                    'unixnu-sapd': ('org.unixnu.sapd', '4' * 40),
                    'org.unixnu.nacd.plist': (None, None),
                    'org.unixnu.sapd.plist': (None, None),
                },
            }
            for group, entries in groups.items():
                folder = staging / group
                folder.mkdir()
                components = {}
                for name, (identifier, cdhash) in entries.items():
                    path = folder / name
                    data = (plistlib.dumps({'Label': name.removesuffix('.plist')})
                            if name.endswith('.plist') else b'\xcf\xfa\xed\xfe')
                    path.write_bytes(data)
                    entry = {'path': name, 'sha256': hashlib.sha256(data).hexdigest()}
                    if identifier:
                        entry.update(cdhash=cdhash, identifier=identifier)
                    components[name] = entry
                (folder / 'manifest.json').write_text(json.dumps({'components': components}))
            files, added = {}, set()
            expected_hashes = {
                'libunixnu_apple_auth_store.dylib': '1' * 40,
                'libunixnu-ldid.dylib': '5' * 40,
                'unixnu-anisetted': '2' * 40,
                'unixnu-nacd': '3' * 40,
                'unixnu-sapd': '4' * 40,
            }
            with patch.object(build, 'APPLE_AUTH_STAGING', staging), \
                 patch.object(build, '_apple_auth_cdhash', side_effect=lambda p: expected_hashes[p.name]):
                build.stage_apple_auth(files, added)
            # Negative checks: absolute path, escaping relative path, and CDHash mismatch must fail.
            bad_abs = staging / 'compat/manifest.json'
            abs_doc = json.loads(bad_abs.read_text())
            abs_doc['components']['libunixnu-ldid.dylib']['path'] = str(staging / 'compat/libunixnu-ldid.dylib')
            bad_abs.write_text(json.dumps(abs_doc))
            with patch.object(build, 'APPLE_AUTH_STAGING', staging), \
                 self.assertRaisesRegex(ValueError, 'must be relative'):
                build.stage_apple_auth({}, set())
            abs_doc['components']['libunixnu-ldid.dylib']['path'] = '../daemons/unixnu-nacd'
            bad_abs.write_text(json.dumps(abs_doc))
            with patch.object(build, 'APPLE_AUTH_STAGING', staging), \
                 self.assertRaisesRegex(ValueError, 'escapes staging folder'):
                build.stage_apple_auth({}, set())
            abs_doc['components']['libunixnu-ldid.dylib']['path'] = 'libunixnu-ldid.dylib'
            abs_doc['components']['libunixnu-ldid.dylib']['cdhash'] = 'f' * 40
            bad_abs.write_text(json.dumps(abs_doc))
            with patch.object(build, 'APPLE_AUTH_STAGING', staging), \
                 patch.object(build, '_apple_auth_cdhash', side_effect=lambda p: expected_hashes[p.name]), \
                 self.assertRaisesRegex(ValueError, 'CDHash mismatch'):
                build.stage_apple_auth({}, set())
        self.assertEqual(set(files), set(self.APPLEAUTH_KEYS))
        self.assertEqual(added, {bytes.fromhex(value * 40) for value in '12345'})
        for key in ('appleauth-lib/libunixnu_apple_auth_store.dylib',
                    'appleauth-lib/libunixnu-ldid.dylib', 'bin/unixnu-anisetted',
                    'bin/unixnu-nacd', 'bin/unixnu-sapd'):
            self.assertEqual(files[key][0], 0o755)
        for key in ('daemons/org.unixnu.anisetted.plist', 'daemons/org.unixnu.nacd.plist',
                    'daemons/org.unixnu.sapd.plist'):
            self.assertEqual(files[key][0], 0o644)

    def test_launchd_merges_appleauth_jobs(self):
        labels = ('org.unixnu.anisetted', 'org.unixnu.nacd', 'org.unixnu.sapd')
        jobs = {f'/System/Library/LaunchDaemons/org.unixnu.{name}.plist': {'Label': f'org.unixnu.{name}'}
                for name in ('marble.cellular', 'wifi.supplicant')}
        files: dict[str, tuple[int, bytes]] = {
            'xpc/launchd.plist': (0o644, plistlib.dumps({'LaunchDaemons': jobs})),
            'daemons/org.unixnu.wifi.supplicant.plist':
                (0o644, plistlib.dumps({'Label': 'org.unixnu.wifi.supplicant'})),
        }
        for label in labels:
            files[f'daemons/{label}.plist'] = (0o644, plistlib.dumps({'Label': label}))

        def sign_detached(command, **kwargs):
            if '--detached' in command:
                Path(command[command.index('--detached') + 1]).write_bytes(b'signature')

        labels_stock = build.ANALYSIS_JOBS | {'com.apple.assetsd'}
        stock = {'LaunchDaemons': {f'/System/Library/LaunchDaemons/{name}.plist': {'Label': name}
                                   for name in labels_stock}}
        with tempfile.TemporaryDirectory() as root, \
                patch.object(build, 'runtime', Path(root)), \
                patch.object(build, 'stock_launchd', return_value=stock), \
                patch.object(build, 'register_posters', return_value=[]), \
                patch('marble_ssh.install_ssh', lambda files, cache, added: None), \
                patch.object(build.runpy, 'run_path',
                             return_value={'verified_cdhash': lambda path, sig: 'e' * 40}), \
                patch.object(build.subprocess, 'run', side_effect=sign_detached):
            build.launchd_cache(files, {}, False, set())
        cache = plistlib.loads(files['xpc/launchd.plist'][1])
        merged = {job['Label'] for job in cache['LaunchDaemons'].values()}
        self.assertTrue(set(labels) <= merged, merged)


class KernelPatchChecks(unittest.TestCase):
    def test_inject_patch_in_series(self):
        names = [Path(path).name for path in replay_marble.startup_patches()]
        self.assertIn('apple-auth-store-inject.patch', names)
        patch = ROOT / 'patches/xnu-12377/apple-auth-store-inject.patch'
        self.assertTrue(patch.is_file())
        text = patch.read_text()
        for needle in ('libunixnu_apple_auth_store.dylib', 'ios-auth-compat', 'ios-store-compat',
                       'in_sys_path', '"/System/"', '"/usr/"', '"/Applications/"', '"/.jbroot-"'):
            self.assertIn(needle, text)

    def test_fairplay_pager_patch(self):
        patch = ROOT / 'patches/xnu-12377/fairplay-pager.patch'
        self.assertTrue(patch.is_file())
        text = patch.read_text()
        self.assertIn('bsd/kern/FairPlayPager.c', text)
        self.assertIn('bsd/conf/files', text)
        self.assertIn('unixnu_fairplay_pager_init', text)
        self.assertIn('cdevsw_add(', text)
        self.assertIn('cdevsw_add(-24, &unixnu_fp_cdevsw)', text)
        self.assertIsNone(re.search(r'cdevsw_add\s*\(\s*-(?!24\b)\d+', text), 'unexpected negative cdevsw slot')
        self.assertIn('unixnu-fp-pager', text)
        self.assertIn('unixnu_fp_pager', text)
        default_off = re.search(r'unixnu_fp_pager[^\n;]*,\s*0\s*\)', text)
        parsed_default = re.search(r'unixnu_fp_pager\s*=\s*0\b', text)
        self.assertTrue(default_off or parsed_default, 'boot arg must default off')


class BoardConfig(unittest.TestCase):
    def test_boot_args_and_disabled_jobs(self):
        board = tomllib.loads((ROOT / 'board.toml').read_text())
        args = board['payload']['kernel_args']
        for expected in ('ios-auth-compat=1', 'ios-store-compat=1', 'unixnu-fp-pager=1'):
            self.assertIn(expected, args)
        disabled = next(arg for arg in args if arg.startswith('sheng-disable-jobs='))
        jobs = disabled.split('=', 1)[1].split(',')
        self.assertIn('com.apple.fairplayd.H2', jobs)

    def test_metal_mounts_appleauth_overlay(self):
        text = (ROOT / 'package/MarbleMetal.c').read_text()
        self.assertIn('/private/var/ngpu/appleauth-lib', text)
        self.assertIn('/usr/lib/libunixnu_apple_auth_store.dylib', text)
        self.assertIn('/usr/lib/libunixnu-ldid.dylib', text)
        start = text.index('/private/var/ngpu/appleauth-lib')
        block = text[max(0, start - 400):start + 800]
        self.assertRegex(block, r'native_gpu_addon_mount(_flags)?\(')
        self.assertRegex(block, r'MNT_UNION|native_gpu_addon_mount\(')
        self.assertIn('"/usr/lib"', block)
        self.assertNotIn('bluetooth != 1', block)
        self.assertNotIn('appsync != 1', block)
        for existing in ('/private/var/ngpu/bluetooth-lib', '/private/var/ngpu/appsync/lib'):
            self.assertIn(existing, text)


if __name__ == '__main__':
    unittest.main()
