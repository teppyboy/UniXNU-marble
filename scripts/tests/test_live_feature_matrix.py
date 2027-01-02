"""Offline unit tests for the live feature verification harness (mock device)."""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import live_feature_matrix as lfm  # noqa: E402


def happy_telemetry():
    diag = [0] * 55
    diag[0] = 7          # opens
    diag[9] = 4530       # calls
    diag[54] = 0         # forced_unmaps
    audio = [0] * 64
    audio[0] = lfm.AUDIO_OUTPUT_STARTED
    audio[1] = 0
    audio[30] = 12
    audio[48] = 1
    mics = [0] * 48
    mics[0] = 1
    haptics = [0] * 32
    haptics[0] = 1
    haptics[1] = 1
    wifi = [0] * 24
    wifi[0] = 7
    wifi[1] = 0
    link = [0] * 10
    link[0] = 1
    bt = [0] * 32
    bt[0] = 2
    bt[14] = 7
    modem = [0] * 16
    modem[0] = 12
    modem[9] = 5
    modem[10] = 5
    radio = [0] * 32
    radio[0:8] = [5, 5, 0, 5, -1, -1, 0, 0]
    ssc = [0] * 16
    ssc[1] = 5
    ssc[11] = ssc[12] = ssc[13] = 31
    pickup = [0] * 8
    pickup[0] = 1
    video = [0] * 24
    video[0] = 6
    video[3] = 10
    sleep = [0] * 32
    sleep[0] = 3
    sleep[1] = 2
    sleep[2] = 2
    battery = [4, 100, 4180, -200, 3600, 51, 16, 497, 0, 16, 1, 3658, 5000, 1275, 131072, 0]
    return {
        'native_adreno_metal_diag': diag,
        'native_adreno_submit_rejection_count': [0],
        'marble_gpu_irq': [100, 0, 0, 100, 0, 0, 0, 0],
        'marble_display_snapshot_state': [1, 0, 1, 0],
        'marble_scanout_snapshot_state': [0, 0, 0, 0],
        'marble_wb_snapshot_state': [1, 0, 0, 0],
        'marble_vrr_diag': [120, 3, 0, 100, 0, 0, 0, 120],
        'marble_vrr_publish': [120, 3, 0, 0],
        'marble_backlight_stats': [3, 5, 800, 0, 10, 800, 0, 1],
        'marble_panel_mode_state': [0] * 12,
        'marble_touch_retry_stats': [0] * 8,
        'marble_audio_stats': audio,
        'native_xigua_input_mics': mics,
        'marble_haptics_runtime_stats': haptics,
        'native_marble_wifi_stats': wifi,
        'native_marble_wifi_link_stats': link,
        'native_bluetooth_stats': bt,
        'native_modem_stats': modem,
        'native_radio_status': radio,
        'native_ssc_stats': ssc,
        'marble_pickup_stats': pickup,
        'native_slpi_stats': [0] * 16,
        'native_adsp_stats': [0] * 16,
        'native_video_stats': video,
        'native_vtpv_stats': [1, 1, 0, 0],
        'marble_system_sleep': sleep,
        'marble_system_sleep_wait': [0] * 8,
        'marble_thermal_now': [50000, 52000, 48000, 45000, 46000],
        'marble_cpu_thermal_safety_diag': [0] * 8,
        'native_battery_stats': battery,
        'native_charger_stats': [1, 1, 1, 500000, 500000, 5000000, 500000, 1, 3,
                                 2000000, 2000000, 1, 0, 0, 0, 0],
        'native_charger_auth_stats': [0] * 8,
        'marble_charge_source_stats_v2': [0] * 20,
    }


