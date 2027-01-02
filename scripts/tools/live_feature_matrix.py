#!/usr/bin/env python3
"""Live on-device feature verification matrix for marble.

Given a booted device (RootStage USB + optional LAN SSH), exercise every
subsystem and record PASS / FAIL / BLOCKED_ON_<REASON> with concrete evidence.
The harness never mutates persistent state: screenshots, taps and probes only.
"""
from __future__ import annotations

import argparse
import http.client
import json
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, field
from pathlib import Path

PASS = 'PASS'
FAIL = 'FAIL'

# Kernel symbols and their (count, format) read from retained kernel memory.
# count is elements; format is a struct format character.
SYMBOL_SPECS: dict[str, tuple[int, str]] = {
    'marble_gpu_irq': (8, 'I'),
    'native_adreno_metal_diag': (55, 'I'),
    'native_adreno_submit_rejection_count': (1, 'I'),
    'marble_scanout_state': (17, 'Q'),
    'marble_scanout_idle_stats': (4, 'Q'),
    'marble_scanout_snapshot_state': (4, 'I'),
    'marble_wb_snapshot_state': (8, 'I'),
    'marble_wb_diag': (10, 'I'),
    'marble_display_snapshot_state': (4, 'I'),
    'marble_vrr_diag': (8, 'I'),
    'marble_vrr_publish': (4, 'I'),
    'marble_backlight_stats': (8, 'I'),
    'marble_touch_retry_stats': (8, 'Q'),
    'marble_thermal_now': (5, 'i'),
    'marble_cpu_thermal_safety_diag': (8, 'I'),
    'native_battery_stats': (16, 'i'),
    'native_charger_stats': (16, 'i'),
    'native_charger_auth_stats': (8, 'i'),
    'marble_charge_source_stats_v2': (20, 'I'),
    'marble_audio_stats': (64, 'I'),
    'marble_speaker_ioa2': (20, 'I'),
    'native_xigua_input_mics': (48, 'I'),
    'marble_haptics_stats': (64, 'I'),
    'marble_haptics_runtime_stats': (32, 'I'),
    'native_marble_wifi_stats': (24, 'I'),
    'native_marble_wifi_link_stats': (10, 'I'),
    'native_ssc_stats': (16, 'i'),
    'marble_pickup_stats': (8, 'I'),
    'native_slpi_stats': (16, 'i'),
    'native_modem_stats': (16, 'i'),
    'native_radio_status': (32, 'i'),
    'native_video_stats': (24, 'i'),
    'native_vtpv_stats': (4, 'i'),
    'native_bluetooth_stats': (32, 'Q'),
    'native_adsp_stats': (16, 'i'),
    'marble_system_sleep': (32, 'Q'),
    'marble_system_sleep_wait': (8, 'Q'),
    'marble_display_transfers': (1, 'I'),
    'native_legacy_direct': (14, 'I'),
    'marble_panel_mode_state': (12, 'I'),
    'marble_panel_dcs_state': (8, 'Q'),
}

# metal_diag field indices in NativeAdrenoPublish.cpp.
METAL_DIAG_FIELDS = (
    'opens', 'busy', 'bad', 'closes', 'reports', 'property_reads', 'foreign_opens',
    'foreign_type', 'name_reads', 'calls', 'last_selector', 'last_status', 'ext_entries',
    'ext_selector', 'ext_status', 'ext_in', 'ext_out', 'tunnel_calls', 'probes',
)
METAL_DIAG_FORCED_UNMAPS = 54
AUDIO_OUTPUT_STARTED = 16


@dataclass
class Result:
    feature: str
    status: str
    evidence: dict = field(default_factory=dict)


def blocked(reason: str) -> str:
    return f'BLOCKED_ON_{reason}'


class SshUnavailable(RuntimeError):
    pass


class ConnectionRefused(RuntimeError):
    pass


class HttpProbeError(RuntimeError):
    pass


