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
                       'in_sys_path', '"/System/"', '"/usr/"', '"/Applications/"', '"/.jbroot-"',
                       'csvnode_get_blob(imgp->ip_vp', 'csblob_get_platform_binary(exec_blob)',
                       'want_lib != NULL && platform_binary'):
            self.assertIn(needle, text)
        self.assertGreaterEqual(text.count('csblob_get_platform_binary('), 3)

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
        self.assertIn('unixnu-fp-pager=1', args)
        # Both compat flags default to 1 inside apple-auth-store-inject.patch.
        self.assertNotIn('ios-auth-compat=1', args)
        self.assertNotIn('ios-store-compat=1', args)
        inject_patch = (ROOT / 'patches/xnu-12377/apple-auth-store-inject.patch').read_text()
        self.assertGreaterEqual(len(re.findall(r'^\+\s*int v = 1;$', inject_patch, re.M)), 2)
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
        # ldid must be fail-closed and the shared bin/xpc overlays must not
        # depend on marble-wifi-service when auth compatibility is enabled.
        self.assertIn('if (auth_status) return auth_status;', text)
        self.assertIn('if (ldid_status) return ldid_status;', text)
        self.assertIn('if (wifi_service || auth_compat) {', text)
        self.assertIn('/private/var/ngpu/bin', text)
        self.assertIn('/private/var/ngpu/xpc', text)