class MockDevice:
    def __init__(self):
        self.telemetry_data = happy_telemetry()
        self.snapshot_responses = [{'nonblack': 512, 'display': [1, 0, 1, 0],
                                    'ring': [0, 0, 0, 0], 'wb': [1, 0, 0, 0]}]
        self.inputs = []
        self.sleeps = []
        self.screenshot_requests = 0
        self.ssh_responses = {}
        self.http_responses = {}
        self.ssh_calls = []
        self.log = ''
        self.wake_attempts = 4

    def telemetry(self):
        return copy.deepcopy(self.telemetry_data)

    def snapshot(self):
        self.screenshot_requests += 1
        response = (self.snapshot_responses.pop(0) if len(self.snapshot_responses) > 1
                    else self.snapshot_responses[0])
        self.telemetry_data['marble_display_snapshot_state'] = response['display']
        self.telemetry_data['marble_scanout_snapshot_state'] = response['ring']
        self.telemetry_data['marble_wb_snapshot_state'] = response['wb']
        return {'width': 1080, 'height': 2400, 'nonblack': response['nonblack'],
                'png': b'\x89PNG\r\n\x1a\nmock'}

    def ui_input(self, operation, x=0, y=0):
        self.inputs.append((operation, x, y))

    def sleep(self, seconds):
        self.sleeps.append(seconds)

    def ssh(self, command, timeout=30.0):
        self.ssh_calls.append(command)
        for key, response in self.ssh_responses.items():
            if key in command:
                return response
        return {'rc': 1, 'out': f'unexpected ssh command: {command}'}

    def http_get(self, port, path='/'):
        response = self.http_responses.get((port, path))
        if response is None:
            raise lfm.HttpProbeError(f'no mock response for {port}{path}')
        if isinstance(response, Exception):
            raise response
        return response

    def kernel_log(self):
        return self.log


def happy_ssh_responses():
    return {
        'echo marble-ssh-ok': {'rc': 0, 'out': 'marble-ssh-ok\n'},
        'ps -axo pid,comm': {'rc': 0, 'out': '  1 /sbin/launchd\n 400 /System/Library/Frameworks/'
                                                 'WebKit.framework/XPCServices/com.apple.WebKit.Networking.xpc/com.apple.WebKit.Networking\n'},
        "stat -c '%s %A'": {'rc': 0, 'out': '2048 -rw-------\n'},
        'ls -l /dev/unixnu_fp': {'rc': 0, 'out': 'crw------- 1 root wheel 0 Jan 1 00:00 /dev/unixnu_fp\n'
                                                  'enabled=1 pages_decrypted=0 hit_attach=0\n'},
        'UniXNUAppSync.dylib': {'rc': 0, 'out': '-rwxr-xr-x 1 root wheel 100 /usr/lib/UniXNUAppSync.dylib\n'
                                                 '-rwxr-xr-x 1 root wheel 100 /usr/libexec/unixnu-appinst\n'
                                                 '-rwxr-xr-x 1 root wheel 100 /System/Library/PrivateFrameworks/'
                                                 'MobileInstallation.framework/XPCServices/com.apple.MobileInstallationHelperService.xpc/'
                                                 'UniXNUAppSync.runtime\n'
                                                 '-rwxr-xr-x 1 root wheel 100 /System/Library/CoreServices/'
                                                 'SpringBoard.app/UniXNUAppSync.runtime\n'
                                                 'usage: unixnu-appinst [BUNDLE_ID] FILE.ipa\n'},
        'detect-probe': {'rc': 1, 'out': 'PROBE path.bundle PASS hidden\n'
                                          'PROBE csops.self FAIL platform-bit-set\n'
                                          'PROBE_SUMMARY pass=16 fail=1 mode=hidden\n'},
        'probe.log': {'rc': 0, 'out': 'pid=32 name=SpringBoard images=12\n'
                                      'image=/usr/lib/libroothide.dylib\n'
                                      'image=/usr/lib/libellekit.dylib\n'},
    }


def happy_http_responses():
    return {
        (6969, '/health'): {'status': 200, 'body': '{"status":"ok","provisioned":true,"store_provisioned":true}'},
        (6969, '/v1/fairplay/import'): {'status': 403, 'body': '{"error":"root_token_required"}'},
        (19836, '/health'): {'status': 200, 'body': '{"ok":true,"apns_ready":true,"apns_days_remaining":364}'},
        (8099, '/health'): {'status': 200, 'body': '{"ok":true,"stub":true,"reason":"optional_engines_not_staged"}'},
        (16970, '/'): lfm.ConnectionRefused('errno=61'),
    }


