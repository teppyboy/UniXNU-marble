#!/usr/bin/env python3
"""Host checks for the standalone media and GNSS probes.

Verifies the four probe sources under package/tools:
  marble_vt_probe.m, marble_audio_probe.m, marble_haptics_probe.m,
  marble_net_gnss_probe.c

Checks:
  1. Source contract (output tags, summary line, no shell/ssh/file-write escapes).
  2. Host syntax/compile with clang.
  3. Cross-compile for iOS arm64e when the iPhoneOS SDK is available.
  4. Embedded H.264 Annex-B fixture in the VT probe (NAL structure, SPS/PPS/IDR).
  5. Host runs of the VT probe (hardware + forced software) and the net probe,
     asserting the machine-readable output contract and exit codes.

No device, USB or SSH access is used. Cross-compile checks report SKIP with the
exact reason when the SDK is unavailable.
"""
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TOOLS = REPO / 'package/tools'
VT = TOOLS / 'marble_vt_probe.m'
AUDIO = TOOLS / 'marble_audio_probe.m'
HAPTICS = TOOLS / 'marble_haptics_probe.m'
NET = TOOLS / 'marble_net_gnss_probe.c'

PROBES = {
    VT: ('VT_PROBE', ['Foundation', 'VideoToolbox', 'CoreMedia', 'CoreVideo', 'IOSurface']),
    AUDIO: ('AUDIO_PROBE', ['Foundation', 'AVFoundation', 'AudioToolbox', 'CoreAudio']),
    HAPTICS: ('HAPTICS_PROBE', ['Foundation', 'CoreHaptics', 'AudioToolbox', 'UIKit']),
    NET: ('NET_GNSS_PROBE', []),
}

FORBIDDEN = [
    (r'\bsystem\s*\(', 'shells out via system()'),
    (r'\bpopen\s*\(', 'shells out via popen()'),
    (r'\bssh\b', 'mentions ssh'),
    (r'fastboot', 'mentions fastboot'),
    (r'/Users/tretrauit', 'hardcodes a host path'),
    (r'id_ed25519', 'references an SSH key'),
    (r'fopen\s*\([^)]*"(?:w|a)', 'opens a file for writing'),
    (r'\bunlink\s*\(|\bremove\s*\(', 'deletes files'),
]

LINE_RE = re.compile(r'^(?P<tag>[A-Z_]+) (?P<name>\S+) (?P<state>PASS|FAIL|SKIP) (?P<detail>.*)$')


def run(cmd, **kwargs):
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


def check_sources():
    for path, (tag, _frameworks) in PROBES.items():
        assert path.is_file(), f'missing probe source: {path}'
        text = path.read_text()
        assert f'"{tag} ' in text or f'"{tag}_SUMMARY' in text, f'{path.name}: missing {tag} output tag'
        assert f'{tag}_SUMMARY pass=' in text, f'{path.name}: missing {tag}_SUMMARY line'
        assert 'PASS' in text and 'FAIL' in text and 'SKIP' in text, f'{path.name}: missing state words'
        for pattern, reason in FORBIDDEN:
            match = re.search(pattern, text)
            assert not match, f'{path.name}: forbidden pattern ({reason}): {match.group(0)!r}'
    print('PASS: probe sources present and follow the output contract')


def check_host_syntax():
    clang = shutil.which('clang') or shutil.which('xcrun')
    assert clang, 'clang not found'
    for path, (_tag, frameworks) in PROBES.items():
        cmd = ['xcrun', 'clang', '-fsyntax-only']
        if path.suffix == '.m':
            cmd += ['-fobjc-arc']
        cmd += ['-Wall', '-Wextra', '-Werror', '-Wno-unused-command-line-argument']
        for framework in frameworks:
            cmd += ['-framework', framework]
        cmd.append(str(path))
        result = run(cmd)
        assert result.returncode == 0, f'host syntax check failed for {path.name}:\n{result.stderr}'
    print('PASS: host clang syntax check for all four probes')