class LiveDevice:
    """Real device adapter: RootStage USB for kernel state, SSH for userland."""

    def __init__(self, kernel: Path, *, ssh_ip: str | None = None, ssh_port: int = 2222,
                 ssh_user: str = 'root', ssh_key: Path | None = None,
                 output_dir: Path | None = None, wake_attempts: int = 4,
                 http_probe_remote: str | None = None,
                 sleep=time.sleep):
        self.kernel = Path(kernel)
        self.ssh_ip = ssh_ip
        self.ssh_port = ssh_port
        self.ssh_user = ssh_user
        self.ssh_key = Path(ssh_key) if ssh_key else None
        self.output_dir = Path(output_dir) if output_dir else Path('.')
        self.wake_attempts = wake_attempts
        self.http_probe_remote = http_probe_remote
        self.sleep = sleep
        self.channel = None
        self.ui = None
        self.symbols: dict[str, int] = {}
        self.memory = None

    # -- connection -----------------------------------------------------
    def connect(self) -> None:
        scripts = Path(__file__).resolve().parents[1]
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        from capture_resident import kernel_symbols
        from root_control import RootUsb
        from root_ui import RootUI, memory_for

        self.channel = RootUsb(timeout_ms=15000)
        if self.channel.command('getvar:phase') != 'kernel':
            raise RuntimeError('RootStage is not in the kernel phase')
        if self.channel.command('getvar:kernel-ready') != 'ready':
            raise RuntimeError('Resident kernel is not ready')
        self.symbols = kernel_symbols(self.kernel)
        self.memory = memory_for(self.channel, self.symbols)
        self.ui = RootUI(self.channel)

    def close(self) -> None:
        if self.channel is not None:
            self.channel.close()
            self.channel = None

    # -- kernel telemetry ----------------------------------------------
    def read_symbol(self, name: str) -> bytes | None:
        address = self.symbols.get('_' + name)
        if address is None or self.memory is None:
            return None
        count, fmt = SYMBOL_SPECS[name]
        size = count * struct.calcsize('<' + fmt)
        return self.memory.read(address, size)

    def telemetry(self) -> dict[str, list[int]]:
        result: dict[str, list[int]] = {}
        for name in SYMBOL_SPECS:
            raw = self.read_symbol(name)
            if raw is None:
                continue
            count, fmt = SYMBOL_SPECS[name]
            result[name] = list(struct.unpack('<' + fmt * count, raw))
        return result

    def kernel_log(self) -> str:
        scripts = Path(__file__).resolve().parents[1]
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        from capture_resident import read_message_buffer
        raw, _info, _panic, _ = read_message_buffer(self.memory, self.symbols)
        return raw.decode(errors='replace')

    # -- UI / display ---------------------------------------------------
    def ui_input(self, operation: int, x: int = 0, y: int = 0) -> None:
        self.ui.input(operation, x, y)
        self.ui.wait_idle()

    def snapshot(self) -> dict:
        """Request a kernel framebuffer snapshot and read the retained pixels."""
        self.ui_input(4)
        self.sleep(0.05)
        geometry = struct.unpack('<3I', self.memory.read(self.symbols['_marble_display_geometry'], 12))
        width, height, stride = geometry
        pixels = int.from_bytes(self.memory.read(self.symbols['_marble_display_pixels'], 8), 'little')
        if not pixels or not (0 < width <= 1080) or not (0 < height <= 2400) or stride < width * 4:
            raise RuntimeError(f'Invalid display geometry {width}x{height} stride={stride}')
        raw = self.memory.read(pixels, stride * height)
        nonblack = 0
        for row in range(0, height, max(1, height // 64)):
            line = raw[row * stride:row * stride + width * 4]
            for offset in range(0, len(line), 4 * 16):
                if line[offset] or line[offset + 1] or line[offset + 2]:
                    nonblack += 1
        rows = bytearray()
        for y in range(height):
            source = raw[y * stride:y * stride + width * 4]
            row = bytearray(width * 3)
            row[0::3], row[1::3], row[2::3] = source[2::4], source[1::4], source[0::4]
            rows.extend(b'\0' + row)
        png = b'\x89PNG\r\n\x1a\n' + _png_chunk(b'IHDR', struct.pack('>2I5B', width, height, 8, 2, 0, 0, 0))
        png += _png_chunk(b'IDAT', zlib.compress(bytes(rows))) + _png_chunk(b'IEND', b'')
        return {'width': width, 'height': height, 'nonblack': nonblack, 'png': png}

    # -- SSH / HTTP -----------------------------------------------------
    def ssh(self, command: str, timeout: float = 30.0) -> dict:
        if not self.ssh_ip:
            raise SshUnavailable('no --ssh-ip configured')
        cmd = ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=no',
               '-o', f'ConnectTimeout={int(timeout)}', '-p', str(self.ssh_port)]
        if self.ssh_key:
            cmd += ['-i', str(self.ssh_key)]
        cmd += [f'{self.ssh_user}@{self.ssh_ip}', command]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
            return {'rc': proc.returncode, 'out': proc.stdout + proc.stderr}
        except (OSError, subprocess.TimeoutExpired) as error:
            return {'rc': -1, 'out': f'{error}'}

    def _free_port(self) -> int:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            return sock.getsockname()[1]

    def http_get(self, port: int, path: str = '/', timeout: float = 8.0) -> dict:
        if not self.ssh_ip:
            raise SshUnavailable('no --ssh-ip configured')
        if self.http_probe_remote:
            res = self.ssh(f'{self.http_probe_remote} get 127.0.0.1 {port} {path}',
                           timeout=max(timeout + 4.0, 12.0))
            out = res['out']
            if 'CONN_ERR ' in out:
                raise ConnectionRefused(out.strip().splitlines()[-1])
            header_sep = '\r\n\r\n' if '\r\n\r\n' in out else '\n\n'
            if out.startswith('HTTP/') and header_sep in out:
                head, body = out.split(header_sep, 1)
                status_line = head.splitlines()[0]
                parts = status_line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    body = body.split('\n--- END ', 1)[0]
                    return {'status': int(parts[1]), 'body': body}
            raise HttpProbeError(f'unexpected device http probe output (rc={res["rc"]}): {out[:200]}')
        local = self._free_port()
        cmd = ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=no',
               '-o', 'ExitOnForwardFailure=yes', '-N', '-p', str(self.ssh_port),
               '-L', f'{local}:127.0.0.1:{port}']
        if self.ssh_key:
            cmd += ['-i', str(self.ssh_key)]
        cmd.append(f'{self.ssh_user}@{self.ssh_ip}')
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise HttpProbeError('ssh tunnel exited early')
                try:
                    with socket.create_connection(('127.0.0.1', local), timeout=0.2):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                raise HttpProbeError('ssh tunnel did not open')
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{local}{path}', timeout=timeout) as resp:
                    return {'status': resp.status, 'body': resp.read().decode(errors='replace')}
            except urllib.error.HTTPError as error:
                return {'status': error.code, 'body': error.read().decode(errors='replace')}
            except ConnectionRefusedError as error:
                raise ConnectionRefused(str(error)) from error
            except (ConnectionResetError, http.client.RemoteDisconnected) as error:
                err_txt = ''
                if proc.stderr is not None and proc.poll() is not None:
                    err_txt = proc.stderr.read().decode(errors='replace').strip()
                raise HttpProbeError(f'ssh tunnel reset (forwarding disabled?): {error} {err_txt}'.strip()) from error
            except urllib.error.URLError as error:
                reason = error.reason
                if isinstance(reason, ConnectionRefusedError):
                    raise ConnectionRefused(str(reason)) from reason
                raise HttpProbeError(str(error)) from error
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', zlib.crc32(kind + payload))


