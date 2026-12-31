"""Build the board's Wi-Fi authentication service from the Ath12kWifi component."""
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

from marble_native_metal import sign_binary

LABEL = 'org.unixnu.wifi.supplicant'


def job():
    """The launchd job that starts the supplicant on the board's station interface."""
    return {'Label': LABEL, 'ProgramArguments': [
        '/usr/libexec/unixnu-wpa_supplicant', '-Dsheng', '-ien0',
        '-c/private/var/ngpu/etc/wifi/wpa_supplicant.conf', '-q'],
        'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 3, 'UserName': 'root',
        'Umask': 0o77, 'ProcessType': 'Interactive',
        'StandardOutPath': '/var/log/unixnu-wifi.log', 'StandardErrorPath': '/var/log/unixnu-wifi.log'}


def sign(binary: Path) -> str:
    """Ad-hoc sign the supplicant and return its CDHash."""
    entitlements = binary.with_name(binary.name + '.entitlements')
    entitlements.write_bytes(plistlib.dumps({'com.apple.private.security.no-container': True}))
    try:
        return sign_binary(binary, LABEL, entitlements=entitlements)
    finally:
        entitlements.unlink()


def build(component: Path, out: Path) -> Path:
    """Compile the supplicant with its configuration and launchd job; unsigned."""
    subprocess.run([sys.executable, component / 'tools/build-supplicant.py', '--target', 'ios'], check=True)
    for directory in ('bin', 'etc/wifi', 'daemons'):
        (out / directory).mkdir(parents=True, exist_ok=True)
    binary = out / 'bin/unixnu-wpa_supplicant'
    shutil.copy2(component / 'out/wpa-ios/bin/wpa_supplicant', binary)
    binary.chmod(0o755)
    (out / 'etc/wifi/wpa_supplicant.conf').write_text('ap_scan=1\n')
    (out / 'daemons' / (LABEL + '.plist')).write_bytes(plistlib.dumps(job()))
    return binary
