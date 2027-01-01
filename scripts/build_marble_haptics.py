"""Build the board speaker, cellular audio and actuator HAL."""
import os
import plistlib
import re
import subprocess
import tempfile
from pathlib import Path

from target import DEPLOYMENT_TARGET, DEVICE, IOS_TARGET, PAGE_SIZE


def compile_driver(hal, ios, mac, diagnostics=None):
    """Compile the actuator HAL bundle and its Info.plist; unsigned."""
    if diagnostics is None:
        diagnostics = os.environ.get('MARBLE_HAPTIC_SERVER_DIAGNOSTICS') == '1'
    bundle = hal / 'MarbleHaptics.driver'
    bundle.mkdir(exist_ok=True)
    binary = bundle / 'MarbleHaptics'
    with tempfile.TemporaryDirectory() as temporary:
        headers = Path(temporary) / 'CoreAudio'
        headers.mkdir()
        for name in ('AudioServerPlugIn.h', 'AudioHardware.h', 'AudioHardwareBase.h'):
            (headers / name).symlink_to(mac / 'System/Library/Frameworks/CoreAudio.framework/Headers' / name)
        subprocess.run(['xcrun', 'clang', '-target', IOS_TARGET, '-isysroot', ios,
            '-DMARBLE_CELLULAR=1', '-DMARBLE_VIRTUAL_ACTUATOR=1',
            *(['-DMARBLE_HAPTIC_SERVER_DIAGNOSTICS'] if diagnostics else []),
            '-I', temporary, '-I', str(DEVICE / 'package'), '-O2', '-g0', '-Wall', '-Wextra', '-Werror',
            '-bundle', '-fvisibility=hidden',
            '-framework', 'CoreFoundation',
            str(DEVICE / 'hal/MarbleHapticsPlugIn.c'), '-o', str(binary)], check=True)
    factory = 'EF40B271-9792-4B16-8844-D3E83423F28C'
    info = {'CFBundleDevelopmentRegion': 'en', 'CFBundleExecutable': 'MarbleHaptics',
        'CFBundleIdentifier': 'org.unixnu.marble.haptics', 'CFBundleInfoDictionaryVersion': '6.0',
        'CFBundleName': 'MarbleHaptics', 'CFBundlePackageType': 'BNDL',
        'CFBundleShortVersionString': '1.0', 'CFBundleVersion': '1',
        'CFBundleSupportedPlatforms': ['iPhoneOS'], 'MinimumOSVersion': DEPLOYMENT_TARGET,
        'CFPlugInFactories': {factory: 'MarbleHaptics_Create'},
        'CFPlugInTypes': {'443ABAB8-E7B3-491A-B985-BEB9187030DB': [factory]}}
    (bundle / 'Info.plist').write_bytes(plistlib.dumps(info))
    return binary


def build_driver(hal, ios, mac, diagnostics=None):
    bundle = compile_driver(hal, ios, mac, diagnostics).parent
    subprocess.run(['codesign', '--force', '--sign', '-', '--pagesize', str(PAGE_SIZE), '--identifier',
        'org.unixnu.marble.haptics', bundle], check=True)
    subprocess.run(['codesign', '--verify', '--strict', bundle], check=True)
    detail = subprocess.run(['codesign', '--display', '--verbose=4', bundle], capture_output=True, text=True, check=True).stderr
    match = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.M)
    if not match:
        raise RuntimeError('no CDHash for ' + str(bundle))
    return match[1]