def _parse_probe_summary(text: str) -> tuple[int, int] | None:
    match = re.search(r'PROBE_SUMMARY pass=(\d+) fail=(\d+)', text)
    return (int(match.group(1)), int(match.group(2))) if match else None


def _normalize_telemetry(tel: dict) -> dict:
    tel = dict(tel)
    bl = tel.get('bl_final')
    if isinstance(bl, dict) and 'backlight_stats' in bl:
        tel.setdefault('marble_backlight_stats', list(bl['backlight_stats'][:8]))
    if 'marble_vrr_diag' in tel:
        tel['marble_vrr_diag'] = list(tel['marble_vrr_diag'][:8])
    return tel


class FeatureMatrix:
    def __init__(self, device, output_dir: Path, *, take_screenshots: bool = True):
        self.device = device
        self.output_dir = Path(output_dir)
        self.take_screenshots = take_screenshots
        self.telemetry: dict[str, list[int]] = {}
        self.results: list[Result] = []

    # -- helpers --------------------------------------------------------
    def tel(self, name: str) -> list[int] | None:
        return self.telemetry.get(name)

    def need(self, *names: str) -> Result | None:
        missing = [name for name in names if name not in self.telemetry]
        if missing:
            return Result('telemetry', blocked('TELEMETRY_MISSING'), {'missing': missing})
        return None

    def add(self, result: Result) -> Result:
        self.results.append(result)
        return result

    def run(self) -> list[Result]:
        self.telemetry = _normalize_telemetry(self.device.telemetry())
        checks = (
            self.check_gpu, self.check_display_wb2, self.check_vrr_brightness,
            self.check_touch, self.check_speaker, self.check_microphone,
            self.check_haptics, self.check_wifi, self.check_bluetooth,
            self.check_cellular, self.check_sensors_slpi, self.check_videotoolbox,
            self.check_webkit, self.check_sleep_wake, self.check_power_thermal,
            self.check_lan_ssh, self.check_anisetted, self.check_nacd,
            self.check_sapd, self.check_port_16970, self.check_apns_identity,
            self.check_fairplay_pager, self.check_appsync, self.check_roothide,
            self.check_xpcproxy,
        )
        for check in checks:
            try:
                self.add(check())
            except SshUnavailable as error:
                self.add(Result(check.__name__[6:], blocked('NO_SSH'), {'error': str(error)}))
            except Exception as error:  # noqa: BLE001 - report every feature failure as evidence
                self.add(Result(check.__name__[6:], FAIL, {'error': repr(error)}))
        return self.results

    # -- kernel telemetry checks ---------------------------------------
    def check_gpu(self) -> Result:
        missing = self.need('native_adreno_metal_diag', 'native_adreno_submit_rejection_count', 'marble_gpu_irq')
        if missing:
            return Result('gpu', missing.status, missing.evidence)
        diag = self.tel('native_adreno_metal_diag')
        evidence = {name: diag[index] for index, name in enumerate(METAL_DIAG_FIELDS)}
        evidence['forced_unmaps'] = diag[METAL_DIAG_FORCED_UNMAPS]
        evidence['submit_rejections'] = self.tel('native_adreno_submit_rejection_count')[0]
        evidence['gpu_irq'] = self.tel('marble_gpu_irq')
        ok = (evidence['opens'] >= 1 and evidence['calls'] > 0 and
              evidence['forced_unmaps'] == 0 and evidence['submit_rejections'] == 0 and
              evidence['gpu_irq'][0] > 0)
        return Result('gpu', PASS if ok else FAIL, evidence)

    def check_display_wb2(self) -> Result:
        missing = self.need('marble_display_snapshot_state', 'marble_scanout_snapshot_state',
                            'marble_wb_snapshot_state')
        if missing:
            return Result('display_wb2', missing.status, missing.evidence)
        attempts = []
        capture = None
        for attempt in range(1, self.device.wake_attempts + 1):
            capture = self.device.snapshot()
            state = self.device.telemetry()
            display = state.get('marble_display_snapshot_state', [0, 0, 0, 0])
            ring = state.get('marble_scanout_snapshot_state', [0, 0, 0, 0])
            wb = state.get('marble_wb_snapshot_state', [0, 0, 0, 0])
            attempts.append({'attempt': attempt, 'display': display, 'ring': ring, 'wb': wb,
                             'nonblack': capture['nonblack']})
            valid = display[2] == 1 or ring[0] == 0
            if valid and capture['nonblack'] > 0:
                path = self.output_dir / 'screen-feature-matrix.png'
                if self.take_screenshots:
                    self.output_dir.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(capture['png'])
                return Result('display_wb2', PASS, {
                    'path': str(path) if self.take_screenshots else None,
                    'width': capture['width'], 'height': capture['height'],
                    'nonblack': capture['nonblack'], 'attempts': attempts,
                    'panel_woken': attempt > 1,
                })
            # The panel auto-slept: pulse the side button, then tap as fallback.
            if attempt == 1:
                self.device.ui_input(5, 2, 1)
            else:
                self.device.ui_input(1, 540, 1200)
            self.device.sleep(1.0)
        last = attempts[-1] if attempts else {}
        if capture is not None and capture['nonblack'] == 0:
            display = last.get('display', [0, 0, 0, 0])
            ring = last.get('ring', [0, 0, 0, 0])
            valid = display[2] == 1 or ring[0] == 0
            if valid:
                return Result('display_wb2', FAIL, {'reason': 'black frame', 'attempts': attempts})
        return Result('display_wb2', blocked('PANEL_PARKED'), {'attempts': attempts, 'last': last})

    def check_vrr_brightness(self) -> Result:
        state = _normalize_telemetry(self.telemetry)
        missing = [name for name in ('marble_vrr_diag', 'marble_backlight_stats')
                   if name not in state]
        if missing:
            return Result('vrr_brightness', blocked('TELEMETRY_MISSING'), {'missing': missing})
        attempts = []
        for attempt in range(1, self.device.wake_attempts + 1):
            backlight = state.get('marble_backlight_stats', [0] * 8)
            attempts.append({'attempt': attempt, 'panel_on': backlight[7], 'writes': backlight[4]})
            if backlight[7] == 1:
                break
            if attempt == 1:
                self.device.ui_input(5, 2, 1)
            else:
                self.device.ui_input(1, 540, 1200)
            self.device.sleep(1.0)
            state = _normalize_telemetry(self.device.telemetry())
        else:
            return Result('vrr_brightness', blocked('PANEL_PARKED'), {'attempts': attempts})
        vrr = state['marble_vrr_diag']
        backlight = state['marble_backlight_stats']
        evidence = {'vrr_hz': vrr[0], 'vrr_switches': vrr[1], 'vrr_fails': vrr[4],
                    'vrr_last_error': vrr[5], 'backlight_status': backlight[6],
                    'backlight_panel_on': backlight[7], 'backlight_writes': backlight[4],
                    'panel_mode': state.get('marble_panel_mode_state'),
                    'panel_woken': len(attempts) > 1, 'attempts': attempts}
        ok = (vrr[0] in (60, 90, 120) and vrr[4] == 0 and backlight[7] == 1 and
              backlight[4] > 0)
        return Result('vrr_brightness', PASS if ok else FAIL, evidence)

    def check_touch(self) -> Result:
        missing = self.need('marble_touch_retry_stats')
        if missing:
            return Result('touch', missing.status, missing.evidence)
        stats = self.tel('marble_touch_retry_stats')
        evidence = {'header_retries': stats[0], 'payload_drops': stats[1], 'read_errors': stats[2],
                    'ack_errors': stats[3], 'frames': stats[4], 'invalid_events': stats[5],
                    'reconnects': stats[6], 'stops': stats[7]}
        ok = stats[6] == 0 and stats[7] == 0
        return Result('touch', PASS if ok else FAIL, evidence)

    def check_speaker(self) -> Result:
        missing = self.need('marble_audio_stats')
        if missing:
            return Result('speaker', missing.status, missing.evidence)
        audio = self.tel('marble_audio_stats')
        speaker = self.tel('marble_speaker_ioa2')
        evidence = {'stage': audio[0], 'error': audio[1], 'commands': audio[30],
                    'output_started': audio[48], 'output_stopped': audio[49],
                    'write_submitted': audio[50], 'write_completions': audio[51],
                    'zero_fill_periods': audio[52], 'write_status': audio[57],
                    'feed_calls': audio[54], 'feed_frames': audio[55],
                    'speaker_ioa2_latency_clamps': speaker[14] if speaker else None}
        ok = (audio[0] == AUDIO_OUTPUT_STARTED and audio[1] == 0 and
              audio[48] > 0 and audio[57] == 0)
        return Result('speaker', PASS if ok else FAIL, evidence)

    def check_microphone(self) -> Result:
        missing = self.need('native_xigua_input_mics', 'marble_audio_stats')
        if missing:
            return Result('microphone', missing.status, missing.evidence)
        mics = self.tel('native_xigua_input_mics')
        audio = self.tel('marble_audio_stats')
        evidence = {'mic_ready': mics[0], 'audio_stage': audio[0], 'mic_stats': mics[:8]}
        ok = mics[0] == 1 and audio[0] == AUDIO_OUTPUT_STARTED
        return Result('microphone', PASS if ok else FAIL, evidence)

    def check_haptics(self) -> Result:
        missing = self.need('marble_haptics_runtime_stats')
        if missing:
            return Result('haptics', missing.status, missing.evidence)
        runtime = self.tel('marble_haptics_runtime_stats')
        evidence = {'ready': runtime[0], 'opens': runtime[1], 'writes': runtime[2],
                    'frames': runtime[3], 'hardware_starts': runtime[7],
                    'last_error': runtime[10], 'peak_pcm': runtime[11]}
        ok = runtime[0] == 1 and runtime[1] >= 1 and runtime[10] == 0
        return Result('haptics', PASS if ok else FAIL, evidence)

    def check_wifi(self) -> Result:
        missing = self.need('native_marble_wifi_stats', 'native_marble_wifi_link_stats')
        if missing:
            return Result('wifi', missing.status, missing.evidence)
        stats = self.tel('native_marble_wifi_stats')
        link = self.tel('native_marble_wifi_link_stats')
        evidence = {'stage': stats[0], 'error': stats[1], 'power': stats[2],
                    'link_state': link[0], 'link_raw': link}
        ok = stats[0] > 0 and stats[1] == 0 and link[0] == 1
        return Result('wifi', PASS if ok else FAIL, evidence)

    def check_bluetooth(self) -> Result:
        missing = self.need('native_bluetooth_stats')
        if missing:
            return Result('bluetooth', missing.status, missing.evidence)
        stats = self.tel('native_bluetooth_stats')
        evidence = {'state': stats[0], 'error': stats[1], 'stage': stats[14],
                    'power': stats[20], 'tx_bytes': stats[3], 'rx_bytes': stats[4]}
        if stats[0] == 0 and stats[14] == 0:
            return Result('bluetooth', blocked('BLUETOOTH_DISABLED'), evidence)
        ok = stats[0] == 2 and stats[14] == 7 and stats[1] == 0
        return Result('bluetooth', PASS if ok else FAIL, evidence)

    def check_cellular(self) -> Result:
        missing = self.need('native_modem_stats', 'native_radio_status')
        if missing:
            return Result('cellular', missing.status, missing.evidence)
        modem = self.tel('native_modem_stats')
        radio = self.tel('native_radio_status')
        rows = [radio[index * 8:index * 8 + 8] for index in range(4)]
        evidence = {'modem_stage': modem[0], 'modem_error': modem[1],
                    'qrtr_rx': modem[9], 'qrtr_tx': modem[10],
                    'radio_rows': rows}
        ok = modem[0] >= 10 and modem[1] == 0
        return Result('cellular', PASS if ok else FAIL, evidence)

    def check_sensors_slpi(self) -> Result:
        missing = self.need('native_ssc_stats', 'marble_pickup_stats')
        if missing:
            return Result('sensors_slpi', missing.status, missing.evidence)
        ssc = self.tel('native_ssc_stats')
        pickup = self.tel('marble_pickup_stats')
        evidence = {'ssc': ssc, 'pickup': pickup,
                    'slpi': self.tel('native_slpi_stats'), 'adsp': self.tel('native_adsp_stats')}
        sensor_mask = (ssc[11] & 0xff) | ((ssc[12] & 0xff) << 8) | ((ssc[13] & 0xff) << 16)
        ok = ssc[1] > 0 and sensor_mask != 0 and pickup[0] in (0, 1)
        return Result('sensors_slpi', PASS if ok else FAIL, evidence)

    def check_videotoolbox(self) -> Result:
        missing = self.need('native_video_stats')
        if missing:
            return Result('videotoolbox', missing.status, missing.evidence)
        video = self.tel('native_video_stats')
        vtpv = self.tel('native_vtpv_stats') or [0, 0, 0, 0]
        evidence = {'stage': video[0], 'error': video[1], 'interrupts': video[3],
                    'suspends': video[8], 'resumes': video[9], 'firmware_load': video[10],
                    'vtpv_attach': vtpv[0], 'vtpv_grant': vtpv[1]}
        ok = video[0] >= 6 and video[1] == 0 and vtpv[0] == 1 and vtpv[1] == 1
        return Result('videotoolbox', PASS if ok else FAIL, evidence)

    def check_webkit(self) -> Result:
        result = self.device.ssh("ps -axo pid,comm | grep -E 'WebKit|Safari' | head -20")
        processes = [line.strip() for line in result['out'].splitlines()
                     if 'WebKit' in line or 'Safari' in line]
        evidence = {'rc': result['rc'], 'processes': processes, 'out': result['out'][:800]}
        if not processes:
            return Result('webkit', FAIL, evidence)
        return Result('webkit', PASS, evidence)

    def check_sleep_wake(self) -> Result:
        missing = self.need('marble_system_sleep')
        if missing:
            return Result('sleep_wake', missing.status, missing.evidence)
        sleep = self.tel('marble_system_sleep')
        evidence = {'state': sleep[0], 'entries': sleep[1], 'resumes': sleep[2],
                    'last_reason': sleep[3], 'park_timeouts': sleep[25],
                    'wfi_fallbacks': sleep[29], 'standby_successes': sleep[30],
                    'last_failure_mask': sleep[31]}
        if sleep[1] == 0:
            return Result('sleep_wake', blocked('NO_SLEEP_CYCLE'), evidence)
        ok = sleep[2] > 0 and sleep[25] == 0
        return Result('sleep_wake', PASS if ok else FAIL, evidence)

    def check_power_thermal(self) -> Result:
        missing = self.need('native_battery_stats', 'marble_thermal_now')
        if missing:
            return Result('power_thermal', missing.status, missing.evidence)
        battery = self.tel('native_battery_stats')
        thermal = self.tel('marble_thermal_now')
        charger = self.tel('native_charger_stats') or [0] * 16
        auth = self.tel('native_charger_auth_stats') or [0] * 8
        source = self.tel('marble_charge_source_stats_v2') or [0] * 20
        peak_mc = max(thermal)
        battery_mv, battery_ma = battery[2], battery[3]
        power_w = round(battery_mv * battery_ma / 1e6, 3)
        evidence = {'percent': battery[1], 'mv': battery_mv, 'ma': battery_ma,
                    'power_w': power_w, 'flags': battery[5], 'thermal_mC': thermal,
                    'peak_c': round(peak_mc / 1000.0, 1), 'charger': charger[:12],
                    'charger_auth': auth[:8], 'charge_source': source[:8],
                    'safety': self.tel('marble_cpu_thermal_safety_diag')}
        valid = battery_mv > 3000 and 0 <= battery[1] <= 100
        cool = peak_mc / 1000.0 < 90.0
        ok = valid and cool
        return Result('power_thermal', PASS if ok else FAIL, evidence)

    # -- SSH / userland checks -----------------------------------------
    def check_lan_ssh(self) -> Result:
        result = self.device.ssh('echo marble-ssh-ok')
        ok = result['rc'] == 0 and 'marble-ssh-ok' in result['out']
        return Result('lan_ssh', PASS if ok else FAIL, result)

    def check_anisetted(self) -> Result:
        health = self.device.http_get(6969, '/health')
        body = health['body']
        evidence = {'health_status': health['status'], 'health': body[:600]}
        import_ok = False
        try:
            denied = self.device.http_get(6969, '/v1/fairplay/import')
            evidence['import_status'] = denied['status']
            evidence['import_body'] = denied['body'][:200]
            import_ok = denied['status'] == 403 and 'root_token_required' in denied['body']
        except ConnectionRefused as error:
            evidence['import_error'] = f'refused: {error}'
        ok = health['status'] == 200 and '"provisioned":true' in body and import_ok
        return Result('anisetted', PASS if ok else FAIL, evidence)

    def check_nacd(self) -> Result:
        health = self.device.http_get(19836, '/health')
        body = health['body']
        evidence = {'health_status': health['status'], 'health': body[:600]}
        ok = (health['status'] == 200 and '"ok":true' in body and
              '"apns_ready":true' in body and '"apns_days_remaining":' in body)
        return Result('nacd', PASS if ok else FAIL, evidence)

    def check_sapd(self) -> Result:
        health = self.device.http_get(8099, '/health')
        body = health['body']
        evidence = {'health_status': health['status'], 'health': body[:600]}
        # Engines are optional on this board; a 200 stub response is expected.
        ok = health['status'] == 200 and '"ok":true' in body
        return Result('sapd', PASS if ok else FAIL, evidence)

    def check_port_16970(self) -> Result:
        try:
            response = self.device.http_get(16970, '/')
            return Result('port_16970', FAIL, {'unexpected_status': response['status'],
                                               'body': response['body'][:200]})
        except ConnectionRefused as error:
            return Result('port_16970', PASS, {'refused': str(error)})

    def check_apns_identity(self) -> Result:
        result = self.device.ssh(
            "(stat -c '%s %A' /private/var/db/unixnu-auth/apns_identity.p12 2>/dev/null || "
            "stat -f '%z %Sp' /private/var/db/unixnu-auth/apns_identity.p12) 2>&1")
        out = result['out'].strip()
        match = re.match(r'(\d+)\s+(\S+)', out)
        size = int(match.group(1)) if match else 0
        mode = match.group(2) if match else ''
        evidence = {'rc': result['rc'], 'out': out[:400], 'p12_bytes': size, 'mode': mode}
        ok = result['rc'] == 0 and size > 0 and mode.startswith('-')
        return Result('apns_identity', PASS if ok else FAIL, evidence)

    def check_fairplay_pager(self) -> Result:
        result = self.device.ssh(
            "ls -l /dev/unixnu_fp 2>&1; sysctl -n kern.unixnu_fp_stats 2>&1")
        out = result['out']
        evidence = {'rc': result['rc'], 'out': out[:800]}
        ok = '/dev/unixnu_fp' in out and 'enabled=1' in out
        return Result('fairplay_pager', PASS if ok else FAIL, evidence)

    def check_appsync(self) -> Result:
        result = self.device.ssh(
            "ls -l /usr/lib/UniXNUAppSync.dylib /usr/libexec/unixnu-appinst "
            "/System/Library/PrivateFrameworks/MobileInstallation.framework/XPCServices/"
            "com.apple.MobileInstallationHelperService.xpc/UniXNUAppSync.runtime "
            "/System/Library/CoreServices/SpringBoard.app/UniXNUAppSync.runtime 2>&1; "
            "/usr/libexec/unixnu-appinst 2>&1 || true")
        out = result['out']
        evidence = {'rc': result['rc'], 'out': out[:900]}
        required = ('UniXNUAppSync.dylib', 'unixnu-appinst', 'UniXNUAppSync.runtime')
        ok = all(name in out for name in required) and 'usage: unixnu-appinst' in out
        return Result('appsync_24c101', PASS if ok else FAIL, evidence)

    def check_roothide(self) -> Result:
        probe = self.device.ssh('/usr/libexec/marble-roothide-detect-probe --as-mobile --expect hidden')
        text = probe['out']
        summary = _parse_probe_summary(text)
        failures = [line for line in text.splitlines()
                    if ' FAIL ' in line and 'csops.self' not in line]
        tweak = self.device.ssh(
            'tail -n 20 /private/var/mobile/Library/RootHide/probe.log 2>&1')
        log_text = tweak['out']
        evidence = {'probe_rc': probe['rc'], 'probe_summary': summary,
                    'probe_failures': failures, 'probe': text[:900],
                    'tweak_log': log_text[:600]}
        if summary is None:
            return Result('roothide', FAIL, evidence)
        dlopen_seen = any(name in log_text for name in ('libroothide', 'libellekit'))
        if 'No such file' in log_text or not log_text.strip() or tweak['rc'] != 0:
            return Result('roothide', blocked('TWEAK_PROBE_LOG_MISSING'), evidence)
        ok = not failures and summary[0] > 0 and dlopen_seen
        return Result('roothide', PASS if ok else FAIL, evidence)

    def check_xpcproxy(self) -> Result:
        log = self.device.kernel_log()
        count = len(re.findall(r'xpcproxy\[\d+\] exit .*code=4e00', log))
        evidence = {'xpcproxy_4e00': count, 'baseline_max': 10}
        return Result('xpcproxy_4e00', PASS if count <= 10 else FAIL, evidence)