def ios_sdk():
    result = run(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'])
    if result.returncode != 0:
        return None, result.stderr.strip()
    sdk = result.stdout.strip()
    if not Path(sdk).is_dir():
        return None, f'SDK path missing: {sdk}'
    return sdk, None


def ios_target(sdk):
    for version in ('27.2', '27.0'):
        target = f'arm64e-apple-ios{version}'
        result = run(['xcrun', 'clang', '-target', target, '-isysroot', sdk,
                      '-x', 'c', '-fsyntax-only', '/dev/null'])
        if result.returncode == 0:
            return target
    return None


def check_ios_compile(tmp):
    sdk, reason = ios_sdk()
    if not sdk:
        print(f'SKIP: iOS cross-compile ({reason})')
        return
    target = ios_target(sdk)
    if not target:
        print('SKIP: iOS cross-compile (no supported arm64e deployment target)')
        return
    for path, (_tag, frameworks) in PROBES.items():
        output = tmp / (path.stem + '.arm64e')
        cmd = ['xcrun', 'clang', '-target', target, '-isysroot', sdk]
        if path.suffix == '.m':
            cmd += ['-fobjc-arc']
        else:
            cmd += ['-std=c11']
        cmd += ['-Wall', '-Wextra', '-Werror', '-O2']
        for framework in frameworks:
            cmd += ['-framework', framework]
        cmd += [str(path), '-o', str(output)]
        result = run(cmd)
        assert result.returncode == 0, f'iOS compile failed for {path.name} ({target}):\n{result.stderr}'
        info = run(['file', str(output)])
        assert 'Mach-O 64-bit executable arm64e' in info.stdout, f'{path.name}: unexpected binary type: {info.stdout}'
    print(f'PASS: iOS arm64e compile for all four probes ({target})')


def vt_fixture_bytes():
    text = VT.read_text()
    match = re.search(r'static const uint8_t kSample\[\] = \{(.*?)\};', text, re.S)
    assert match, 'VT probe: kSample[] fixture not found'
    return bytes(int(token, 16) for token in re.findall(r'0x([0-9a-fA-F]{2})', match.group(1)))


def split_annexb(data):
    assert data.startswith(b'\x00\x00\x01') or data.startswith(b'\x00\x00\x00\x01'), \
        'fixture must start with an Annex-B start code'
    parts = re.split(b'\x00\x00\x00?\x01', data)
    assert parts[0] == b'', 'unexpected bytes before the first start code'
    return [part for part in parts[1:] if part]


def check_vt_fixture(tmp):
    data = vt_fixture_bytes()
    nals = split_annexb(data)
    assert nals, 'fixture contains no NAL units'
    types = [nal[0] & 0x1f for nal in nals]
    assert types.count(7) == 4, f'expected 4 SPS NALs, got {types.count(7)}'
    assert types.count(8) == 4, f'expected 4 PPS NALs, got {types.count(8)}'
    assert types.count(5) == 4, f'expected 4 IDR NALs, got {types.count(5)}'
    assert len(nals) == 12, f'expected 12 NALs, got {len(nals)}'
    assert not any(nal[:2] == b'\x00\x00' for nal in nals), 'empty NAL unit in fixture'

    ffprobe = shutil.which('ffprobe')
    if ffprobe:
        sample = tmp / 'sample.h264'
        sample.write_bytes(data)
        probe = run([ffprobe, '-v', 'error', '-select_streams', 'v:0', '-count_frames',
                     '-show_entries', 'stream=codec_name,width,height,nb_read_frames',
                     '-of', 'default=nw=1', str(sample)])
        assert probe.returncode == 0, f'ffprobe failed on fixture:\n{probe.stderr}'
        fields = dict(line.split('=', 1) for line in probe.stdout.splitlines() if '=' in line)
        assert fields.get('codec_name') == 'h264', probe.stdout
        assert fields.get('width') == '64' and fields.get('height') == '64', probe.stdout
        assert fields.get('nb_read_frames') == '4', probe.stdout
        print('PASS: VT probe H.264 fixture decodes as 64x64 h264, 4 frames (ffprobe)')
    else:
        print('NOTE: ffprobe unavailable; VT fixture checked by NAL structure only')


def run_probe(binary, tag, expect_zero_exit=None, env=None, args=()):
    result = run([str(binary), *args], env=env)
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    summary = [line for line in lines if line.startswith(f'{tag}_SUMMARY ')]
    assert len(summary) == 1, f'{binary.name}: expected one {tag}_SUMMARY line, got:\n{result.stdout}'
    match = re.fullmatch(rf'{tag}_SUMMARY pass=(\d+) fail=(\d+) skip=(\d+)', summary[0])
    assert match, f'{binary.name}: malformed summary: {summary[0]}'
    passed, failed, skipped = (int(value) for value in match.groups())
    checks = [LINE_RE.match(line) for line in lines if line.startswith(f'{tag} ') and not line.startswith(f'{tag}_')]
    assert all(checks), f'{binary.name}: malformed check line in:\n{result.stdout}'
    assert len(checks) > 0, f'{binary.name}: reported no checks:\n{result.stdout}'
    assert len(checks) == passed + failed + skipped, (
        f'{binary.name}: summary counts {passed}/{failed}/{skipped} do not match {len(checks)} check lines')
    expected_exit = 0 if failed == 0 else 1
    if expect_zero_exit is True:
        assert failed == 0, f'{binary.name}: unexpected failures:\n{result.stdout}'
    assert result.returncode == expected_exit, (
        f'{binary.name}: exit {result.returncode} does not match summary (fail={failed})\n{result.stderr}')
    return lines, passed, failed, skipped


def build_host(tmp, path, frameworks, extra=()):
    output = tmp / (path.stem + '.host')
    cmd = ['xcrun', 'clang']
    if path.suffix == '.m':
        cmd += ['-fobjc-arc']
    else:
        cmd += ['-std=c11']
    cmd += ['-Wall', '-Wextra', '-Werror', '-Wno-unused-command-line-argument', '-O2', *extra]
    for framework in frameworks:
        cmd += ['-framework', framework]
    cmd += [str(path), '-o', str(output)]
    result = run(cmd)
    assert result.returncode == 0, f'host build failed for {path.name}:\n{result.stderr}'
    return output


def check_host_runs(tmp):
    vt_host = build_host(tmp, VT, PROBES[VT][1])
    lines, passed, failed, skipped = run_probe(vt_host, 'VT_PROBE', expect_zero_exit=True)
    assert passed > 0, f'VT host probe reported no passing checks:\n{lines}'

    software_env = dict(**__import__('os').environ, VT_PROBE_FORCE_SOFTWARE='1')
    _lines, _p, sw_failed, _s = run_probe(vt_host, 'VT_PROBE', expect_zero_exit=True, env=software_env)
    assert sw_failed == 0, 'VT software-mode probe failed'

    net_host = build_host(tmp, NET, PROBES[NET][1])
    _lines, net_passed, _net_failed, _net_skipped = run_probe(net_host, 'NET_GNSS_PROBE')
    assert net_passed > 0, 'net probe reported no passing interface checks on host'
    print(f'PASS: host probe runs follow the contract (VT pass={passed}, NET pass={net_passed})')


def main():
    with tempfile.TemporaryDirectory(prefix='media-gnss-probes-') as td:
        tmp = Path(td)
        check_sources()
        check_host_syntax()
        check_ios_compile(tmp)
        check_vt_fixture(tmp)
        check_host_runs(tmp)
    print('PASS: media and GNSS probe checks')
    print('NOTE: on-device execution requires the device; cross-compiled probes are in the temp dir')


if __name__ == '__main__':
    try:
        main()
    except AssertionError as error:
        print(f'FAIL: {error}', file=sys.stderr)
        sys.exit(1)
