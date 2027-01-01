# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Marble cellular runtime and board firmware handoff."""
import hashlib
import plistlib
import struct
import subprocess
import tempfile
from pathlib import Path

from marble_native_metal import sign_binary
from target import DEVICE, IOS_TARGET, KERNEL, PAGE_SIZE, boot_runtime_script

LABEL = 'org.unixnu.marble.cellular'
PROGRAM = 'marble-cellular'
# Shared directory key for the marble Mav23 Preboot layout, not a device ID.
PREBOOT_KEY = KERNEL['baseband']['preboot_key'].encode().ljust(47, b'\0') + b'\1'


def build_agent(output):
    """Compile the board cellular agent; unsigned."""
    source = DEVICE / 'package/MarbleCellularAgent.mm'
    exe = output / PROGRAM
    subprocess.run(['xcrun', '--sdk', 'iphoneos', 'clang++', '-std=c++17', '-fobjc-arc',
        '-Wall', '-Wextra', '-Werror', '-target', IOS_TARGET, '-Os',
        '-framework', 'Foundation', '-framework', 'SystemConfiguration',
        '-framework', 'CoreTelephony', '-framework', 'Network', source, '-o', exe], check=True)
    return exe


def job():
    """The launchd job that starts the cellular agent."""
    return {'Label': LABEL, 'ProgramArguments': ['/usr/libexec/' + PROGRAM, '--network-only'],
            'UserName': 'root', 'GroupName': 'wheel', 'RunAtLoad': True, 'KeepAlive': True,
            'ProcessType': 'Background', 'ThrottleInterval': 15, 'Umask': 0o77}


def add_service(files, output, cache):
    import runpy

    source = DEVICE / 'package/MarbleCellularAgent.mm'

    boot = runpy.run_path(str(boot_runtime_script()))
    program = 'bin/' + PROGRAM
    if program in files:
        raise ValueError('Duplicate cellular service in runtime')
    with tempfile.TemporaryDirectory(dir=output) as directory:
        work = Path(directory)
        exe = build_agent(work)
        identity = sign_binary(exe, LABEL, pagesize=PAGE_SIZE)
        jobs = work / 'daemons'
        jobs.mkdir()
        (jobs / (LABEL + '.plist')).write_bytes(plistlib.dumps(job()))
        merged = work / 'launchd.plist'
        change = boot['merge_launchd_cache'](cache, jobs, merged)
        if not change['original_entries_preserved'] or len(change['added_jobs']) != 1:
            raise ValueError('Expected exactly one additional launchd service')
        signature_path = merged.with_suffix('.plist.sig')
        subprocess.run(['codesign', '--force', '--sign', '-', '--pagesize', str(PAGE_SIZE),
                        '--digest-algorithm', 'sha256', '--identifier', 'org.unixnu.wifi.launchd-cache',
                        '--detached', signature_path, merged], check=True)
        signature = dict(cdhash=boot['verified_cdhash'](merged, signature_path),
                         detached_signature_sha256=hashlib.sha256(signature_path.read_bytes()).hexdigest())
        files[program] = (0o755, exe.read_bytes())
        for path in (merged, merged.with_suffix('.plist.sig')):
            files['xpc/' + path.name] = (0o644, path.read_bytes())
        return dict(cdhash=identity, launchd=change, signature=signature,
                    source_sha256=hashlib.sha256(source.read_bytes()).hexdigest())


def require_cellular(runtime, native):
    if not runtime.get('cellular') or not runtime.get('cellular_voice'):
        raise ValueError('The marble runtime requires cellular data and voice')
    names = subprocess.check_output(['xcrun', 'nm', '-Uj', str(native)], text=True).splitlines()
    if not {'_marble_modem_start', '_marble_voice_demand', '_native_xigua_ioa2'} <= set(names):
        raise ValueError('Missing modem or voice drivers in the native kernel')


def add_baseband(tree, product, chosen, manifest):
    if (len(manifest) != 4096 or manifest[:16] != b'SHNGROOT' + struct.pack('<II', 1, 3)
            or hashlib.sha256(manifest[:4064]).digest() != manifest[4064:]):
        raise ValueError('Invalid marble storage manifest')
    if any(node[0]['name'] == b'baseband\0' for node in tree[1]):
        raise ValueError('Unexpected existing baseband node')
    chipset = b'mav23\0'
    product['baseband-chipset'] = chipset
    chosen['marble-trial-shngroot'] = manifest
    chosen['coachz-baseband'] = struct.pack('<I', 1)
    chosen['boot-manifest-hash'] = PREBOOT_KEY
    tree[1].append(({'name': b'baseband\0', 'device_type': b'baseband\0',
                     'compatible': b'baseband,' + chipset, 'baseband-chipset': chipset,
                     'class': struct.pack('<I', 3), 'transport': b'pcie\0',
                     'imeisv': struct.pack('<I', 0x3c), 'device-imei': bytes(32)}, []))