def make_device():
    device = MockDevice()
    device.ssh_responses = happy_ssh_responses()
    device.http_responses = happy_http_responses()
    device.log = '[ 65.0]: MarbleGPU: ready\n'
    return device


class LiveFeatureMatrixTests(unittest.TestCase):
    def run_matrix(self, device, screenshots=False):
        with tempfile.TemporaryDirectory() as td:
            matrix = lfm.FeatureMatrix(device, Path(td), take_screenshots=screenshots)
            return {result.feature: result for result in matrix.run()}

    def test_full_matrix_happy_path(self):
        device = make_device()
        results = self.run_matrix(device)
        failed = {name: result.status for name, result in results.items() if result.status != lfm.PASS}
        self.assertEqual(failed, {})
        self.assertEqual(len(results), 25)
        self.assertEqual(results['gpu'].evidence['forced_unmaps'], 0)
        self.assertEqual(results['gpu'].evidence['submit_rejections'], 0)
        self.assertEqual(results['power_thermal'].evidence['power_w'], -0.836)
        self.assertEqual(results['xpcproxy_4e00'].evidence['xpcproxy_4e00'], 0)
        self.assertIn('write_completions', results['speaker'].evidence)
        self.assertIn('write_submitted', results['speaker'].evidence)
        self.assertIn('zero_fill_periods', results['speaker'].evidence)
        self.assertEqual(results['speaker'].evidence['write_status'], 0)

    def test_panel_parked_auto_wake_retries_side_button(self):
        device = make_device()
        device.snapshot_responses = [
            {'nonblack': 0, 'display': [1, 0, 0, 0], 'ring': [3, 0, 0, 0], 'wb': [1, 0, 1, 0]},
            {'nonblack': 512, 'display': [2, 0, 1, 0], 'ring': [3, 0, 0, 0], 'wb': [2, 1, 0, 0]},
        ]
        results = self.run_matrix(device)
        self.assertEqual(results['display_wb2'].status, lfm.PASS)
        self.assertTrue(results['display_wb2'].evidence['panel_woken'])
        self.assertEqual(device.inputs[0], (5, 2, 1))
        self.assertEqual(len(results['display_wb2'].evidence['attempts']), 2)

    def test_panel_stays_parked_is_blocked(self):
        device = make_device()
        device.snapshot_responses = [
            {'nonblack': 0, 'display': [1, 0, 0, 0], 'ring': [3, 0, 0, 0], 'wb': [1, 0, 1, 0]},
        ]
        results = self.run_matrix(device)
        self.assertEqual(results['display_wb2'].status, lfm.blocked('PANEL_PARKED'))
        self.assertEqual(len(device.inputs), device.snapshot_responses and 4 or 0)
        self.assertEqual(device.inputs[0], (5, 2, 1))
        self.assertEqual(device.inputs[1], (1, 540, 1200))

    def test_valid_but_black_frame_fails(self):
        device = make_device()
        device.snapshot_responses = [
            {'nonblack': 0, 'display': [2, 0, 1, 0], 'ring': [0, 0, 0, 0], 'wb': [2, 1, 0, 0]},
        ]
        results = self.run_matrix(device)
        self.assertEqual(results['display_wb2'].status, lfm.FAIL)
        self.assertEqual(results['display_wb2'].evidence['reason'], 'black frame')

    def test_bluetooth_disabled_is_blocked(self):
        device = make_device()
        device.telemetry_data['native_bluetooth_stats'] = [0] * 32
        results = self.run_matrix(device)
        self.assertEqual(results['bluetooth'].status, lfm.blocked('BLUETOOTH_DISABLED'))
        self.assertEqual(results['bluetooth'].evidence['state'], 0)

    def test_gpu_forced_unmap_and_rejection_fail(self):
        device = make_device()
        device.telemetry_data['native_adreno_metal_diag'][54] = 1
        results = self.run_matrix(device)
        self.assertEqual(results['gpu'].status, lfm.FAIL)
        self.assertEqual(results['gpu'].evidence['forced_unmaps'], 1)
        device = make_device()
        device.telemetry_data['native_adreno_submit_rejection_count'] = [2]
        results = self.run_matrix(device)
        self.assertEqual(results['gpu'].status, lfm.FAIL)
        self.assertEqual(results['gpu'].evidence['submit_rejections'], 2)

    def test_ssh_unavailable_blocks_only_userland_checks(self):
        device = make_device()

        def no_ssh(command, timeout=30.0):
            raise lfm.SshUnavailable('no --ssh-ip configured')

        def no_http(port, path='/'):
            raise lfm.SshUnavailable('no --ssh-ip configured')

        device.ssh = no_ssh
        device.http_get = no_http
        results = self.run_matrix(device)
        self.assertEqual(results['gpu'].status, lfm.PASS)
        for name in ('lan_ssh', 'webkit', 'apns_identity', 'fairplay_pager',
                     'appsync', 'roothide', 'anisetted', 'nacd', 'sapd', 'port_16970'):
            self.assertEqual(results[name].status, lfm.blocked('NO_SSH'), name)

    def test_port_16970_refused_passes_and_open_port_fails(self):
        device = make_device()
        self.assertEqual(self.run_matrix(device)['port_16970'].status, lfm.PASS)
        device = make_device()
        device.http_responses[(16970, '/')] = {'status': 200, 'body': 'ok'}
        self.assertEqual(self.run_matrix(device)['port_16970'].status, lfm.FAIL)

    def test_roothide_probe_allows_only_csops_self_failure(self):
        device = make_device()
        self.assertEqual(self.run_matrix(device)['roothide'].status, lfm.PASS)
        device = make_device()
        device.ssh_responses['detect-probe'] = {
            'rc': 1,
            'out': 'PROBE path.bundle FAIL leaked\nPROBE csops.self FAIL platform-bit-set\n'
                   'PROBE_SUMMARY pass=15 fail=2 mode=hidden\n',
        }
        self.assertEqual(self.run_matrix(device)['roothide'].status, lfm.FAIL)
        device = make_device()
        device.ssh_responses['probe.log'] = {'rc': 1, 'out': 'tail: No such file or directory\n'}
        self.assertEqual(self.run_matrix(device)['roothide'].status,
                         lfm.blocked('TWEAK_PROBE_LOG_MISSING'))

    def test_roothide_requires_dlopen_evidence(self):
        device = make_device()
        device.ssh_responses['probe.log'] = {'rc': 0, 'out': 'pid=32 name=SpringBoard images=4\n'}
        results = self.run_matrix(device)
        self.assertEqual(results['roothide'].status, lfm.FAIL)

    def test_xpcproxy_threshold_and_log_count(self):
        device = make_device()
        device.log = ''.join(f'[ 1.0]: MarbleUI: xpcproxy[{index}] exit namespace=0 code=4e00 pc=1\n'
                             for index in range(6))
        results = self.run_matrix(device)
        self.assertEqual(results['xpcproxy_4e00'].status, lfm.PASS)
        self.assertEqual(results['xpcproxy_4e00'].evidence['xpcproxy_4e00'], 6)
        device.log += ''.join(f'[ 2.0]: MarbleUI: xpcproxy[{index}] exit namespace=0 code=4e00 pc=1\n'
                              for index in range(5))
        self.assertEqual(self.run_matrix(device)['xpcproxy_4e00'].status, lfm.FAIL)

    def test_thermal_over_90c_fails_power_check(self):
        device = make_device()
        device.telemetry_data['marble_thermal_now'] = [91000, 50000, 50000, 50000, 50000]
        results = self.run_matrix(device)
        self.assertEqual(results['power_thermal'].status, lfm.FAIL)
        self.assertEqual(results['power_thermal'].evidence['peak_c'], 91.0)

    def test_no_sleep_cycle_is_blocked(self):
        device = make_device()
        device.telemetry_data['marble_system_sleep'] = [1] + [0] * 31
        results = self.run_matrix(device)
        self.assertEqual(results['sleep_wake'].status, lfm.blocked('NO_SLEEP_CYCLE'))

    def test_missing_telemetry_blocks_dependent_feature(self):
        device = make_device()
        del device.telemetry_data['marble_vrr_diag']
        results = self.run_matrix(device)
        self.assertEqual(results['vrr_brightness'].status, lfm.blocked('TELEMETRY_MISSING'))
        self.assertEqual(results['vrr_brightness'].evidence['missing'], ['marble_vrr_diag'])

    def test_bl_final_normalization_and_vrr_wake_resample(self):
        device = make_device()
        bl = device.telemetry_data.pop('marble_backlight_stats')
        device.telemetry_data['bl_final'] = {'backlight_stats': bl + [0] * 8}
        device.telemetry_data['marble_vrr_diag'] = device.telemetry_data['marble_vrr_diag'] + [22, 0, 22, 1]
        # Start parked; first wake input brings panel_on to 1.
        device.telemetry_data['bl_final']['backlight_stats'][7] = 0
        orig_ui_input = device.ui_input

        def wake_input(operation, x=0, y=0):
            orig_ui_input(operation, x, y)
            device.telemetry_data['bl_final']['backlight_stats'][7] = 1

        device.ui_input = wake_input
        results = self.run_matrix(device)
        self.assertEqual(results['vrr_brightness'].status, lfm.PASS)
        self.assertTrue(results['vrr_brightness'].evidence['panel_woken'])
        self.assertEqual(results['vrr_brightness'].evidence['backlight_panel_on'], 1)
        self.assertEqual(device.inputs[0], (5, 2, 1))

    def test_screenshot_writes_png_when_enabled(self):
        device = make_device()
        with tempfile.TemporaryDirectory() as td:
            matrix = lfm.FeatureMatrix(device, Path(td), take_screenshots=True)
            results = {result.feature: result for result in matrix.run()}
            path = Path(results['display_wb2'].evidence['path'])
            self.assertTrue(path.is_file())
            self.assertTrue(path.read_bytes().startswith(b'\x89PNG\r\n\x1a\n'))
            report = json.dumps({'features': [{'feature': r.feature, 'status': r.status}
                                              for r in results.values()]})
            self.assertIn('"display_wb2"', report)

    def test_live_device_requires_ssh_for_userland(self):
        device = lfm.LiveDevice(Path('/nonexistent/kernel.macho'))
        with self.assertRaises(lfm.SshUnavailable):
            device.ssh('echo ok')
        with self.assertRaises(lfm.SshUnavailable):
            device.http_get(6969, '/health')

    def test_parse_probe_summary_and_format_report(self):
        self.assertEqual(lfm._parse_probe_summary('PROBE_SUMMARY pass=16 fail=1 mode=hidden'), (16, 1))
        self.assertIsNone(lfm._parse_probe_summary('no summary'))
        text = lfm.format_report([lfm.Result('gpu', lfm.PASS), lfm.Result('wifi', lfm.FAIL)])
        self.assertIn('gpu                  PASS', text)
        self.assertIn('wifi                 FAIL', text)

    def test_remote_http_probe_parsing_and_conn_err(self):
        device = lfm.LiveDevice(Path('/nonexistent/kernel.macho'),
                                ssh_ip='192.0.2.1',
                                http_probe_remote='/tmp/marble_http_bench')
        responses = [
            {'rc': 0, 'out': 'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n'
                             '{"ok":true}\n--- END 127.0.0.1:6969/health bytes=99 ---\n'},
            {'rc': 1, 'out': 'CONN_ERR 127.0.0.1:16970/\n'},
        ]
        device.ssh = lambda cmd, timeout=30.0: responses.pop(0)
        self.assertEqual(device.http_get(6969, '/health'),
                         {'status': 200, 'body': '{"ok":true}'})
        with self.assertRaises(lfm.ConnectionRefused):
            device.http_get(16970, '/')


if __name__ == '__main__':
    unittest.main()