class AppleAuthSecurityPatches(unittest.TestCase):
    ANISETTED_FIXTURE = """static void
fuxi_set_socket_flags(int fd)
{
    if (fd < 0) return;
    (void)fcntl(fd, F_SETFD, FD_CLOEXEC);
#ifdef SO_NOSIGPIPE
    int one = 1;
    (void)setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
#endif
}
        if (fuxi_ani_path_is_endpoint(path, "/v1/fairplay/import")) {
            if (strcmp(method, "POST") != 0 || req_body.empty()) {
        std::string method = req_line.substr(0, sp1);
        std::string path_str = req_line.substr(sp1 + 1u, sp2 - sp1 - 1u);
        const char *path = path_str.c_str();

        size_t content_len = 0u;
    sa.sin_family = AF_INET;
    sa.sin_port = htons(FUXI_ENROLL_PORT);
    sa.sin_addr.s_addr = htonl(INADDR_ANY);
        os_log_error(g_log, "unixnu-anisetted: usb_debug enroll bind(0.0.0.0:%u) failed errno=%d",
                     (unsigned)FUXI_ENROLL_PORT, errno);
    os_log_error(g_log, "unixnu-anisetted: usb_debug FairPlay enrollment listener active on 0.0.0.0:%u",
                 (unsigned)FUXI_ENROLL_PORT);
    if (fuxi_is_usb_debug_boot()) {
        pthread_t etid;
        pthread_attr_t eattr;
        pthread_attr_init(&eattr);
        pthread_attr_setdetachstate(&eattr, PTHREAD_CREATE_DETACHED);
        (void)pthread_create(&etid, &eattr, fuxi_enroll_server_thread, NULL);
        pthread_attr_destroy(&eattr);
    }
            int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0755);
            (void)fchmod(fd, 0755);
            char *argv_c[] = { (char *)(FUXI_ENROLL_DIR "/e2e_arm64e_wait"), NULL };
    return strstr(bootargs, "unixnu-enroll-debug=1") != NULL;
"""

    NACD_FIXTURE = """      if (strcmp(argv[i], "--port") == 0 && i + 1 < argc) {
        port = static_cast<uint16_t>(atoi(argv[++i]));
      } else if (strcmp(argv[i], "--state-dir") == 0 && i + 1 < argc) {
  std::string os_version = "24A446";
  std::string os_version = "24A446";
      else if (name == "kern.osproductversion") answer = "27.0.1";
        @"BuildVersion" : @"26A434",
        @"ProductVersion" : @"27.0.1",
  std::string image_cache_path() const { return state_dir_ + "/AppleAccount_26A434"; }
  std::string apsd_cache_path() const { return state_dir_ + "/apsd_26A434"; }
      @"signer": @"unixnu-nacd (Unicorn ARM64 W^X + macOS 26A434 NAC & Zero-VM APNs)",
    logf("APNS   extracting macOS 27.0.1 (26A434) apsd via HTTP Range...");
        logf("APNS   cached verified apsd_26A434 (%zu B sha256=%.16s dl=%.2fMB reqs=%llu in %lldms)",
        logf("WARN   verified apsd_26A434 (%zu B) but cache write failed (errno=%d)",
    logf("FETCH  extracting macOS 27.0.1 (26A434) AppleAccount via HTTP Range...");
        logf("FETCH  cached verified AppleAccount_26A434 (%zu B sha256=%.16s dl=%.2fMB reqs=%llu in %lldms)",
        logf("WARN   verified AppleAccount_26A434 (%zu B) but failed to cache (errno=%d)",
      if (err_out) *err_out = "AppleAccount_26A434 unavailable";
"""

    SAPD_FIXTURE = r"""#include "../anisetted/anisetted_http.h"
static NSString *const kSapUserAgent = @"AppStore/3.0 iOS/27.0.1 model/iPhone18,3 hwp/t8150 build/24A446 (6; dt:370) AMS/1";
    std::string serial = "FUXI24A4460001";
    char buf[512];
    snprintf(buf, sizeof(buf),
             "{\"ok\":true,\"sap_available\":%s,\"engine_loaded\":%s,\"sap_ready\":%s,"
             "\"signed\":%llu,\"handshakes\":%llu,"
             "\"nac_available\":%s,\"nac_engine_loaded\":%s,\"nac_ready\":%s,"
             "\"nac_signed\":%llu,\"nac_handshakes\":%llu}",
             sap_avail ? "true" : "false",
             sap_loaded ? "true" : "false",
             sap_ready ? "true" : "false",
             (unsigned long long)sap_signed,
             (unsigned long long)sap_hs,
             nac_avail ? "true" : "false",
             nac_loaded ? "true" : "false",
             nac_ready ? "true" : "false",
             (unsigned long long)nac_signed,
             (unsigned long long)nac_hs);
            bool nac_ok = g_nac.aoskit_available();
            bool mescal_ok = g_sap.libs_available();
            char buf[192];
            int n = snprintf(buf, sizeof(buf),
                             "{\"status\":\"%s\",\"engine\":\"fuxi-sapd-nac\",\"aoskit\":%s,\"mescal\":%s}",
                             nac_ok ? "ok" : "unavailable",
                             nac_ok ? "true" : "false",
                             mescal_ok ? "true" : "false");
    os_log_error(g_log, "unixnu-sapd: listening on 127.0.0.1:%u lib_dir=%{public}s fallback=%{public}s nac=%d sap=%d",
                 (unsigned)port, g_sap.eng.lib_dir.c_str(), g_sap.eng.fallback_lib_dir.c_str(),
                 g_nac.aoskit_available() ? 1 : 0, g_sap.libs_available() ? 1 : 0);
"""

    def test_anisetted_patch_hardens_enroll_and_import(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'anisetted.mm'
            src.write_text(self.ANISETTED_FIXTURE)
            out = store.patch_anisetted_source(src, root / 'patched.mm')
            text = out.read_text()
            bad = root / 'bad.mm'
            bad.write_text('not the expected source')
            with self.assertRaises(SystemExit):
                store.patch_anisetted_source(bad, root / 'bad_out.mm')
        self.assertIn('fuxi_write_token_file', text)
        self.assertIn('fuxi_query_token', text)
        self.assertIn('fuxi_token_matches', text)
        self.assertIn('arc4random_buf(raw, sizeof(raw))', text)
        self.assertIn('O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600', text)
        self.assertEqual(text.count('root_token_required'), 2)
        self.assertIn('/private/var/db/unixnu-auth/.fairplay-import.token', text)
        self.assertIn('FUXI_ENROLL_DIR ".token"', text)
        self.assertIn('sa.sin_addr.s_addr = htonl(INADDR_LOOPBACK);', text)
        self.assertNotIn('INADDR_ANY', text)
        self.assertNotIn('0.0.0.0', text)
        self.assertIn('O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644', text)
        self.assertIn('(void)fchmod(fd, 0644);', text)
        self.assertIn('chmod(FUXI_ENROLL_DIR "/e2e_arm64e_wait", 0755)', text)
        self.assertIn('enroll_payload_missing', text)
        self.assertIn('unixnu-enroll-debug=1', text)

    def test_anisetted_sap_and_local_guard_patch(self):
        self.assertIn('src/sap/certificate.cpp', store.APPLE_AUTH_CORE_SOURCES)
        self.assertIn('src/sap/session.cpp', store.APPLE_AUTH_CORE_SOURCES)
        fixture = """struct AnisetteState {
    case 400: return "Bad Request";
static NSData *
https_apple_request(NSString *method, NSString *urlStr, NSDictionary<NSString *, NSString *> *hdrs,
                    NSData *body, long *statusOut)
{
    if (statusOut) *statusOut = 0;
    NSURL *u = [NSURL URLWithString:urlStr];
    NSString *host = u.host;
    if (!u || !host.length) return nil;
    NSString *lh = host.lowercaseString;
    if (![lh hasSuffix:@".apple.com"] && ![lh isEqualToString:@"apple.com"]) {
        os_log_error(g_log, "unixnu-anisetted: REFUSE non-apple host %{public}@", host);
        return nil;
    }
    NSData *res = https_apple_ipv4(method, u, hdrs, body, statusOut);
    if (res != nil) return res;
    if (g_stop) return nil;
    return https_apple_nsurlsession(method, u, hdrs, body, statusOut);
}
static bool
recv_http_request(int cfd, std::string &method_out, std::string &path_out,
    size_t content_len = 0u;
    if (!fuxi_ani_parse_content_length((const char *)raw.data(), hdr_end, &content_len, &err_status_out)) {
                send_http_json(cfd, err_st, http_reason(err_st),
                               err_st == 413 ? "{\\"error\\":\\"payload_too_large\\"}" : "{\\"error\\":\\"bad_request\\"}");
static FairPlayAutoEnroll g_fpenroll;
            if (sig.empty()) {
                if (absinthe_forward_http("POST", "/mescal-sign", req_body.data(), req_body.size(),
                                          3000, 15, true, sig, &err)) {
                    src = "relay";
                }
            }
        std::string ver = json_escape(apple_auth::version() ? apple_auth::version() : "unknown");
        char buf[640];
        snprintf(buf, sizeof(buf),
                 "\\"gsa_hits\\":%llu,\\"store_hits\\":%llu,\\"kbsync_hits\\":%llu,"
                 (unsigned long long)gh, (unsigned long long)sh, (unsigned long long)kh,
"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'anisetted.mm'
            src.write_text(fixture)
            out = store.patch_anisetted_sap_and_guard(src, root / 'out.mm')
            text = out.read_text()
            self.assertIn('case 403: return "Forbidden";', text)
            self.assertIn('marble_local_client_request_ok', text)
            self.assertIn('sec-fetch-site', text)
            self.assertIn('apple_auth::SapSession', text)
            self.assertIn('apple_auth::SapPlatform::macos', text)
            self.assertIn('apple-auth-sap', text)
            self.assertIn('\\"sap_ready\\":%s', text)
            self.assertIn('\\"sap_last_error\\":\\"%s\\"', text)
            self.assertIn('char sap_err[96];', text)
            self.assertIn('marble_apple_https_host_ok', text)
            self.assertIn('mzstatic.com', text)
            self.assertIn('set_error_locked("cert"', text)
            self.assertIn('set_error_locked("setup_exception")', text)
            self.assertNotIn('memrchr', text)

    def test_compat_mescal_fallback_patch(self):
        fixture = '''static NSData *
rw_sapd_sign(NSData *data)
{
\tif (t_in_sapd_sign > 0 || data == nil || ![data isKindOfClass:[NSData class]] ||
\t    data.length == 0 || data.length > 4 * 1024 * 1024) {
\t\treturn nil;
\t}
\tif (rw_is_main_thread()) {
\t\treturn nil;
\t}
\tif (rw_cb_is_open(&g_sapd_cb_mu, &g_sapd_cb) || !rw_sapd_probe_ready()) {
\t\treturn nil;
\t}
\tt_in_sapd_sign++;
\tlong status = 0;
\tint conn_err = 0;
\tNSData *body = rw_loopback_http_request(8099u, "/sign", @"POST",
\t    @{ @"Content-Type": @"application/octet-stream" }, data,
\t    250, 8000, 65536u, &status, &conn_err);
\tt_in_sapd_sign--;
\tif (status > 0) {
\t\trw_cb_ok(&g_sapd_cb_mu, &g_sapd_cb);
\t\t__atomic_store_n(&g_sapd_alive_until_ms, rw_monotonic_ms() + 5000LL, __ATOMIC_RELEASE);
\t} else {
\t\tint64_t base_ms = 3000LL, max_ms = 30000LL;
\t\trw_sapd_backoff_bounds_ms(conn_err, &base_ms, &max_ms);
\t\trw_cb_fail(&g_sapd_cb_mu, &g_sapd_cb, base_ms, max_ms);
\t\tif (conn_err != 0) {
\t\t\trw_cb_fail(&g_sapd_port_mu, &g_sapd_port_cb, base_ms, max_ms);
\t\t\t__atomic_store_n(&g_sapd_alive_until_ms, 0LL, __ATOMIC_RELEASE);
\t\t}
\t}
\treturn (status == 200 && body.length > 0) ? body : nil;
}
'''
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'compat.mm'
            p.write_text(fixture, encoding='utf-8')
            store._patch_compat_mescal_fallback(p)
            text = p.read_text(encoding='utf-8')
            self.assertIn('rw_loopback_http_request(6969u, "/mescal-sign"', text)
            self.assertIn('g_mescal_cb_mu', text)
            self.assertIn('if (status == 200 && body.length > 0)', text)

    def test_compat_music_http3_patch(self):
        fixture = (
            '\tif (host != nil && ([host containsString:@"amp-api"] || '
            '[host containsString:@"mzstatic.com"])) {\n'
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'compat.mm'
            p.write_text(fixture, encoding='utf-8')
            store._patch_compat_music_http3(p)
            text = p.read_text(encoding='utf-8')
            self.assertIn('music.apple.com', text)
            self.assertIn('itunes.apple.com', text)
            self.assertIn('apps.apple.com', text)

    def test_compat_music_store_role_and_session_http3_patch(self):
        policy = (
            'rw_proc_is_fp_guard_only(const char *proc) {\n'
            '\t\t"absd",\n\t\t"Music",\n\t\t"musicd",\n\t\t"atc",\n}\n'
            'rw_proc_is_store_proc(const char *proc) {\n'
            '\t\t"itunesstored",\n}\n'
        )
        compat = (
            'static void (*orig_mreq_setURL)(id, SEL, NSURL *);\n'
            'static void install_store_hooks(void) {\n'
            '\tstatic bool done_req = false;\n'
            '\tif (!done_req) {\n'
            '\t\tif (rw_hook_method("NSMutableURLRequest", "initWithURL:cachePolicy:timeoutInterval:", false,\n'
            '\t\t        (IMP)hook_mreq_initURL, (IMP *)&orig_mreq_initURL)) {\n'
            '\t\t\trw_hook_method("NSMutableURLRequest", "setURL:", false,\n'
            '\t\t\t    (IMP)hook_mreq_setURL, (IMP *)&orig_mreq_setURL);\n'
            '\t\t\tdone_req = true;\n'
            '\t\t\t__atomic_store_n(&g_store_req_done, 1, __ATOMIC_RELEASE);\n'
            '\t\t}\n'
            '\t}\n'
            '}\n'
        )
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / 'compat_policy.h'
            hp.write_text(policy, encoding='utf-8')
            hp_out = Path(td) / 'out_policy.h'
            store._patch_compat_music_store_role(hp, hp_out)
            pt = hp_out.read_text(encoding='utf-8')
            fp_block, store_block = pt.split('rw_proc_is_store_proc')
            self.assertNotIn('"Music"', fp_block)
            self.assertNotIn('"musicd"', fp_block)
            self.assertIn('"Music"', store_block)
            self.assertIn('"musicd"', store_block)
            cp = Path(td) / 'compat.mm'
            cp.write_text(compat, encoding='utf-8')
            store._patch_compat_store_session_http3(cp)
            ct = cp.read_text(encoding='utf-8')
            self.assertIn('hook_store_cfg_default', ct)
            self.assertIn('hook_store_cfg_ephemeral', ct)
            self.assertIn('set_allowsHTTP3:', ct)

    def test_nacd_patch_port_and_identity(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'nacd.mm'
            src.write_text(self.NACD_FIXTURE)
            text = daemons.patch_nacd_source(src, root / 'patched.mm').read_text()
        self.assertNotIn('atoi(', text)
        self.assertIn('strtoul(port_arg, &port_end, 10)', text)
        self.assertIn('parsed == 0 || parsed > 65535', text)
        self.assertIn("return 2;", text)
        self.assertIn('std::string os_version = UNIXNU_IOS_BUILD;', text)
        self.assertIn('answer = UNIXNU_IOS_VERSION;', text)
        self.assertIn('@UNIXNU_NAC_MACOS_BUILD', text)
        self.assertIn('@UNIXNU_NAC_MACOS_VERSION', text)
        self.assertNotIn('24A446', text)
        self.assertNotIn('26A434', text)
        self.assertNotIn('"27.0.1"', text)
        self.assertIn('UNIXNU_NAC_MACOS_BUILD', text)

    def test_sapd_patch_identity_and_optional_engine_reporting(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'sapd.mm'
            src.write_text(self.SAPD_FIXTURE)
            text = daemons.patch_sapd_source(src, root / 'patched.mm').read_text()
        self.assertIn('#include "anisetted_http.h"', text)
        self.assertIn('UNIXNU_IOS_VERSION', text)
        self.assertIn('UNIXNU_IOS_BUILD', text)
        self.assertNotIn('24A446', text)
        self.assertNotIn('27.0.1', text)
        self.assertIn('bool stub = !(sap_avail && nac_avail);', text)
        self.assertIn('bool stub = !(nac_ok && mescal_ok);', text)
        self.assertIn('optional_engines_not_staged', text)
        self.assertIn('running as stub', text)
        self.assertIn('\\"stub\\":%s', text)

    def test_sapd_entitlements_include_sandbox_bypass_keys(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / 'entitlements.plist'
            src.write_bytes(plistlib.dumps({
                'com.apple.private.security.no-container': True,
                'com.apple.security.cs.allow-jit': True,
                'com.apple.security.cs.allow-unsigned-executable-memory': True,
                'dynamic-codesigning': True,
            }))
            out = daemons.patch_sapd_entitlements(src, root / 'patched.plist')
            data = plistlib.loads(out.read_bytes())
        for key in ('com.apple.private.security.no-container',
                    'com.apple.private.security.no-sandbox',
                    'platform-application',
                    'com.apple.security.cs.allow-jit',
                    'com.apple.security.cs.allow-unsigned-executable-memory',
                    'dynamic-codesigning'):
            self.assertIs(data.get(key), True, key)

    def test_identity_from_profiles_and_compile_defines(self):
        version, build = daemons.system_identity()
        system = json.loads((ROOT / 'profiles/system.json').read_text())
        self.assertEqual((version, build), (system['version'], system['build']))
        flags = daemons.identity_defines(version, build, '27.0.1', '26A434')
        self.assertIn(f'-DUNIXNU_IOS_VERSION="{version}"', flags)
        self.assertIn(f'-DUNIXNU_IOS_BUILD="{build}"', flags)
        self.assertIn('-DUNIXNU_NAC_MACOS_VERSION="27.0.1"', flags)
        self.assertIn('-DUNIXNU_NAC_MACOS_BUILD="26A434"', flags)

    def test_manifest_reports_optional_sapd_engines(self):
        built = daemons.manifest_features({'unixnu-sapd': {}})
        self.assertTrue(built['sapd']['built'])
        self.assertFalse(built['sapd']['engines_staged'])
        self.assertIn('503', built['sapd']['engines_reason'])
        blocked = daemons.manifest_features({})
        self.assertFalse(blocked['sapd']['built'])

    def test_patches_apply_to_pinned_source_when_present(self):
        clone = ROOT / store.LOCAL_CLONE
        if not (clone / 'anisetted/unixnu_anisetted.mm').is_file():
            self.skipTest('pinned AppleAuthStore clone absent')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            anisetted = store.patch_anisetted_source(
                clone / 'anisetted/unixnu_anisetted.mm', root / 'anisetted.mm'
            ).read_text()
            nacd = daemons.patch_nacd_source(
                clone / 'nacd/redwood_nacd.mm', root / 'nacd.mm'
            ).read_text()
            sapd = daemons.patch_sapd_source(
                clone / 'sapd/unixnu_sapd.mm', root / 'sapd.mm'
            ).read_text()
            entitlements = plistlib.loads(daemons.patch_sapd_entitlements(
                clone / 'sapd/entitlements.plist', root / 'entitlements.plist'
            ).read_bytes())
        self.assertIn('fuxi_token_matches', anisetted)
        self.assertIn('root_token_required', anisetted)
        self.assertIn('htonl(INADDR_LOOPBACK)', anisetted)
        self.assertIn('strtoul(port_arg, &port_end, 10)', nacd)
        self.assertIn('UNIXNU_IOS_BUILD', nacd)
        self.assertIn('optional_engines_not_staged', sapd)
        self.assertIs(entitlements.get('platform-application'), True)
        self.assertIs(entitlements.get('com.apple.private.security.no-sandbox'), True)


if __name__ == '__main__':
    unittest.main()