def format_report(results: list[Result]) -> str:
    lines = []
    for result in results:
        lines.append(f'{result.feature:20} {result.status}')
    return '\n'.join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kernel', type=Path,
                        default=Path('outputs/UniXNU_marble/development/kernel.macho'))
    parser.add_argument('--ssh-ip')
    parser.add_argument('--ssh-port', type=int, default=2222)
    parser.add_argument('--ssh-user', default='root')
    parser.add_argument('--ssh-key', type=Path)
    parser.add_argument('--http-probe-remote',
                        help='Remote on-device HTTP probe binary (e.g. marble_http_bench)')
    parser.add_argument('--output-dir', type=Path, default=Path('live-feature-matrix'))
    parser.add_argument('--label', default='device')
    parser.add_argument('--no-screenshots', action='store_true')
    args = parser.parse_args()
    device = LiveDevice(args.kernel, ssh_ip=args.ssh_ip, ssh_port=args.ssh_port,
                        ssh_user=args.ssh_user, ssh_key=args.ssh_key,
                        output_dir=args.output_dir,
                        http_probe_remote=args.http_probe_remote)
    device.connect()
    try:
        matrix = FeatureMatrix(device, args.output_dir, take_screenshots=not args.no_screenshots)
        results = matrix.run()
    finally:
        device.close()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    report = {
        'label': args.label,
        'timestamp': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'features': [{'feature': r.feature, 'status': r.status, 'evidence': r.evidence}
                     for r in results],
    }
    (args.output_dir / 'feature-matrix.json').write_text(json.dumps(report, indent=2) + '\n')
    print(format_report(results))
    failed = [r for r in results if r.status == FAIL]
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
